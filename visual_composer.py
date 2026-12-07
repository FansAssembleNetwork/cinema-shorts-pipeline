import os
import io
import re
import json
import math
import base64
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
        bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(radius=30))).enhance(0.40)
        fg_w = OVERSCAN_W
        fg_h = min(int(OVERSCAN_H * 0.64), int(fg_w * (h / float(w))))
        fg = ImageEnhance.Contrast(ImageOps.fit(src, (fg_w, fg_h), method=Image.Resampling.LANCZOS)).enhance(1.08)
        bg.paste(fg, (0, (OVERSCAN_H - fg_h) // 2 + 35))
        final_im = bg
    else:
        final_im = ImageEnhance.Contrast(ImageOps.fit(src, (OVERSCAN_W, OVERSCAN_H), method=Image.Resampling.LANCZOS)).enhance(1.06)
    final_im.save(out_jpg, format="JPEG", quality=92)
    return True


def _generate_flux_cloudflare(prompt_text, out_jpg):
    """100% Free Forever AI Image Generation via Cloudflare Workers AI (FLUX.1 Schnell, 10k Neurons/day free)."""
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    clean_prompt = (
        f"{prompt_text}. Cinematic 35mm movie still, dramatic rim lighting, rich dark shadows, "
        f"sharp focus on main subject, ultra detailed, photorealistic cinema aesthetic, "
        f"strictly NO text, NO title letters, NO watermark, NO collage."
    )[:1800]
    try:
        r = requests.post(
            url,
            headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
            json={"prompt": clean_prompt, "steps": 6},
            timeout=25,
        )
        if r.status_code != 200:
            print(f"[CF FLUX ERR] HTTP {r.status_code}: {r.text[:180]}", flush=True)
            return False
        data = r.json()
        b64_img = (data.get("result") or {}).get("image")
        if b64_img:
            return _frame_image_9x16(base64.b64decode(b64_img), out_jpg)
    except Exception as e:
        print(f"[CF FLUX EXC] {e}", flush=True)
    return False


def _fetch_tmdb_stills_for_entity(entity_title):
    """Fetch textless HD stills/episode stills specifically for THIS beat's movie or TV series."""
    if not TMDB_API_KEY or not entity_title:
        return []
    clean_urls, seen = [], set()
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/search/multi",
            params={"api_key": TMDB_API_KEY, "query": entity_title, "include_adult": "false"},
            timeout=6,
        )
        if r.status_code != 200:
            return []
        for item in r.json().get("results", [])[:2]:
            mtype, mid = item.get("media_type"), item.get("id")
            if mtype not in ("movie", "tv") or not mid:
                continue
            ir = requests.get(
                f"https://api.themoviedb.org/3/{mtype}/{mid}/images",
                params={"api_key": TMDB_API_KEY},
                timeout=6,
            )
            if ir.status_code == 200:
                for b in ir.json().get("backdrops", [])[:12]:
                    if b.get("iso_639_1") is None and b.get("file_path"):
                        u = f"https://image.tmdb.org/t/p/w1280{b['file_path']}"
                        if u not in seen:
                            seen.add(u)
                            clean_urls.append(u)
            if len(clean_urls) >= 6:
                break
    except Exception as e:
        print(f"[TMDB ENTITY ERR] {entity_title}: {e}", flush=True)
    return clean_urls[:6]


def _extract_yt_scene_still(scene_query, out_jpg):
    """Grab a real HD frame directly from a matching YouTube movie/series scene clip via yt-dlp."""
    if not scene_query:
        return False
    try:
        raw_url = subprocess.check_output(
            ["yt-dlp", "--no-playlist", "-g", "-f", "best[height<=720][ext=mp4]/best[height<=720]", f"ytsearch1:{scene_query}"],
            stderr=subprocess.DEVNULL, timeout=10
        ).decode().strip().splitlines()[0]
        if not raw_url.startswith("http"):
            return False
        tmp_frame = out_jpg + ".raw.jpg"
        subprocess.run(
            ["ffmpeg", "-y", "-ss", "00:00:25", "-i", raw_url, "-frames:v", "1", "-q:v", "2", tmp_frame],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12
        )
        if os.path.exists(tmp_frame) and os.path.getsize(tmp_frame) > 15000:
            with open(tmp_frame, "rb") as f:
                ok = _frame_image_9x16(f.read(), out_jpg)
            os.remove(tmp_frame)
            return ok
    except Exception:
        pass
    return False


def _vision_check_relevance(image_path, expected_subject, narration):
    """Free Gemini Vision check: confirms the still actually matches the beat's narration (not a random poster!)."""
    if not GEMINI_API_KEY or not os.path.exists(image_path):
        return True
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        with open(image_path, "rb") as f:
            img_bytes = f.read()
        prompt = (
            f"Narration: '{narration}'\nExpected visual subject: '{expected_subject}'\n"
            f"Does this image clearly show the expected visual subject (NOT a generic ensemble cast poster or unrelated character)? "
            f"Return STRICT JSON: {{\"match\": true/false, \"score\": 1-10}}."
        )
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"), prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        )
        data = json.loads(resp.text)
        return bool(data.get("match")) and int(data.get("score", 0)) >= 7
    except Exception:
        return False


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
        rad = max(75, min(210, int(max(x1 - x0, y1 - y0) * 0.58)))
        d.ellipse([cx - rad - 4, cy - rad - 4, cx + rad + 4, cy + rad + 4], outline=white, width=14)
        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=red, width=9)
    elif callout_type == "red_arrow":
        sx = max(90, cx - 230) if cx > VIDEO_W // 2 else min(VIDEO_W - 90, cx + 230)
        sy = max(460, cy - 170)
        tx = cx - 45 if sx < cx else cx + 45
        ty = cy - 25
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


def _resolve_beat_visual(idx, beat, entity_cache, fallback_urls, work_dir):
    """
    Beat-Synced Visual Queue:
    1. If visual_mode == 'ai_scene' -> Generate exact scene via Cloudflare FLUX.1 Schnell.
    2. If visual_mode == 'tmdb_still' -> Pull still from THIS beat's specific movie/series & verify via Gemini Vision.
       If Vision rejects it as off-topic -> Queue into FLUX.1 Schnell generation immediately!
    3. Fallback -> Per-beat YouTube scene frame -> Entity TMDB still -> Franchise TMDB still.
    """
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")
    vmode = (beat.get("visual_mode") or "ai_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or expected).strip()

    # Path A: Direct AI scene generation for specific clues/theories (e.g. Loki's tree, Doctor Doom, Secret Wars)
    if vmode == "ai_scene":
        if _generate_flux_cloudflare(ai_prompt, out_jpg):
            return idx, out_jpg, "flux_ai"
        if _extract_yt_scene_still(beat.get("scene_clip_query") or expected, out_jpg):
            return idx, out_jpg, "yt_scene_frame"

    # Path B: Real TMDB still from THIS beat's specific movie/show + Gemini Vision relevance check
    entity_urls = entity_cache.get(entity, [])
    for c_i, u in enumerate(entity_urls[:3]):
        try:
            r = requests.get(u, headers=HTTP_HEADERS, timeout=7)
            if r.status_code == 200 and len(r.content) > 15000:
                cand_jpg = os.path.join(work_dir, f"cand_{idx:02d}_{c_i}.jpg")
                if _frame_image_9x16(r.content, cand_jpg):
                    if _vision_check_relevance(cand_jpg, expected, beat.get("narration", "")):
                        os.replace(cand_jpg, out_jpg)
                        return idx, out_jpg, f"tmdb_verified:{entity}"
        except Exception:
            continue

    # Path C: Vision rejected TMDB stills -> Automatically generate exact matching visual in FLUX!
    if _generate_flux_cloudflare(ai_prompt, out_jpg):
        return idx, out_jpg, "flux_ai_queue_fallback"

    # Path D: YouTube scene frame grab for this exact beat
    if _extract_yt_scene_still(beat.get("scene_clip_query") or expected, out_jpg):
        return idx, out_jpg, "yt_scene_frame"

    # Path E: Last-resort entity/franchise still so render never crashes
    pool = entity_urls if entity_urls else fallback_urls
    if pool:
        u = pool[idx % len(pool)]
        try:
            r = requests.get(u, headers=HTTP_HEADERS, timeout=7)
            if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_jpg):
                return idx, out_jpg, "tmdb_last_resort"
        except Exception:
            pass

    raise RuntimeError(f"Could not obtain visual for beat {idx}. Set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.")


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


def compose_final_video(script, beat_durs, mixed_m4a, work_dir, final_mp4):
    beats = script.get("beats", [])

    # Pre-fetch TMDB stills for each unique per-beat entity (e.g., Loki, Spider-Man, Endgame) in parallel
    unique_entities = list({(b.get("beat_tmdb_title") or "").strip() for b in beats if (b.get("beat_tmdb_title") or "").strip()})
    fallback_title = script.get("tmdb_search_title") or script.get("franchise", "").split("(")[0].strip()
    if fallback_title and fallback_title not in unique_entities:
        unique_entities.append(fallback_title)

    entity_cache = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_fetch_tmdb_stills_for_entity, ent): ent for ent in unique_entities}
        for f in as_completed(futs):
            entity_cache[futs[f]] = f.result()

    fallback_urls = entity_cache.get(fallback_title, [])

    # Resolve all beat visuals in parallel (FLUX AI queue + Vision-verified TMDB stills)
    beat_imgs = [None] * len(beats)
    visual_report = [None] * len(beats)
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_resolve_beat_visual, idx, b, entity_cache, fallback_urls, work_dir) for idx, b in enumerate(beats)]
        for f in as_completed(futs):
            idx, img_path, src_tag = f.result()
            beat_imgs[idx] = img_path
            visual_report[idx] = src_tag

    print(f"[VISUAL SYNC REPORT] {visual_report}", flush=True)

    callouts_used = 0
    seg_paths = []
    for idx, (b, dur, base_path) in enumerate(zip(beats, beat_durs, beat_imgs)):
        seg_mp4 = os.path.join(work_dir, f"seg_{idx:02d}.mp4")
        words = b["narration"].strip().split()
        chunks = [" ".join(words)] if len(words) <= 5 else [" ".join(words[:(len(words)+1)//2]), " ".join(words[(len(words)+1)//2:])]

        cap1 = os.path.join(work_dir, f"c_{idx}_1.png")
        _render_caption_png(chunks[0], cap1)
        inputs = ["-i", base_path, "-loop", "1", "-t", f"{dur:.3f}", "-i", cap1]
        nf = max(1, int(round(dur * FPS)))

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
        if co_type in ("red_arrow", "red_circle") and co_target and callouts_used < 2:
            box = _verify_and_locate_callout(base_path, co_target)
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
            "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "17", "-t", f"{dur:.3f}", seg_mp4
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
    return visual_report
