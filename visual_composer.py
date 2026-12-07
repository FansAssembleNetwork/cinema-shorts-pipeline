import os
import io
import re
import json
import math
import base64
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance, ImageOps
from google import genai
from google.genai import types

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
    """Free Cloudflare Workers AI (FLUX.1 Schnell) for >=40% AI beats & dynamic expansion when cuts aren't found."""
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
            timeout=25,
        )
        if r.status_code != 200:
            print(f"[CF FLUX ERR] HTTP {r.status_code}: {r.text[:160]}", flush=True)
            return False
        b64_img = (r.json().get("result") or {}).get("image")
        if b64_img:
            return _frame_image_9x16(base64.b64decode(b64_img), out_jpg)
    except Exception as e:
        print(f"[CF FLUX EXC] {e}", flush=True)
    return False


def _fetch_tmdb_assets_for_entity(entity_title):
    """Fetch textless HD stills (backdrops + TV episode stills) AND official YouTube trailer/clip keys from TMDB."""
    if not TMDB_API_KEY or not entity_title:
        return {"stills": [], "yt_keys": []}
    stills, yt_keys, seen = [], [], set()
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/search/multi",
            params={"api_key": TMDB_API_KEY, "query": entity_title, "include_adult": "false"},
            timeout=6,
        )
        if r.status_code != 200:
            return {"stills": [], "yt_keys": []}
        for item in r.json().get("results", [])[:2]:
            mtype, mid = item.get("media_type"), item.get("id")
            if mtype not in ("movie", "tv") or not mid:
                continue

            ir = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/images", params={"api_key": TMDB_API_KEY}, timeout=6)
            if ir.status_code == 200:
                for b in ir.json().get("backdrops", [])[:24]:
                    if b.get("iso_639_1") is None and b.get("file_path"):
                        u = f"https://image.tmdb.org/t/p/w1280{b['file_path']}"
                        if u not in seen:
                            seen.add(u)
                            stills.append(u)

            if mtype == "tv":
                for season_num in (2, 1):
                    sr = requests.get(f"https://api.themoviedb.org/3/tv/{mid}/season/{season_num}", params={"api_key": TMDB_API_KEY}, timeout=6)
                    if sr.status_code == 200:
                        for ep in sr.json().get("episodes", [])[:10]:
                            sp = ep.get("still_path")
                            if sp:
                                u = f"https://image.tmdb.org/t/p/w1280{sp}"
                                if u not in seen:
                                    seen.add(u)
                                    stills.append(u)

            vr = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/videos", params={"api_key": TMDB_API_KEY}, timeout=6)
            if vr.status_code == 200:
                for v in vr.json().get("results", []):
                    if v.get("site") == "YouTube" and v.get("key") and v.get("type") in ("Clip", "Trailer", "Teaser"):
                        yt_keys.append(v["key"])

            if len(stills) >= 14:
                break
    except Exception as e:
        print(f"[TMDB ASSETS ERR] {entity_title}: {e}", flush=True)
    return {"stills": stills[:18], "yt_keys": yt_keys[:4]}


def _vision_pick_best_image(candidate_paths, expected_subject, narration, min_score=6):
    """Batched free Gemini Vision check: picks the best matching real frame (or rejects all if none match)."""
    valid = [(i, p) for i, p in enumerate(candidate_paths) if p and os.path.exists(p)]
    if not valid:
        return None
    if not GEMINI_API_KEY:
        return valid[0][0]
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        parts = []
        for idx, p in valid:
            with open(p, "rb") as f:
                parts.append(f"Image {idx}:")
                parts.append(types.Part.from_bytes(data=f.read(), mime_type="image/jpeg"))
        parts.append(
            f"Narration line: '{narration}'\nExpected scene/subject: '{expected_subject}'\n"
            f"Evaluate the numbered images above. Pick the ONE image index that clearly matches the narration/subject "
            f"(reject black frames, studio logos, or unrelated cast posters with a low score). "
            f"Return STRICT JSON: {{\"best_index\": 0, \"score\": 1-10}}."
        )
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=parts,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        )
        data = json.loads(resp.text)
        bi = int(data.get("best_index", -1))
        sc = int(data.get("score", 0))
        if sc >= min_score and any(idx == bi for idx, _ in valid):
            return bi
    except Exception as e:
        print(f"[VISION PICK ERR] {e}", flush=True)
    return None


def _resolve_ytdlp_stream_and_id(target):
    """Resolve direct MP4 URL + video ID via yt-dlp."""
    for clients in ("android_vr,ios,mweb", "tv_embedded,web"):
        try:
            proc = subprocess.run(
                [
                    "yt-dlp", "--no-playlist", "--no-warnings",
                    "--extractor-args", f"youtube:player_client={clients}",
                    "--print", "id", "--print", "urls",
                    "-f", "best[height<=720][ext=mp4]/best[height<=720]",
                    target,
                ],
                capture_output=True, text=True, timeout=12
            )
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
            if len(lines) >= 2 and lines[1].startswith("http"):
                return lines[0], lines[1]
        except Exception:
            continue
    return None, None


def _extract_unique_moving_scene_clip(scene_query, yt_keys, expected_subject, narration, dur, out_mp4, work_dir, idx, claim_fn):
    """
    Cut a unique, non-repeating moving HD micro-clip synced to narration:
    - Never reuses a `(video_id, 15s-bucket)` already claimed in this Short or recent Shorts.
    - Returns `(out_mp4, ref_jpg, media_key)` or `(None, None, None)` so caller dynamically expands AI.
    """
    targets = []
    if scene_query:
        targets.append(f"ytsearch1:{scene_query}")
    for k in (yt_keys or [])[:2]:
        targets.append(f"https://www.youtube.com/watch?v={k}")

    vid_id, stream_url = None, None
    for tgt in targets:
        vid_id, stream_url = _resolve_ytdlp_stream_and_id(tgt)
        if stream_url:
            break
    if not stream_url:
        return None, None, None

    # Offset candidate timestamps per beat so adjacent beats sample distinct scenes
    base_off = (idx % 3) * 9
    timestamps = (16 + base_off, 44 + base_off, 74 + base_off)
    cand_frames = []
    for t_i, ts in enumerate(timestamps):
        mkey = f"yt:{vid_id}:{ts // 15}"
        if not claim_fn(mkey, dry_run=True):
            continue
        fp = os.path.join(work_dir, f"clip_probe_{idx:02d}_{t_i}.jpg")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", str(ts), "-i", stream_url, "-frames:v", "1", "-q:v", "4", fp],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
            )
            if os.path.exists(fp) and os.path.getsize(fp) > 8000:
                cand_frames.append((ts, mkey, fp))
        except Exception:
            continue

    if not cand_frames:
        return None, None, None

    best_idx = _vision_pick_best_image([fp for _, _, fp in cand_frames], expected_subject, narration, min_score=6)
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
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2+30,fps={FPS},tpad=stop_mode=clone:stop_duration=2,format=yuv420p"
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", str(chosen_ts), "-t", f"{dur + 0.15:.3f}", "-i", stream_url,
                "-an", "-vf", vf,
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-t", f"{dur:.3f}", out_mp4
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=22
        )
        if os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 35000:
            ref_jpg = os.path.join(work_dir, f"clip_ref_{idx:02d}.jpg")
            with open(chosen_jpg, "rb") as f:
                _frame_image_9x16(f.read(), ref_jpg)
            return out_mp4, ref_jpg, chosen_key
    except Exception as e:
        print(f"[CLIP CUT ERR] beat {idx}: {e}", flush=True)
    return None, None, None


def _verify_and_locate_callout(image_path, target_desc):
    if not GEMINI_API_KEY or not target_desc or not os.path.exists(image_path):
        return None
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        with open(image_path, "rb") as f:
            img_bytes = f.read()
        prompt = (
            f"Inspect this 9:16 image. Is '{target_desc}' clearly visible as a physical visual subject (NOT text)? "
            f"Return STRICT JSON: {{\"visible\": true/false, \"box\": [ymin, xmin, ymax, xmax]}} (0-1000 ints)."
        )
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"), prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        )
        data = json.loads(resp.text)
        if data.get("visible") and isinstance(data.get("box"), list) and len(data["box"]) == 4:
            ymin, xmin, ymax, xmax = [max(0, min(1000, int(v))) for v in data["box"]]
            if (ymax - ymin) >= 35 and (xmax - xmin) >= 35 and ymin >= 210 and ymax <= 920:
                return (ymin, xmin, ymax, xmax)
    except Exception:
        pass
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


def _resolve_beat_visual(idx, beat, dur, entity_cache, fallback_assets, work_dir, claim_fn):
    """
    Variable Hybrid Resolver (40% Minimum AI Floor + Zero Repeated Images):
    - If `visual_mode == 'real_scene'`:
      1. Try an UNUSED, Vision-verified moving scene cut.
      2. Else try an UNUSED, Vision-verified TMDB still (never reusing any still from this Short or recent Shorts!).
      3. Else dynamically expand into Cloudflare FLUX.1 Schnell AI (so mix can smoothly shift to 65%/75%/85% AI without breaking).
    - If `visual_mode == 'ai_scene'` (guaranteed >= 40% of beats):
      1. Generate a fresh, unique Cloudflare FLUX.1 Schnell scene.
    """
    vmode = (beat.get("visual_mode") or "ai_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or expected).strip()
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")

    if vmode == "real_scene":
        assets = entity_cache.get(entity) or fallback_assets

        # Tier 1: Unique moving video clip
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
        )
        if mp4_p:
            return idx, mp4_p, ref_jpg, True, f"real_video:{entity}", mkey

        # Tier 2: Unique, UNUSED TMDB still verified by Gemini Vision
        stills = assets.get("stills") or fallback_assets.get("stills", [])
        unused_stills = [u for u in stills if claim_fn(f"tmdb:{os.path.basename(u)}", dry_run=True)]
        cand_items = []
        for c_i, u in enumerate(unused_stills[:4]):
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=7)
                if r.status_code == 200 and len(r.content) > 15000:
                    cp = os.path.join(work_dir, f"tmdb_cand_{idx:02d}_{c_i}.jpg")
                    if _frame_image_9x16(r.content, cp):
                        cand_items.append((f"tmdb:{os.path.basename(u)}", cp))
            except Exception:
                continue

        if cand_items:
            best_i = _vision_pick_best_image([cp for _, cp in cand_items], expected, beat.get("narration", ""), min_score=6)
            if best_i is not None:
                chosen_key, chosen_cp = cand_items[best_i]
                if claim_fn(chosen_key, dry_run=False):
                    os.replace(chosen_cp, out_jpg)
                    return idx, out_jpg, out_jpg, False, f"real_tmdb_still:{entity}", chosen_key

        # Tier 3: Real cut not found or failed Vision sync -> Dynamically expand AI (never reuse an image!)
        if _generate_flux_cloudflare(ai_prompt, out_jpg, beat_idx=idx):
            return idx, out_jpg, out_jpg, False, "flux_ai_dynamic", None

    # Guaranteed >= 40% AI beats (always unique, never reused)
    if _generate_flux_cloudflare(ai_prompt, out_jpg, beat_idx=idx):
        return idx, out_jpg, out_jpg, False, "flux_ai", None

    # Emergency unused TMDB still ONLY if Cloudflare API itself errored out
    pool = (entity_cache.get(entity) or fallback_assets).get("stills", [])
    for u in pool:
        mkey = f"tmdb:{os.path.basename(u)}"
        if claim_fn(mkey, dry_run=False):
            r = requests.get(u, headers=HTTP_HEADERS, timeout=7)
            if r.status_code == 200 and _frame_image_9x16(r.content, out_jpg):
                return idx, out_jpg, out_jpg, False, "real_tmdb_emergency", mkey

    raise RuntimeError(f"Could not generate or fetch a unique visual for beat {idx}")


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
        return f"zoompan=z='max(1.10-0.0018*on,1.0)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "pan_left":
        return f"zoompan=z='1.08':x='max(0,(iw-iw/zoom)*(1-on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "pan_right":
        return f"zoompan=z='1.08':x='min(iw-iw/zoom,(iw-iw/zoom)*(on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "shake_hit":
        return f"zoompan=z='if(lt(on,5),1.11-0.008*on,min(zoom+0.0016,1.10))':x='iw/2-(iw/zoom/2)+if(lt(on,6),14*sin(on*3.5),0)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    return f"zoompan=z='min(zoom+0.0018,1.10)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"


def compose_final_video(script, beat_durs, mixed_m4a, work_dir, final_mp4, past_media_keys=None):
    beats = script.get("beats", [])

    # Enforce MINIMUM 40% AI floor (never force AI beats down; AI can freely expand above 40% if cuts aren't found)
    min_ai = max(1, math.ceil(len(beats) * 0.40))
    ai_indices = [i for i, b in enumerate(beats) if (b.get("visual_mode") or "").lower() == "ai_scene"]
    if len(ai_indices) < min_ai:
        # Promote late-arc theory/twist beats first so the climax gets custom AI visuals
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

    # Thread-safe zero-repeat registry shared across all beats AND seeded with past Shorts' used media
    media_lock = threading.Lock()
    used_media = set(past_media_keys or [])
    newly_used_media = []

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
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [
            ex.submit(_resolve_beat_visual, idx, b, dur, entity_cache, fallback_assets, work_dir, claim_media)
            for idx, (b, dur) in enumerate(zip(beats, beat_durs))
        ]
        for f in as_completed(futs):
            idx, media_path, ref_jpg, is_video, src_tag, _ = f.result()
            resolved[idx] = (media_path, ref_jpg, is_video, src_tag)

    visual_report = [r[3] for r in resolved]
    real_count = sum(1 for tag in visual_report if tag.startswith("real_"))
    ai_count = len(visual_report) - real_count
    real_pct = round(100 * real_count / max(1, len(visual_report)))
    ai_pct = 100 - real_pct
    print(f"[VISUAL MIX] real={real_count}/{len(visual_report)} ({real_pct}%), ai={ai_count} ({ai_pct}%) -> {visual_report}", flush=True)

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
            fc = [f"[0:v]setpts=PTS-STARTPTS,fps={FPS},format=rgba[base]"]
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
            box = _verify_and_locate_callout(ref_jpg, co_target)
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
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "17", "-t", f"{dur:.3f}", seg_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seg_paths.append(seg_mp4)

    concat_txt = os.path.join(work_dir, "vid_concat.txt")
    with open(concat_txt, "w", encoding="utf-8") as vf:
        for sp in seg_paths:
            vf.write(f"file '{sp}'\n")
    raw_mp4 = os.path.join(work_dir, "raw_concat.mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-c:v", "copy", raw_mp4],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([
        "ffmpeg", "-y", "-i", raw_mp4, "-i", mixed_m4a, "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-profile:v", "high", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "copy", "-movflags", "+faststart", final_mp4
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return visual_report, real_pct, ai_pct, newly_used_media
