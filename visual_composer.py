import os
import io
import re
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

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


def _fetch_tmdb_stills(search_title, franchise):
    """Fetch 15-25 official HD stills & backdrops from TMDB API (free)."""
    if not TMDB_API_KEY:
        print("[VISUAL WARN] TMDB_API_KEY is not set!", flush=True)
        return []
    urls, seen = [], set()
    queries = [search_title, franchise.split("(")[0].strip(), "Avengers"]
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
                for key in ("backdrop_path", "poster_path"):
                    if item.get(key):
                        u = f"https://image.tmdb.org/t/p/w1280{item[key]}"
                        if u not in seen:
                            seen.add(u)
                            urls.append(u)
                if mtype in ("movie", "tv") and mid:
                    ir = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/images",
                                      params={"api_key": TMDB_API_KEY}, timeout=6)
                    if ir.status_code == 200:
                        for b in ir.json().get("backdrops", [])[:15]:
                            fp = b.get("file_path")
                            if fp:
                                u = f"https://image.tmdb.org/t/p/w1280{fp}"
                                if u not in seen:
                                    seen.add(u)
                                    urls.append(u)
            if len(urls) >= 14:
                break
        except Exception:
            continue
    print(f"[TMDB] Loaded {len(urls)} official HD stills for '{search_title}'", flush=True)
    return urls[:24]


def _extract_trailer_microclip(query, dur, out_mp4):
    """Try extracting a 2.5s muted, vertical-cropped HD micro-clip from an official YouTube trailer via yt-dlp."""
    try:
        raw_url = subprocess.check_output(
            ["yt-dlp", "-g", "-f", "best[height<=720][ext=mp4]/best[height<=720]", f"ytsearch1:{query} official trailer"],
            stderr=subprocess.DEVNULL, timeout=12
        ).decode().strip().splitlines()[0]
        if not raw_url.startswith("http"):
            return False
        subprocess.run([
            "ffmpeg", "-y", "-ss", "00:00:22", "-t", f"{dur:.2f}", "-i", raw_url,
            "-an", "-vf", f"scale=-2:{VIDEO_H},crop={VIDEO_W}:{VIDEO_H},fps={FPS},format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", out_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=18)
        return os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 30000
    except Exception:
        return False


def _frame_image_9x16(img_bytes, out_jpg):
    src = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = src.size
    if w / float(h) > 1.1:
        bg = ImageOps.fit(src, (OVERSCAN_W, OVERSCAN_H), method=Image.Resampling.LANCZOS)
        bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(radius=28))).enhance(0.42)
        fg_w = OVERSCAN_W
        fg_h = min(int(OVERSCAN_H * 0.62), int(fg_w * (h / float(w))))
        fg = ImageEnhance.Contrast(ImageOps.fit(src, (fg_w, fg_h), method=Image.Resampling.LANCZOS)).enhance(1.08)
        bg.paste(fg, (0, (OVERSCAN_H - fg_h) // 2 + 30))
        final_im = bg
    else:
        final_im = ImageEnhance.Contrast(ImageOps.fit(src, (OVERSCAN_W, OVERSCAN_H), method=Image.Resampling.LANCZOS)).enhance(1.06)
    final_im.save(out_jpg, format="JPEG", quality=92)
    return True


def _generate_gemini_scene(prompt_text, out_jpg):
    """Generate original 3D cinematic scene via Gemini free-tier image generation (no watermarks)."""
    if not GEMINI_API_KEY:
        return False
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        styled = f"{prompt_text}. Stylized 3D cinematic film still, dramatic lighting, vertical 9:16 composition, ultra detailed, no text, no watermark."
        resp = client.models.generate_content(
            model="gemini-2.5-flash-image",
            contents=styled,
            config=types.GenerateContentConfig(response_modalities=["IMAGE"]),
        )
        for cand in (resp.candidates or []):
            for part in (cand.content.parts or []):
                if getattr(part, "inline_data", None) and part.inline_data.data:
                    return _frame_image_9x16(part.inline_data.data, out_jpg)
    except Exception as e:
        print(f"[GEMINI IMG SKIP] {e}", flush=True)
    return False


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
    for fsize in (52, 46, 40, 35):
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
        if len(lines) <= 2 or fsize == 35:
            chosen_font, chosen_lines = f_try, lines[:2]
            break
    lws = [d.textbbox((0, 0), ln, font=chosen_font)[2] for ln in chosen_lines]
    lhs = [d.textbbox((0, 0), ln, font=chosen_font)[3] - d.textbbox((0, 0), ln, font=chosen_font)[1] for ln in chosen_lines]
    bw = min(max_w, max(lws) + 2 * pad_x)
    bh = sum(lhs) + 12 * (len(chosen_lines) - 1) + 2 * pad_y
    bx0, by0 = (VIDEO_W - bw) // 2, 270
    d.rounded_rectangle([bx0, by0, bx0 + bw, by0 + bh], radius=24, fill=(255, 255, 255, 248))
    cy = by0 + pad_y - 4
    for ln, lw, lh in zip(chosen_lines, lws, lhs):
        d.text(((VIDEO_W - lw) // 2, cy), ln, font=chosen_font, fill=(12, 14, 20, 255))
        cy += lh + 12
    ov.save(out_png)


def _render_callout(callout_type, out_png):
    img = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    red, white = (239, 35, 60, 255), (255, 255, 255, 245)
    if callout_type == "red_circle":
        d.ellipse([350, 830, 730, 1210], outline=white, width=16)
        d.ellipse([355, 835, 725, 1205], outline=red, width=12)
    elif callout_type == "red_arrow":
        pts = [(230, 740), (265, 705), (470, 910), (485, 865), (515, 990), (390, 960), (435, 945)]
        d.polygon(pts, fill=red, outline=white)
    img.save(out_png)


def _motion_expr(motion, nf):
    m = (motion or "zoom_in").lower()
    if m == "zoom_out":
        return f"zoompan=z='max(1.12-0.0020*on,1.0)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "pan_left":
        return f"zoompan=z='1.10':x='max(0,(iw-iw/zoom)*(1-on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "pan_right":
        return f"zoompan=z='1.10':x='min(iw-iw/zoom,(iw-iw/zoom)*(on/{nf}))':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    if m == "shake_hit":
        return f"zoompan=z='if(lt(on,6),1.13-0.01*on,min(zoom+0.0018,1.12))':x='iw/2-(iw/zoom/2)+if(lt(on,7),18*sin(on*3.5),0)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"
    return f"zoompan=z='min(zoom+0.0020,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={nf}:s=720x1280:fps={FPS},scale={VIDEO_W}:{VIDEO_H}:flags=bilinear"


def compose_final_video(script, beat_durs, mixed_m4a, work_dir, final_mp4):
    beats = script.get("beats", [])
    tmdb_urls = _fetch_tmdb_stills(script.get("tmdb_search_title") or script.get("title", ""), script.get("franchise", ""))
    tmdb_locals = _download_tmdb_pool_local(tmdb_urls, work_dir)

    # Generate up to 3 Gemini AI scenes sequentially for unfilmed theory beats
    ai_budget = 3
    seg_paths = []

    for idx, (b, dur) in enumerate(zip(beats, beat_durs)):
        seg_mp4 = os.path.join(work_dir, f"seg_{idx:02d}.mp4")
        vsrc = (b.get("visual_source") or "tmdb_still").lower()
        is_video_base = False
        base_path = None

        # Tier 1: Try 2.5s muted trailer micro-clip on up to 2 action beats
        if vsrc == "trailer" and idx < 6:
            tr_mp4 = os.path.join(work_dir, f"tr_{idx:02d}.mp4")
            if _extract_trailer_microclip(b.get("trailer_search") or script.get("tmdb_search_title", ""), dur, tr_mp4):
                base_path, is_video_base = tr_mp4, True

        # Tier 2: Gemini native 3D scene for unfilmed theory beats (max 3 per Short)
        if not base_path and vsrc == "ai_scene" and ai_budget > 0:
            ai_jpg = os.path.join(work_dir, f"ai_{idx:02d}.jpg")
            if _generate_gemini_scene(b.get("ai_scene_prompt") or b["narration"], ai_jpg):
                base_path = ai_jpg
                ai_budget -= 1

        # Tier 3: Official TMDB HD still from verified movie pool (guarantees ZERO blank screens)
        if not base_path and tmdb_locals:
            base_path = tmdb_locals[idx % len(tmdb_locals)]

        # Last-resort Gemini image if TMDB_API_KEY was omitted
        if not base_path:
            ai_jpg = os.path.join(work_dir, f"ai_fb_{idx:02d}.jpg")
            if _generate_gemini_scene(b.get("ai_scene_prompt") or b["narration"], ai_jpg):
                base_path = ai_jpg
            else:
                raise RuntimeError("No visuals available: set TMDB_API_KEY in Cloud Run env vars.")

        # Render captions (max 5 words per chunk, upper-middle safe zone)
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

        co = (b.get("callout_type") or "none").lower()
        if co in ("red_arrow", "red_circle"):
            co_png = os.path.join(work_dir, f"co_{idx}.png")
            _render_callout(co, co_png)
            inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", co_png])
            fc.append(f"[{curr}][{next_i}:v]overlay=0:0:enable='gte(t,0.18)'[co]")
            curr = "co"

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
