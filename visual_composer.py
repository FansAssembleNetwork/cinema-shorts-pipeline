import os
import io
import re
import json
import math
import time
import base64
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

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}


def _load_font(size):
    for p in ("/usr/share/fonts/truetype/lato/Lato-Black.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _gemini_vision_rest(parts, state):
    """Strict 12s timeout REST call for Gemini Vision with shared 503 circuit breaker."""
    if state["vision_blocked"] or not GEMINI_API_KEY:
        return None
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    try:
        r = requests.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
            json={
                "contents": [{"parts": parts}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
            },
            timeout=(4, 12),
        )
        if r.status_code in (429, 500, 503, 504):
            state["vision_blocked"] = True
            print(f"[VISION CIRCUIT OPEN] HTTP {r.status_code}; skipping Vision for remaining beats.", flush=True)
            return None
        if r.status_code != 200:
            return None
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    except Exception as e:
        state["vision_blocked"] = True
        print(f"[VISION CIRCUIT OPEN] {str(e)[:120]}", flush=True)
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


def _generate_flux_cloudflare(prompt_text, out_jpg, beat_idx=0):
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    angles = ("dramatic close-up", "cinematic medium shot", "low-angle hero frame", "over-the-shoulder film still")
    clean_prompt = (
        f"{prompt_text}. {angles[beat_idx % len(angles)]}, cinematic 35mm movie still, dramatic rim lighting, "
        f"rich dark shadows, sharp focus on main subject, ultra detailed, photorealistic cinema aesthetic, "
        f"strictly NO text, NO title letters, NO watermark, NO poster."
    )[:1800]
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
            json={"prompt": clean_prompt, "steps": 6},
            timeout=(5, 18),
        )
        if r.status_code != 200:
            print(f"[CF FLUX ERR] HTTP {r.status_code}: {r.text[:140]}", flush=True)
            return False
        b64_img = (r.json().get("result") or {}).get("image")
        if b64_img:
            return _frame_image_9x16(base64.b64decode(b64_img), out_jpg)
    except Exception as e:
        print(f"[CF FLUX EXC] {e}", flush=True)
    return False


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
                for b in ir.json().get("backdrops", [])[:24]:
                    if b.get("iso_639_1") is None and b.get("file_path"):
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


def _vision_pick_best_image(candidate_paths, expected_subject, narration, state, min_score=6):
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
            f"Pick the ONE image index that clearly matches the narration (reject cast posters/logos with low score). "
            f"Return STRICT JSON: {{\"best_index\": 0, \"score\": 1-10}}."
        )
    })
    data = _gemini_vision_rest(parts, state)
    if not data:
        return None
    bi = int(data.get("best_index", -1))
    sc = int(data.get("score", 0))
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
    if state["ytdlp_blocked"] or state["vision_blocked"]:
        return None, None, None
    target = f"ytsearch1:{scene_query} clip" if scene_query else (f"https://www.youtube.com/watch?v={yt_keys[0]}" if yt_keys else None)
    if not target:
        return None, None, None

    vid_id, stream_url = _resolve_ytdlp_stream_fast(target, state)
    if not stream_url:
        return None, None, None

    base_off = (idx % 3) * 10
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
        return None, None, None

    best_idx = _vision_pick_best_image([fp for _, _, fp in cand_frames], expected_subject, narration, state, min_score=6)
    if best_idx is None:
        return None, None, None

    chosen_ts, chosen_key, chosen_jpg = cand_frames[best_idx]
    if not claim_fn(chosen_key, dry_run=False):
        return None, None, None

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
            ref_jpg = os.path.join(work_dir, f"clip_ref_{idx:02d}.jpg")
            with open(chosen_jpg, "rb") as f:
                _frame_image_9x16(f.read(), ref_jpg)
            return out_mp4, ref_jpg, chosen_key
    except Exception:
        pass
    return None, None, None


def _verify_and_locate_callout(image_path, target_desc, state):
    if state["vision_blocked"] or not target_desc or not os.path.exists(image_path):
        return None
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    parts = [
        {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
        {"text": f"Inspect this 9:16 image. Is '{target_desc}' clearly visible as a physical visual subject (NOT text)? Return STRICT JSON: {{\"visible\": true/false, \"box\": [ymin, xmin, ymax, xmax]}} (0-1000 ints)."},
    ]
    data = _gemini_vision_rest(parts, state)
    if data and data.get("visible") and isinstance(data.get("box"), list) and len(data["box"]) == 4:
        ymin, xmin, ymax, xmax = [max(0, min(1000, int(v))) for v in data["box"]]
        if (ymax - ymin) >= 35 and (xmax - xmin) >= 35 and ymin >= 210 and ymax <= 920:
            return (ymin, xmin, ymax, xmax)
    return None


def _render_targeted_callout(callout_type, norm_box, out_png):
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    ymin, xmin, ymax, xmax = norm_box
    x0, y0 = int(xmin / 1000.0 * VIDEO_W), int(ymin / 1000.0 * VIDEO_H)
    x1, y1 = int(xmax / 1000.0 * VIDEO_W), int(ymax / 1000.0 * VIDEO_H)
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    red, white = (239, 35, 60, 255), (255, 255, 255, 245)

    if callout_type == "red_circle":
        rad = max(70, min(195, int(max(x1 - x0, y1 - y0) * 0.54)))
        d.ellipse([cx - rad - 4, cy - rad - 4, cx + rad + 4, cy + rad + 4], outline=white, width=14)
        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=red, width=9)
    elif callout_type == "red_arrow":
        sx = max(90, cx - 230) if cx > VIDEO_W // 2 else min(VIDEO_W - 90, cx + 230)
        sy = max(460, cy - 170)
        tx = cx - 40 if sx < cx else cx + 40
        ty = cy - 20
        ang = math.atan2(ty - sy, tx - sx)
        perp = ang + math.pi / 2.0
        w_shaft, head_len = 14, 52
        bx, by = tx - math.cos(ang) * head_len, ty - math.sin(ang) * head_len
        poly = [
            (sx + math.cos(perp) * w_shaft, sy + math.sin(perp) * w_shaft),
            (bx + math.cos(perp) * w_shaft, by + math.sin(perp) * w_shaft),
            (bx + math.cos(perp) * 34, by + math.sin(perp) * 34),
            (tx, ty),
            (bx - math.cos(perp) * 34, by - math.sin(perp) * 34),
            (bx - math.cos(perp) * w_shaft, by - math.sin(perp) * w_shaft),
            (sx - math.cos(perp) * w_shaft, sy - math.sin(perp) * w_shaft),
        ]
        d.polygon(poly, fill=red, outline=white)
        d.line(poly + [poly[0]], fill=white, width=5)
    img.save(out_png)


def _resolve_beat_visual(idx, beat, dur, entity_cache, fallback_assets, work_dir, claim_fn, state):
    vmode = (beat.get("visual_mode") or "ai_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or expected).strip()
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")

    if vmode == "real_scene":
        assets = entity_cache.get(entity) or fallback_assets

        if idx < 10 and not state["ytdlp_blocked"] and not state["vision_blocked"]:
            clip_mp4 = os.path.join(work_dir, f"real_clip_{idx:02d}.mp4")
            mp4_p, ref_jpg, mkey = _extract_unique_moving_scene_clip(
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
                return idx, mp4_p, ref_jpg, True, f"real_video:{entity}", mkey

        stills = assets.get("stills") or fallback_assets.get("stills", [])
        unused_stills = [u for u in stills if claim_fn(f"tmdb:{os.path.basename(u)}", dry_run=True)]
        if unused_stills and not state["vision_blocked"]:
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
                best_i = _vision_pick_best_image([cp for _, cp in cand_items], expected, beat.get("narration", ""), state, min_score=6)
                if best_i is not None:
                    chosen_key, chosen_cp = cand_items[best_i]
                    if claim_fn(chosen_key, dry_run=False):
                        os.replace(chosen_cp, out_jpg)
                        return idx, out_jpg, out_jpg, False, f"real_tmdb_still:{entity}", chosen_key

        if _generate_flux_cloudflare(ai_prompt, out_jpg, beat_idx=idx):
            return idx, out_jpg, out_jpg, False, "flux_ai_dynamic", None

    if _generate_flux_cloudflare(ai_prompt, out_jpg, beat_idx=idx):
        return idx, out_jpg, out_jpg, False, "flux_ai", None

    pool = (entity_cache.get(entity) or fallback_assets).get("stills", [])
    for u in pool:
        mkey = f"tmdb:{os.path.basename(u)}"
        if claim_fn(mkey, dry_run=False):
            r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
            if r.status_code == 200 and _frame_image_9x16(r.content, out_jpg):
                return idx, out_jpg, out_jpg, False, "real_tmdb_emergency", mkey

    raise RuntimeError(f"Could not resolve visual for beat {idx}")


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
    m = (motion or "zoom_in").lower()
    if m == "zoom_out":
        return f"zoompan=z='max(1.10-0.0018*on,1.0)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear,setsar=1"
    if m == "pan_left":
        return f"zoompan=z='1.08':x='max(0,(iw-iw/zoom)*(1-on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear,setsar=1"
    if m == "pan_right":
        return f"zoompan=z='1.08':x='min(iw-iw/zoom,(iw-iw/zoom)*(on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear,setsar=1"
    if m == "shake_hit":
        return f"zoompan=z='if(lt(on,5),1.11-0.008*on,min(zoom+0.0016,1.10))':x='iw/2-(iw/zoom/2)+if(lt(on,6),14*sin(on*3.5),0)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear,setsar=1"
    return f"zoompan=z='min(zoom+0.0018,1.10)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear,setsar=1"


def compose_final_video(script, beat_durs, mixed_m4a, work_dir, final_mp4, past_media_keys=None):
    t0 = time.time()
    beats = script.get("beats", [])

    min_ai = max(1, math.ceil(len(beats) * 0.40))
    ai_indices = [i for i, b in enumerate(beats) if (b.get("visual_mode") or "").lower() == "ai_scene"]
    if len(ai_indices) < min_ai:
        for i in reversed(range(len(beats))):
            if i not in ai_indices and len(ai_indices) < min_ai:
                beats[i]["visual_mode"] = "ai_scene"
                ai_indices.append(i)

    unique_entities = list({(b.get("beat_tmdb_title") or "").strip() for b in beats if (b.get("beat_tmdb_title") or "").strip()})
    fallback_title = script.get("tmdb_search_title") or script.get("franchise", "").split("(")[0].strip()
    if fallback_title and fallback_title not in unique_entities:
        unique_entities.append(fallback_title)

    entity_cache = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_fetch_tmdb_assets_for_entity, ent): ent for ent in unique_entities}
        for f in as_completed(futs):
            entity_cache[futs[f]] = f.result()

    fallback_assets = entity_cache.get(fallback_title, {"stills": [], "yt_keys": []})

    media_lock = threading.Lock()
    used_media = set(past_media_keys or [])
    newly_used_media = []
    state = {"ytdlp_blocked": False, "vision_blocked": False}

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
            ex.submit(_resolve_beat_visual, idx, b, dur, entity_cache, fallback_assets, work_dir, claim_media, state)
            for idx, (b, dur) in enumerate(zip(beats, beat_durs))
        ]
        for f in as_completed(futs):
            idx, media_path, ref_jpg, is_video, src_tag, _ = f.result()
            resolved[idx] = (media_path, ref_jpg, is_video, src_tag)

    t_fetch = time.time() - t0
    visual_report = [r[3] for r in resolved]
    real_count = sum(1 for tag in visual_report if tag.startswith("real_"))
    real_pct = round(100 * real_count / max(1, len(visual_report)))
    ai_pct = 100 - real_pct
    print(f"[TIMING] visuals_fetched={t_fetch:.1f}s | real={real_pct}% ai={ai_pct}% -> {visual_report}", flush=True)

    callouts_used = 0
    seg_paths = []
    for idx, (b, dur, (media_path, ref_jpg, is_video, _)) in enumerate(zip(beats, beat_durs, resolved)):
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

        curr, next_i = "base", 2
        if len(chunks) == 2:
            cap2 = os.path.join(work_dir, f"c_{idx}_2.png")
            _render_caption_png(chunks[1], cap2)
            inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", cap2])
            ht = dur * 0.48
            fc.append(f"[{curr}][1:v]overlay=0:0:enable='lt(t,{ht:.3f})'[c1]")
            fc.append(f"[c1][2:v]overlay=0:0:enable='gte(t,{ht:.3f})'[c2]")
            curr, next_i = "c2", 3
        else:
            fc.append(f"[{curr}][1:v]overlay=0:0[c1]")
            curr = "c1"

        co_type = (b.get("callout_type") or "none").lower()
        co_target = (b.get("callout_target") or "").strip()
        if (not is_video) and co_type in ("red_arrow", "red_circle") and co_target and ref_jpg and callouts_used < 2:
            box = _verify_and_locate_callout(ref_jpg, co_target, state)
            if box:
                co_png = os.path.join(work_dir, f"co_{idx}.png")
                _render_targeted_callout(co_type, box, co_png)
                inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", co_png])
                fc.append(f"[{curr}][{next_i}:v]overlay=0:0:enable='gte(t,0.22)'[co]")
                curr = "co"
                callouts_used += 1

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
