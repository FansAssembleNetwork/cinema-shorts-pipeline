import os
import io
import re
import json
import math
import time
import base64
import random
import urllib.parse
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance, ImageOps

VIDEO_W, VIDEO_H, FPS = 1080, 1920, 30
OVERSCAN_W, OVERSCAN_H = 810, 1440

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
HF_API_TOKEN = os.environ.get("HF_API_TOKEN", "").strip()
POLLINATIONS_API_KEY = os.environ.get("POLLINATIONS_API_KEY", "").strip()

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}

_POLLINATIONS_LOCK = threading.Lock()
_POLLINATIONS_NEXT_TS = 0.0
_HF_SEM = threading.Semaphore(2)


def _load_font(size):
    for p in ("/usr/share/fonts/truetype/lato/Lato-Black.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _gemini_vision_rest(parts, state):
    if state["vision_blocked"] or not GEMINI_API_KEY:
        return None
    for v_model in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{v_model}:generateContent"
        try:
            r = requests.post(
                url,
                headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
                json={
                    "contents": [{"parts": parts}],
                    "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
                },
                timeout=(4, 15),
            )
            if r.status_code == 200:
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text)
            if r.status_code not in (429, 500, 503, 504):
                return None
        except Exception:
            continue
    state["vision_blocked"] = True
    print("[VISION CIRCUIT OPEN] Vision models unavailable; skipping Vision for remaining beats.", flush=True)
    return None


def _frame_image_9x16(img_bytes, out_jpg):
    src = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = src.size
    if w / float(h) > 1.15:
        bg = ImageOps.fit(src, (OVERSCAN_W, OVERSCAN_H), method=Image.Resampling.LANCZOS)
        bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(radius=30))).enhance(0.42)
        fg_w = OVERSCAN_W
        fg_h = min(int(OVERSCAN_H * 0.66), int(fg_w * (h / float(w))))
        fg = ImageEnhance.Contrast(ImageOps.fit(src, (fg_w, fg_h), method=Image.Resampling.LANCZOS)).enhance(1.08)
        bg.paste(fg, (0, (OVERSCAN_H - fg_h) // 2 + 30))
        final_im = bg
    else:
        final_im = ImageEnhance.Contrast(ImageOps.fit(src, (OVERSCAN_W, OVERSCAN_H), method=Image.Resampling.LANCZOS)).enhance(1.06)
    final_im.save(out_jpg, format="JPEG", quality=92)
    return True


def _build_clean_ai_prompt(prompt_text, beat_idx=0):
    angles = ("dramatic close-up", "cinematic medium shot", "low-angle hero frame", "over-the-shoulder film still")
    return (
        f"{prompt_text}. {angles[beat_idx % len(angles)]}, cinematic 35mm film still, dramatic rim lighting, "
        f"rich dark shadows, sharp focus on main subject, photorealistic cinema aesthetic, "
        f"strictly NO text, NO letters, NO carved runes, NO symbols, NO numbers, NO signs, NO watermark, NO movie poster."
    )[:1400]


_NSFW_SOFTEN_RE = re.compile(
    r"\b(blood|bloody|gore|flesh|corpse|dead|death|kill|killing|murder|skin|bare|naked|nude|body|bodies|wound|scar|scars|torn|rip|ripping|demon|hell|weapon|gun|knife|stab|torture|violence|violent|sexy|cleavage|tight|anatomical|anatomically)\b",
    flags=re.IGNORECASE,
)


def _generate_flux_cloudflare(prompt_text, out_jpg, beat_idx=0, state=None):
    """Tier 1: Cloudflare Workers AI FLUX.1 Schnell (4 steps ~= 172.8 Neurons/image) with 8007 NSFW safe retry."""
    if (state and state.get("cf_blocked")) or not (CF_ACCOUNT_ID and CF_API_TOKEN):
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    sanitized = _NSFW_SOFTEN_RE.sub("shadowy", prompt_text or "")
    prompts_to_try = [
        _build_clean_ai_prompt(sanitized, beat_idx),
        (
            "Dramatic PG-13 sci-fi fantasy movie still, heroic silhouetted figure in futuristic armor standing "
            "before a glowing cosmic portal and swirling energy clouds, cinematic 35mm lighting, moody shadows, "
            "strictly NO text, NO letters, NO watermark."
        ),
    ]
    for attempt, p_txt in enumerate(prompts_to_try):
        try:
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
                json={"prompt": p_txt, "steps": 4},
                timeout=(5, 20),
            )
            if r.status_code == 429:
                if state is not None:
                    state["cf_blocked"] = True
                print("[CF FLUX QUOTA] HTTP 429; switching remaining AI beats to fallback.", flush=True)
                return False
            if r.status_code == 400 and ("8007" in r.text or "NSFW" in r.text) and attempt == 0:
                print(f"[CF FLUX NSFW RETRY] beat={beat_idx} triggered code 8007; retrying with safe cinematic prompt.", flush=True)
                continue
            if r.status_code != 200:
                print(f"[CF FLUX ERR] beat={beat_idx} HTTP {r.status_code}: {r.text[:140]}", flush=True)
                return False
            b64_img = (r.json().get("result") or {}).get("image")
            if b64_img:
                return _frame_image_9x16(base64.b64decode(b64_img), out_jpg)
        except Exception as e:
            print(f"[CF FLUX EXC] beat={beat_idx} {e}", flush=True)
            return False
    return False


def _generate_flux_huggingface(prompt_text, out_jpg, beat_idx=0, state=None):
    """Tier 2: Hugging Face Inference Providers FLUX.1 Schnell (free tier via HF_API_TOKEN)."""
    if (state and state.get("hf_blocked")) or not HF_API_TOKEN:
        return False
    url = "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell"
    clean_prompt = _build_clean_ai_prompt(prompt_text, beat_idx)[:600]
    for attempt in range(2):
        try:
            with _HF_SEM:
                r = requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {HF_API_TOKEN}",
                        "Content-Type": "application/json",
                        "Accept": "image/jpeg",
                    },
                    json={"inputs": clean_prompt, "parameters": {"width": 768, "height": 1344, "num_inference_steps": 4}},
                    timeout=(8, 35),
                )
            if r.status_code == 200 and len(r.content) > 20000 and r.headers.get("Content-Type", "").startswith("image/"):
                return _frame_image_9x16(r.content, out_jpg)
            if r.status_code in (401, 402, 403):
                if state is not None:
                    state["hf_blocked"] = True
                print(f"[HF FLUX BLOCKED] HTTP {r.status_code}: {r.text[:140]}", flush=True)
                return False
            print(f"[HF FLUX RETRY {attempt+1}] beat={beat_idx} status={r.status_code}", flush=True)
        except Exception as e:
            print(f"[HF FLUX RETRY {attempt+1}] beat={beat_idx} err={str(e)[:120]}", flush=True)
        time.sleep(2.5)
    return False


def _generate_pollinations_backup(prompt_text, out_jpg, beat_idx=0, state=None):
    """Tier 3: Fail-fast Pollinations fallback (opens circuit immediately on 402 so Cloud Run never stalls)."""
    global _POLLINATIONS_NEXT_TS
    if state and state.get("pollinations_blocked"):
        return False
    clean_prompt = _build_clean_ai_prompt(prompt_text, beat_idx)[:380]
    headers = dict(HTTP_HEADERS)
    if POLLINATIONS_API_KEY:
        headers["Authorization"] = f"Bearer {POLLINATIONS_API_KEY}"

    for attempt in range(2):
        if state and state.get("pollinations_blocked"):
            return False
        seed = random.randint(1000, 999999)
        url = (
            f"https://image.pollinations.ai/prompt/{urllib.parse.quote(clean_prompt)}"
            f"?width=768&height=1344&model=sana&nologo=true&seed={seed}"
        )
        with _POLLINATIONS_LOCK:
            if state and state.get("pollinations_blocked"):
                return False
            now = time.time()
            if now < _POLLINATIONS_NEXT_TS:
                time.sleep(min(6.0, _POLLINATIONS_NEXT_TS - now))
            try:
                r = requests.get(url, headers=headers, timeout=(6, 25))
                if r.status_code == 200 and len(r.content) > 15000 and r.headers.get("Content-Type", "").startswith("image/"):
                    _POLLINATIONS_NEXT_TS = time.time() + (1.0 if POLLINATIONS_API_KEY else 5.0)
                    return _frame_image_9x16(r.content, out_jpg)
                if r.status_code in (401, 402, 403):
                    if state is not None:
                        state["pollinations_blocked"] = True
                    print(f"[POLLINATIONS CIRCUIT OPEN] beat={beat_idx} HTTP {r.status_code}; datacenter IP blocked.", flush=True)
                    return False
                _POLLINATIONS_NEXT_TS = time.time() + 4.0
                print(f"[POLLINATIONS RETRY {attempt+1}] beat={beat_idx} status={r.status_code}", flush=True)
            except Exception as e:
                _POLLINATIONS_NEXT_TS = time.time() + 4.0
                print(f"[POLLINATIONS RETRY {attempt+1}] beat={beat_idx} err={str(e)[:120]}", flush=True)
    return False


def _generate_ai_scene(prompt_text, out_jpg, beat_idx=0, state=None):
    bucket = None
    if state is not None:
        with state["budget_lock"]:
            if beat_idx == 0 and state.get("hook_ai_left", 0) > 0:
                state["hook_ai_left"] -= 1
                bucket = "hook_ai_left"
            elif state.get("body_ai_left", 0) > 0:
                state["body_ai_left"] -= 1
                bucket = "body_ai_left"
            else:
                return None
    if _generate_flux_cloudflare(prompt_text, out_jpg, beat_idx=beat_idx, state=state):
        return "flux_ai"
    if state is not None and bucket:
        with state["budget_lock"]:
            state[bucket] += 1
    return None


def _fetch_tmdb_assets_for_entity(entity_title):
    if not TMDB_API_KEY or not entity_title:
        return {"stills": [], "yt_keys": []}
    stills, yt_keys, seen = [], [], set()
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/search/multi",
            params={"api_key": TMDB_API_KEY, "query": entity_title, "include_adult": "false"},
            timeout=(4, 6),
        )
        if r.status_code != 200:
            return {"stills": [], "yt_keys": []}
        for item in r.json().get("results", [])[:2]:
            mtype, mid = item.get("media_type"), item.get("id")
            if mtype not in ("movie", "tv") or not mid:
                continue

            ir = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/images", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
            if ir.status_code == 200:
                clean_bds = [
                    b for b in ir.json().get("backdrops", [])[:25]
                    if b.get("iso_639_1") is None and b.get("file_path") and float(b.get("aspect_ratio") or 1.77) >= 1.65
                ]
                # Skip top 2 highest-voted backdrops when enough exist (usually theatrical ensemble posters)
                if len(clean_bds) > 5:
                    clean_bds = clean_bds[2:]
                for b in clean_bds[:16]:
                    u = f"https://image.tmdb.org/t/p/w1280{b['file_path']}"
                    if u not in seen:
                        seen.add(u)
                        stills.append(u)

            if mtype == "tv":
                for season_num in (2, 1):
                    sr = requests.get(f"https://api.themoviedb.org/3/tv/{mid}/season/{season_num}", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
                    if sr.status_code == 200:
                        for ep in sr.json().get("episodes", [])[:10]:
                            sp = ep.get("still_path")
                            if sp:
                                u = f"https://image.tmdb.org/t/p/w1280{sp}"
                                if u not in seen:
                                    seen.add(u)
                                    stills.append(u)

            vr = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/videos", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
            if vr.status_code == 200:
                for v in vr.json().get("results", []):
                    if v.get("site") == "YouTube" and v.get("key") and v.get("type") in ("Clip", "Trailer", "Teaser"):
                        yt_keys.append(v["key"])

            if len(stills) >= 12:
                break
    except Exception as e:
        print(f"[TMDB ASSETS ERR] {entity_title}: {e}", flush=True)
    return {"stills": stills[:16], "yt_keys": yt_keys[:2]}


def _vision_pick_best_image(candidate_paths, expected_subject, narration, state, min_score=7):
    valid = [(i, p) for i, p in enumerate(candidate_paths) if p and os.path.exists(p)]
    if not valid or state["vision_blocked"]:
        return None
    parts = []
    for idx, p in valid:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        parts.append({"text": f"Image {idx}:"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
    parts.append({
        "text": (
            f"Narration: '{narration}'\nExpected scene: '{expected_subject}'\n"
            f"Pick the ONE image index that is an actual movie/TV scene matching the narration. "
            f"STRICTLY REJECT promotional cast posters, floating-head ensemble collages, logos, or unrelated characters with score <= 3. "
            f"Return STRICT JSON: {{\"best_index\": 0, \"score\": 1-10}}."
        )
    })
    data = _gemini_vision_rest(parts, state)
    if not isinstance(data, dict):
        return None
    try:
        bi = int(data["best_index"]) if data.get("best_index") is not None else -1
        sc = int(data["score"]) if data.get("score") is not None else 0
    except (TypeError, ValueError, KeyError):
        return None
    if sc >= min_score and any(idx == bi for idx, _ in valid):
        return bi
    return None


def _get_yt_cookies_path():
    b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if not b64:
        return None
    path = "/tmp/yt_cookies.txt"
    if not os.path.exists(path):
        with open(path, "wb") as f:
            f.write(base64.b64decode(b64))
    return path


def _resolve_ytdlp_stream_fast(target, state):
    if state["ytdlp_blocked"]:
        return None, None
    cmd = [
        "yt-dlp", "--no-playlist", "--no-warnings", "--force-ipv4",
        "--js-runtimes", "deno",
        "--print", "id", "--print", "urls",
        "-f", "best[height<=720][ext=mp4]/best[height<=720]",
    ]
    ck = _get_yt_cookies_path()
    if ck:
        cmd.extend(["--cookies", ck])
    cmd.append(target)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if len(lines) >= 2 and lines[1].startswith("http"):
            return lines[0], lines[1]
        err_snip = (proc.stderr or "").strip().replace("\n", " ")[:220]
        print(f"[YTDLP CIRCUIT OPEN] target={target} err={err_snip}", flush=True)
        state["ytdlp_blocked"] = True
    except Exception as e:
        print(f"[YTDLP CIRCUIT OPEN] timeout/exc: {e}", flush=True)
        state["ytdlp_blocked"] = True
    return None, None


def _extract_unique_moving_scene_clip(scene_query, yt_keys, expected_subject, narration, dur, out_mp4, work_dir, idx, claim_fn, state):
    if state["ytdlp_blocked"]:
        return None, None
    target = f"ytsearch1:{scene_query}" if scene_query else (f"https://www.youtube.com/watch?v={yt_keys[0]}" if yt_keys else None)
    if not target:
        return None, None

    vid_id, stream_url = _resolve_ytdlp_stream_fast(target, state)
    if not stream_url:
        return None, None

    cand_frames = []
    for t_i, ts in enumerate((8 + (idx % 3) * 4, 22 + (idx % 3) * 5)):
        mkey = f"yt:{vid_id}:{ts // 15}"
        if not claim_fn(mkey, dry_run=True):
            continue
        fp = os.path.join(work_dir, f"clip_probe_{idx:02d}_{t_i}.jpg")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", str(ts), "-i", stream_url, "-frames:v", "1", "-q:v", "4", fp],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8
            )
            if os.path.exists(fp) and os.path.getsize(fp) > 8000:
                cand_frames.append((ts, mkey, fp))
        except Exception:
            continue

    if not cand_frames:
        return None, None

    if not state["vision_blocked"]:
        best_idx = _vision_pick_best_image([fp for _, _, fp in cand_frames], expected_subject, narration, state, min_score=6)
        if best_idx is None:
            return None, None
    else:
        best_idx = 0

    chosen_ts, chosen_key, _ = cand_frames[best_idx]
    if not claim_fn(chosen_key, dry_run=False):
        return None, None

    try:
        vf = (
            f"split=2[bg][fg];"
            f"[bg]scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=increase,crop={VIDEO_W}:{VIDEO_H},"
            f"gblur=sigma=28,eq=brightness=-0.18[bgb];"
            f"[fg]scale={VIDEO_W}:-2,eq=contrast=1.06:saturation=1.06[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2+30,fps={FPS},tpad=stop_mode=clone:stop_duration=2,setsar=1,format=yuv420p"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", str(chosen_ts), "-t", f"{dur + 0.15:.3f}", "-i", stream_url,
                "-an", "-vf", vf,
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-t", f"{dur:.3f}", out_mp4
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16
        )
        if os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 35000:
            return out_mp4, chosen_key
    except Exception:
        pass
    return None, None


def _resolve_beat_visual(idx, beat, dur, entity_cache, work_dir, claim_fn, state):
    vmode = (beat.get("visual_mode") or "ai_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or expected).strip()
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")

    if vmode == "real_scene":
        assets = entity_cache.get(entity) or {"stills": [], "yt_keys": []}
        if not assets.get("stills") and state.get("fallback_entity"):
            assets = entity_cache.get(state["fallback_entity"]) or assets

        if idx < 10 and not state["ytdlp_blocked"]:
            clip_mp4 = os.path.join(work_dir, f"real_clip_{idx:02d}.mp4")
            mp4_p, mkey = _extract_unique_moving_scene_clip(
                beat.get("scene_clip_query") or f"{entity} {expected} scene",
                assets.get("yt_keys", []),
                expected,
                beat.get("narration", ""),
                dur,
                clip_mp4,
                work_dir,
                idx,
                claim_fn,
                state,
            )
            if mp4_p:
                return idx, mp4_p, True, f"real_video:{entity}", mkey

        stills = assets.get("stills", [])
        unused_stills = [u for u in stills if claim_fn(f"tmdb:{os.path.basename(u)}", dry_run=True)]
        # Beat 0 (0-3s hook): never allow static TMDB backdrops when FLUX AI is available
        if unused_stills and (idx > 0 or state.get("cf_blocked")):
            cand_items = []
            for c_i, u in enumerate(unused_stills[:3]):
                try:
                    r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                    if r.status_code == 200 and len(r.content) > 15000:
                        cp = os.path.join(work_dir, f"tmdb_cand_{idx:02d}_{c_i}.jpg")
                        if _frame_image_9x16(r.content, cp):
                            cand_items.append((f"tmdb:{os.path.basename(u)}", cp))
                except Exception:
                    continue
            if cand_items:
                best_i = None
                if not state["vision_blocked"]:
                    best_i = _vision_pick_best_image([cp for _, cp in cand_items], expected, beat.get("narration", ""), state, min_score=6)
                # If Vision had a 503 spike, use the beat's own exact movie/TV scene still (never generic Endgame)
                if best_i is None and state["vision_blocked"]:
                    best_i = 0
                if best_i is not None:
                    chosen_key, chosen_cp = cand_items[best_i]
                    if claim_fn(chosen_key, dry_run=False):
                        os.replace(chosen_cp, out_jpg)
                        return idx, out_jpg, False, f"real_tmdb_still:{entity}", chosen_key

    ai_tag = _generate_ai_scene(ai_prompt, out_jpg, beat_idx=idx, state=state)
    if ai_tag:
        tag = ai_tag if vmode == "ai_scene" else f"{ai_tag}_dynamic"
        return idx, out_jpg, False, tag, None

    # Last zero-cost fallback: try unused TMDB stills from beat entity -> Short's released fallback -> other entities in this Short
    cand_entities = []
    for ent_name in [entity, state.get("fallback_entity", ""), *list(entity_cache.keys())]:
        if ent_name and ent_name not in cand_entities:
            cand_entities.append(ent_name)

    for ent_name in cand_entities:
        for u in (entity_cache.get(ent_name) or {}).get("stills", []):
            k = f"tmdb:{os.path.basename(u)}"
            if claim_fn(k, dry_run=True):
                try:
                    r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                    if r.status_code == 200 and len(r.content) > 15000 and claim_fn(k, dry_run=False):
                        if _frame_image_9x16(r.content, out_jpg):
                            return idx, out_jpg, False, f"real_tmdb_budget_cap:{ent_name}", k
                except Exception:
                    continue

    # Absolute safety net: reuse a released still from this Short's franchise rather than failing the upload
    for ent_name in cand_entities:
        for u in (entity_cache.get(ent_name) or {}).get("stills", [])[:2]:
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_jpg):
                    return idx, out_jpg, False, f"real_tmdb_reuse:{ent_name}", None
            except Exception:
                continue

    raise RuntimeError(
        f"No visual available on beat {idx} (entity={entity!r}, cf_blocked={state.get('cf_blocked')}, "
        f"hook_ai_left={state.get('hook_ai_left')}, body_ai_left={state.get('body_ai_left')}, loaded_entities={list(entity_cache.keys())})."
    )


def _render_caption_png(text_chunk, out_png):
    ov = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    clean = re.sub(r"\s+", " ", (text_chunk or "").strip())
    if not clean:
        ov.save(out_png)
        return
    max_w, pad_x, pad_y = VIDEO_W - 180, 32, 18
    chosen_font, chosen_lines = None, [clean]
    for fsize in (50, 44, 39, 34):
        f_try = _load_font(fsize)
        lines, cur = [], []
        for w in clean.split():
            if cur and d.textbbox((0, 0), " ".join(cur + [w]), font=f_try)[2] > (max_w - 2 * pad_x):
                lines.append(" ".join(cur))
                cur = [w]
            else:
                cur.append(w)
        if cur:
            lines.append(" ".join(cur))
        if len(lines) <= 2 or fsize == 34:
            chosen_font, chosen_lines = f_try, lines[:2]
            break
    lws = [d.textbbox((0, 0), ln, font=chosen_font)[2] for ln in chosen_lines]
    lhs = [d.textbbox((0, 0), ln, font=chosen_font)[3] - d.textbbox((0, 0), ln, font=chosen_font)[1] for ln in chosen_lines]
    bw = min(max_w, max(lws) + 2 * pad_x)
    bh = sum(lhs) + 12 * (len(chosen_lines) - 1) + 2 * pad_y
    bx0, by0 = (VIDEO_W - bw) // 2, 265
    d.rounded_rectangle([bx0, by0, bx0 + bw, by0 + bh], radius=24, fill=(255, 255, 255, 248))
    cy = by0 + pad_y - 4
    for ln, lw, lh in zip(chosen_lines, lws, lhs):
        d.text(((VIDEO_W - lw) // 2, cy), ln, font=chosen_font, fill=(12, 14, 20, 255))
        cy += lh + 12
    ov.save(out_png)


def _motion_expr(motion, nf):
    """Smooth 2x supersampled Ken Burns motion (2160x3840 -> 1080x1920)."""
    m = (motion or "zoom_in").lower()
    pre = "scale=2160:3840:flags=bilinear"
    denom = max(1, nf - 1)
    if m == "zoom_out":
        return f"{pre},zoompan=z='1.08-0.07*(on/{denom})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s={VIDEO_W}x{VIDEO_H}:fps={FPS},setsar=1"
    if m == "pan_left":
        return f"{pre},zoompan=z='1.07':x='(iw-iw/zoom)*(1-on/{denom})':y='ih/2-(ih/zoom/2)':d={nf}:s={VIDEO_W}x{VIDEO_H}:fps={FPS},setsar=1"
    if m == "pan_right":
        return f"{pre},zoompan=z='1.07':x='(iw-iw/zoom)*(on/{denom})':y='ih/2-(ih/zoom/2)':d={nf}:s={VIDEO_W}x{VIDEO_H}:fps={FPS},setsar=1"
    return f"{pre},zoompan=z='1.01+0.07*(on/{denom})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s={VIDEO_W}x{VIDEO_H}:fps={FPS},setsar=1"


def compose_final_video(script, beat_durs, mixed_m4a, work_dir, final_mp4, past_media_keys=None):
    t0 = time.time()
    beats = script.get("beats", [])

    min_ai = min(5, max(1, math.ceil(len(beats) * 0.40)))
    ai_indices = [i for i, b in enumerate(beats) if (b.get("visual_mode") or "").lower() == "ai_scene"]
    if len(ai_indices) < min_ai:
        for i in reversed(range(len(beats))):
            if i not in ai_indices and len(ai_indices) < min_ai:
                beats[i]["visual_mode"] = "ai_scene"
                ai_indices.append(i)

    fallback_entity = (script.get("tmdb_search_title") or "").strip()
    ent_set = {(b.get("beat_tmdb_title") or "").strip() for b in beats if (b.get("beat_tmdb_title") or "").strip()}
    if fallback_entity:
        ent_set.add(fallback_entity)
    unique_entities = list(ent_set)
    entity_cache = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_fetch_tmdb_assets_for_entity, ent): ent for ent in unique_entities}
        for f in as_completed(futs):
            entity_cache[futs[f]] = f.result()

    media_lock = threading.Lock()
    used_media = set(past_media_keys or [])
    newly_used_media = []
    state = {"ytdlp_blocked": False, "vision_blocked": False, "cf_blocked": False, "hook_ai_left": 1, "body_ai_left": 4, "budget_lock": threading.Lock(), "fallback_entity": fallback_entity}

    def claim_media(key, dry_run=False):
        if not key:
            return True
        with media_lock:
            if key in used_media:
                return False
            if not dry_run:
                used_media.add(key)
                newly_used_media.append(key)
            return True

    resolved = [None] * len(beats)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(_resolve_beat_visual, idx, b, dur, entity_cache, work_dir, claim_media, state)
            for idx, (b, dur) in enumerate(zip(beats, beat_durs))
        ]
        for f in as_completed(futs):
            idx, media_path, is_video, src_tag, _ = f.result()
            resolved[idx] = (media_path, is_video, src_tag)

    t_fetch = time.time() - t0
    visual_report = [r[2] for r in resolved]
    real_count = sum(1 for tag in visual_report if tag.startswith("real_"))
    real_pct = round(100 * real_count / max(1, len(visual_report)))
    ai_pct = 100 - real_pct
    print(f"[TIMING] visuals_fetched={t_fetch:.1f}s | real={real_pct}% ai={ai_pct}% -> {visual_report}", flush=True)

    seg_paths = []
    for idx, (b, dur, (media_path, is_video, _)) in enumerate(zip(beats, beat_durs, resolved)):
        seg_mp4 = os.path.join(work_dir, f"seg_{idx:02d}.mp4")
        words = b["narration"].strip().split()
        chunks = [" ".join(words)] if len(words) <= 5 else [" ".join(words[:(len(words)+1)//2]), " ".join(words[(len(words)+1)//2:])]

        cap1 = os.path.join(work_dir, f"c_{idx}_1.png")
        _render_caption_png(chunks[0], cap1)
        inputs = ["-i", media_path, "-loop", "1", "-t", f"{dur:.3f}", "-i", cap1]
        nf = max(1, int(round(dur * FPS)))

        if is_video:
            fc = [f"[0:v]setpts=PTS-STARTPTS,fps={FPS},scale={VIDEO_W}:{VIDEO_H},setsar=1,format=rgba[base]"]
        else:
            fc = [f"[0:v]{_motion_expr(b.get('motion'), nf)},format=rgba[base]"]

        if len(chunks) == 2:
            cap2 = os.path.join(work_dir, f"c_{idx}_2.png")
            _render_caption_png(chunks[1], cap2)
            inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", cap2])
            ht = dur * 0.48
            fc.append(f"[base][1:v]overlay=0:0:enable='lt(t,{ht:.3f})'[c1]")
            fc.append(f"[c1][2:v]overlay=0:0:enable='gte(t,{ht:.3f})'[c2]")
            curr = "c2"
        else:
            fc.append(f"[base][1:v]overlay=0:0[c1]")
            curr = "c1"

        fc.append(f"[{curr}]format=yuv420p[vout]")
        subprocess.run([
            "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[vout]",
            "-r", str(FPS), "-video_track_timescale", "90000",
            "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", seg_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seg_paths.append(seg_mp4)

    concat_txt = os.path.join(work_dir, "vid_concat.txt")
    with open(concat_txt, "w", encoding="utf-8") as vf:
        for sp in seg_paths:
            vf.write(f"file '{sp}'\n")

    subprocess.run([
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-i", mixed_m4a,
        "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart", final_mp4
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    print(f"[TIMING] total_video_compose={time.time() - t0:.1f}s", flush=True)
    return visual_report, real_pct, ai_pct, newly_used_media
