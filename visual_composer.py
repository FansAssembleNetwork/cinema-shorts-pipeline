import os
import io
import re
import json
import math
import subprocess
from concurrent.futures import ThreadPoolExecutor

import requests
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance, ImageOps
from google import genai
from google.genai import types

VIDEO_W, VIDEO_H, FPS = 1080, 1920, 30
OVERSCAN_W, OVERSCAN_H = 810, 1440

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}


def _load_font(size):
    for p in ("/usr/share/fonts/truetype/lato/Lato-Black.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def _fetch_tmdb_textless_stills(search_title, franchise):
    """Fetch clean, textless HD movie/TV backdrops (iso_639_1 is None) so logo/title cards never pollute beats."""
    if not TMDB_API_KEY:
        return []
    clean_urls, fallback_urls, seen = [], [], set()
    queries = [search_title, franchise.split("(")[0].strip()]
    for q in queries:
        if not q:
            continue
        try:
            r = requests.get("https://api.themoviedb.org/3/search/multi",
                             params={"api_key": TMDB_API_KEY, "query": q, "include_adult": "false"}, timeout=6)
            if r.status_code != 200:
                continue
            for item in r.json().get("results", [])[:3]:
                mtype, mid = item.get("media_type"), item.get("id")
                if mtype in ("movie", "tv") and mid:
                    ir = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/images",
                                      params={"api_key": TMDB_API_KEY}, timeout=6)
                    if ir.status_code == 200:
                        for b in ir.json().get("backdrops", [])[:30]:
                            fp = b.get("file_path")
                            if not fp:
                                continue
                            u = f"https://image.tmdb.org/t/p/w1280{fp}"
                            if u in seen:
                                continue
                            seen.add(u)
                            if b.get("iso_639_1") is None:
                                clean_urls.append(u)
                            else:
                                fallback_urls.append(u)
            if len(clean_urls) >= 14:
                break
        except Exception:
            continue
    return (clean_urls + fallback_urls)[:24]


def _extract_trailer_microclip(query, dur, out_mp4):
    try:
        raw_url = subprocess.check_output(
            ["yt-dlp", "-g", "-f", "best[height<=720][ext=mp4]/best[height<=720]", f"ytsearch1:{query} official trailer"],
            stderr=subprocess.DEVNULL, timeout=10
        ).decode().strip().splitlines()[0]
        if not raw_url.startswith("http"):
            return False
        subprocess.run([
            "ffmpeg", "-y", "-ss", "00:00:25", "-t", f"{dur:.2f}", "-i", raw_url,
            "-an", "-vf", f"scale=-2:{VIDEO_H},crop={VIDEO_W}:{VIDEO_H},fps={FPS},format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", out_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        return os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 30000
    except Exception:
        return False


def _frame_image_9x16(img_bytes, out_jpg):
    src = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = src.size
    if w / float(h) > 1.1:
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


def _generate_gemini_scene(prompt_text, out_jpg):
    if not GEMINI_API_KEY:
        return False
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        styled = f"{prompt_text}. Cinematic 3D film still, dramatic lighting, vertical 9:16 composition, crisp detail, zero text, zero watermark."
        resp = client.models.generate_content(
            model="gemini-2.5-flash-image",
            contents=styled,
            config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
        )
        for cand in (resp.candidates or []):
            for part in (cand.content.parts or []):
                if getattr(part, "inline_data", None) and part.inline_data.data:
                    return _frame_image_9x16(part.inline_data.data, out_jpg)
    except Exception:
        pass
    return False


def _verify_and_locate_callout(image_path, target_desc):
    """
    Use Gemini Vision to verify that `target_desc` is ACTUALLY visible in `image_path`
    and return its exact normalized [ymin, xmin, ymax, xmax] bounding box (0-1000).
    Returns None if not clearly present — preventing random misplaced arrows/circles forever!
    """
    if not GEMINI_API_KEY or not target_desc or not os.path.exists(image_path):
        return None
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        with open(image_path, "rb") as f:
            img_bytes = f.read()
        prompt = (
            f"Inspect this vertical 9:16 image carefully. Is '{target_desc}' clearly and unmistakably visible "
            f"as a distinct visual subject (NOT text/logo)? "
            f"Return STRICT JSON: {{\"visible\": true/false, \"box\": [ymin, xmin, ymax, xmax]}} "
            f"where coordinates are integers from 0 to 1000. If unsure or not visible, return {{\"visible\": false, \"box\": []}}."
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
    """Draw a crisp red circle or dynamically angled red arrow pointing directly at the Vision-verified box."""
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
        # Aim arrow from the side with more free room directly toward the edge of the target box
        sx = max(90, cx - 230) if cx > VIDEO_W // 2 else min(VIDEO_W - 90, cx + 230)
        sy = max(460, cy - 170)
        tx = cx - 45 if sx < cx else cx + 45
        ty = cy - 25
        ang = math.atan2(ty - sy, tx - sx)
        perp = ang + math.pi / 2.0
        w_shaft = 14
        head_len = 52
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


def _download_tmdb_pool_local(tmdb_urls, work_dir):
    local_imgs = []
    def _dl(idx_u):
        idx, u = idx_u
        out_p = os.path.join(work_dir, f"tmdb_{idx:02d}.jpg")
        try:
            r = requests.get(u, headers=HTTP_HEADERS, timeout=8)
            if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_p):
                return out_p
        except Exception:
            pass
        return None
    with ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(_dl, enumerate(tmdb_urls[:16])):
            if res:
                local_imgs.append(res)
    return local_imgs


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
    tmdb_urls = _fetch_tmdb_textless_stills(script.get("tmdb_search_title") or script.get("title", ""), script.get("franchise", ""))
    tmdb_locals = _download_tmdb_pool_local(tmdb_urls, work_dir)

    ai_budget = 4
    callouts_used = 0
    seg_paths = []

    for idx, (b, dur) in enumerate(zip(beats, beat_durs)):
        seg_mp4 = os.path.join(work_dir, f"seg_{idx:02d}.mp4")
        vsrc = (b.get("visual_source") or "tmdb_still").lower()
        co_type = (b.get("callout_type") or "none").lower()
        co_target = (b.get("callout_target") or "").strip()
        is_video_base, base_path = False, None

        # Prefer AI close-up whenever the beat has a specific clue target or unfilmed scene
        wants_ai = (vsrc == "ai_scene") or (co_type in ("red_arrow", "red_circle") and bool(co_target))

        if vsrc == "trailer" and not wants_ai and idx < 5:
            tr_mp4 = os.path.join(work_dir, f"tr_{idx:02d}.mp4")
            if _extract_trailer_microclip(b.get("trailer_search") or script.get("tmdb_search_title", ""), dur, tr_mp4):
                base_path, is_video_base = tr_mp4, True

        if not base_path and wants_ai and ai_budget > 0:
            ai_jpg = os.path.join(work_dir, f"ai_{idx:02d}.jpg")
            if _generate_gemini_scene(b.get("ai_scene_prompt") or b["narration"], ai_jpg):
                base_path = ai_jpg
                ai_budget -= 1

        if not base_path and tmdb_locals:
            base_path = tmdb_locals[idx % len(tmdb_locals)]

        if not base_path:
            ai_jpg = os.path.join(work_dir, f"ai_fb_{idx:02d}.jpg")
            if _generate_gemini_scene(b.get("ai_scene_prompt") or b["narration"], ai_jpg):
                base_path = ai_jpg
            else:
                raise RuntimeError("No visuals available for beat.")

        words = b["narration"].strip().split()
        chunks = [" ".join(words)] if len(words) <= 5 else [" ".join(words[:(len(words)+1)//2]), " ".join(words[(len(words)+1)//2:])]
        cap1 = os.path.join(work_dir, f"c_{idx}_1.png")
        _render_caption_png(chunks[0], cap1)
        inputs = ["-i", base_path, "-loop", "1", "-t", f"{dur:.3f}", "-i", cap1]
        nf = max(1, int(round(dur * FPS)))

        fc = [f"[0:v]format=rgba[base]" if is_video_base else f"[0:v]{_motion_expr(b.get('motion'), nf)},format=rgba[base]"]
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

        # Vision-verified dynamic callout ONLY if target actually exists inside this image!
        if (not is_video_base) and co_type in ("red_arrow", "red_circle") and co_target and callouts_used < 2:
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
