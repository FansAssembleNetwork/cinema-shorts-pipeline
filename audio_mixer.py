import os
import re
import math
import wave
import struct
import random
import urllib.parse
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from google.cloud import texttospeech

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Frame616AudioBot/3.3)"}


def _clean_for_tts(text):
    s = re.sub(r"\bMCU\b", "M.C.U.", text)
    s = re.sub(r"\bDCU\b", "D.C.U.", s)
    s = re.sub(r"\bHBO\b", "H.B.O.", s)
    s = re.sub(r"\bTVA\b", "T.V.A.", s)
    s = re.sub(r"\bRDJ\b", "Robert Downey Junior", s)
    return s.strip()


def _write_wav(path, samples, sr=44100, peak=0.75):
    mx = max((abs(v) for v in samples), default=1.0)
    scale = (peak / mx) if mx > 1e-6 else 1.0
    buf = bytearray(len(samples) * 2)
    for i, v in enumerate(samples):
        clamped = max(-0.95, min(0.95, v * scale))
        struct.pack_into("<h", buf, i * 2, int(clamped * 32767))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf)


_BGM_REJECT_RE = re.compile(
    r"\b(feat\.|ft\.|metallica|rock|metal|guitar|remix|karaoke|ringtone|podcast|dialogue|interview|8-bit|lullaby|vocal|singer|pop|rap|hip\s*hop|parody|tik\s*tok|version|pt\.\s*2)\b",
    flags=re.IGNORECASE,
)


def _fetch_movie_bgm_itunes(base_query, music_mode, out_wav, work_dir):
    """Fetch official movie/series instrumental soundtrack preview via Apple iTunes Search API (0 keys, never expires)."""
    print(f"[BGM MODE] music_mode={music_mode!r} query={base_query!r}", flush=True)
    if (music_mode or "").upper() != "ICONIC_OST":
        return False
    q_base = re.sub(r"[^A-Za-z0-9\s:&'-]+", " ", (base_query or "").strip()).strip()
    if not q_base:
        return False

    # Map unreleased sequels/spin-offs to their released franchise soundtracks on Apple iTunes
    franchise_roots = [
        (("jumanji",), "Jumanji Henry Jackman"),
        (("godzilla", "kong", "supernova", "monsterverse"), "Godzilla x Kong"),
        (("dune", "arrakis", "atreides"), "Dune Hans Zimmer"),
        (("avengers", "doomsday", "secret wars", "doctor doom"), "Avengers Alan Silvestri"),
        (("spider-man", "spiderman", "brand new day", "venom"), "Spider-Man Michael Giacchino"),
        (("harry potter", "hogwarts", "wizarding"), "Harry Potter John Williams"),
        (("batman", "gotham"), "The Batman Michael Giacchino"),
        (("superman", "man of tomorrow"), "Superman Hans Zimmer"),
        (("star wars", "starfighter", "mandalorian"), "Star Wars John Williams"),
        (("house of the dragon", "game of thrones", "targaryen", "dunk"), "House of the Dragon Ramin Djawadi"),
        (("stranger things", "hawkins"), "Stranger Things Kyle Dixon"),
        (("lord of the rings", "gollum"), "Lord of the Rings Howard Shore"),
        (("avatar",), "Avatar James Horner"),
        (("deadpool", "wolverine"), "Deadpool Wolverine"),
        (("loki",), "Loki Natalie Holt"),
    ]
    q_low = q_base.lower()
    root_q = next((fq for kws, fq in franchise_roots if any(k in q_low for k in kws)), "")

    queries = [f"{q_base} original motion picture soundtrack", f"{q_base} soundtrack"]
    if root_q and root_q.lower() not in q_low:
        queries.extend([f"{root_q} original motion picture soundtrack", f"{root_q} soundtrack"])
    else:
        queries.append(f"{q_base} theme")
    best_url, best_score, best_label = None, -1, ""

    for sq in queries:
        try:
            r = requests.get(
                "https://itunes.apple.com/search",
                params={"term": sq, "media": "music", "entity": "song", "limit": 12, "country": "US"},
                headers=HTTP_HEADERS,
                timeout=(4, 7),
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("results", []):
                purl = (item.get("previewUrl") or "").strip()
                if not purl or not purl.startswith("http"):
                    continue
                tname = (item.get("trackName") or "").strip()
                cname = (item.get("collectionName") or "").strip()
                aname = (item.get("artistName") or "").strip()
                genre = (item.get("primaryGenreName") or "").strip()
                blob = f"{tname} {cname} {aname}"
                if _BGM_REJECT_RE.search(blob):
                    continue

                score = 0
                if genre.lower() in ("soundtrack", "classical", "instrumental", "tv soundtrack"):
                    score += 35
                if any(k in blob.lower() for k in ("soundtrack", "score", "motion picture", "theme", "suite", "main title")):
                    score += 25
                if any(k in tname.lower() for k in ("theme", "suite", "main title", "end credits", "overture", "portal", "destiny")):
                    score += 15
                q_toks = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", q_base) if w.lower() not in ("the", "and", "part", "movie", "series")}
                b_toks = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", blob)}
                score += len(q_toks & b_toks) * 12

                if score > best_score:
                    best_score = score
                    best_url = purl
                    best_label = f"{aname} - {tname} ({cname})"
        except Exception:
            continue
        if best_score >= 60:
            break

    if not best_url or best_score < 25:
        return False

    tmp_m4a = os.path.join(work_dir, "itunes_bgm.m4a")
    try:
        rr = requests.get(best_url, headers=HTTP_HEADERS, timeout=(4, 10))
        if rr.status_code != 200 or len(rr.content) < 50000:
            return False
        with open(tmp_m4a, "wb") as fp:
            fp.write(rr.content)

        cdur = get_duration(tmp_m4a)
        if cdur >= 16.0:
            seg = max(14.0, min(28.0, cdur - 0.5))
            fc = (
                f"[0:a]atrim=0:{seg:.2f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.6[a1];"
                f"[0:a]atrim=0:{seg:.2f},asetpts=PTS-STARTPTS[a2];"
                f"[a1][a2]acrossfade=d=2.0:c1=tri:c2=tri,"
                f"highpass=f=65,lowpass=f=5600,atrim=0:64,asetpts=PTS-STARTPTS[out]"
            )
            subprocess.run([
                "ffmpeg", "-y", "-i", tmp_m4a,
                "-filter_complex", fc, "-map", "[out]",
                "-vn", "-ar", "44100", "-ac", "2", out_wav,
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=14)
        else:
            subprocess.run([
                "ffmpeg", "-y", "-stream_loop", "4", "-i", tmp_m4a, "-t", "64",
                "-vn", "-ar", "44100", "-ac", "2",
                "-af", "highpass=f=65,lowpass=f=5600,afade=t=in:st=0:d=0.6",
                out_wav,
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=14)

        if os.path.exists(out_wav) and os.path.getsize(out_wav) > 200000:
            print(f"[BGM AUTO-ITUNES] Loaded '{best_label}' (score={best_score})", flush=True)
            return True
    except Exception as e:
        print(f"[BGM ITUNES SKIP] {e}", flush=True)
    return False


_PROVEN_CINEMA_PIANO_STRINGS = [
    ("jamendo-606800", "01-2261117-Nargo-Fading Hope _ver 2_.mp3"),
]


def _fetch_bgm_internet_archive(theme, out_wav, work_dir):
    """Fetch emotional mystery piano & orchestral strings CC music matching OMBIPzj8Jw4's clean cinema vibe."""
    mood_queries = {
        "marvel_epic": "cinematic emotional piano strings orchestral",
        "dragon_fantasy": "dark cello piano fantasy orchestral",
        "wizarding_magic": "magical emotional piano strings orchestral",
        "dune_scifi": "cinematic ambient piano strings mystery",
        "monsterverse_titan": "dark suspense piano cello orchestral",
        "batman_noir": "dark noir cello piano suspense",
        "starwars_space": "cinematic emotional orchestral strings piano",
        "stranger_synth": "dark atmospheric mystery piano synth",
        "mystery_dark": "emotional mystery piano strings cinematic",
    }
    kw = mood_queries.get(theme, "emotional mystery piano strings cinematic")

    def _download_and_prepare(ident, fname, start_ss="00:00:08"):
        dl_url = f"https://archive.org/download/{ident}/{urllib.parse.quote(fname)}"
        tmp_mp3 = os.path.join(work_dir, "ia_bgm.mp3")
        ar = requests.get(dl_url, headers=HTTP_HEADERS, timeout=(4, 12))
        if ar.status_code == 200 and len(ar.content) > 250_000:
            with open(tmp_mp3, "wb") as fp:
                fp.write(ar.content)
            subprocess.run([
                "ffmpeg", "-y", "-stream_loop", "1", "-ss", start_ss, "-t", "64", "-i", tmp_mp3,
                "-vn", "-ar", "44100", "-ac", "2",
                "-af", "highpass=f=65,lowpass=f=5400,afade=t=in:st=0:d=0.8",
                out_wav
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=14)
            if os.path.exists(out_wav) and os.path.getsize(out_wav) > 200000:
                print(f"[BGM AUTO-IA] Loaded {ident}/{fname}", flush=True)
                return True
        return False

    try:
        r = requests.get(
            "https://archive.org/advancedsearch.php",
            params={"q": f'mediatype:audio AND ({kw}) AND licenseurl:*creativecommons*', "fl[]": "identifier", "rows": 6, "output": "json"},
            headers=HTTP_HEADERS, timeout=(4, 8),
        )
        docs = r.json().get("response", {}).get("docs", []) if r.status_code == 200 else []
        random.shuffle(docs)
        for d in docs[:2]:
            ident = d.get("identifier")
            if not ident:
                continue
            fr = requests.get(f"https://archive.org/metadata/{ident}/files", headers=HTTP_HEADERS, timeout=(4, 6))
            if fr.status_code != 200:
                continue
            for fobj in fr.json().get("result", []):
                fname = fobj.get("name", "")
                fsize = int(fobj.get("size") or 0)
                low_fn = fname.lower()
                if not low_fn.endswith(".mp3") or not (400_000 <= fsize <= 10_000_000):
                    continue
                if any(bad in low_fn for bad in ("vocal", "metal", "rock", "rap", "speech", "podcast", "drums", "techno")):
                    continue
                if _download_and_prepare(ident, fname, start_ss="00:00:10"):
                    return True
    except Exception as e:
        print(f"[BGM IA SEARCH SKIP] {e}", flush=True)

    # Proven fast fallback: the exact OMBIPzj8Jw4 emotional piano + strings track
    for ident, fname in _PROVEN_CINEMA_PIANO_STRINGS:
        try:
            if _download_and_prepare(ident, fname, start_ss="00:00:12"):
                return True
        except Exception as e:
            print(f"[BGM IA FALLBACK SKIP] {ident}: {e}", flush=True)
    return False



def _synth_smooth_cinematic_pad(out_wav, theme="mystery_dark", sr=44100):
    dur = 16.0
    n = int(sr * dur)
    two_pi = 2.0 * math.pi
    progressions = {
        "marvel_epic": [(110.0, 130.81, 164.81), (87.31, 130.81, 174.61), (98.00, 146.83, 196.00), (110.0, 164.81, 220.0)],
        "dragon_fantasy": [(146.83, 174.61, 220.0), (130.81, 174.61, 220.0), (116.54, 146.83, 174.61), (110.0, 138.59, 164.81)],
        "wizarding_magic": [(164.81, 196.0, 246.94), (146.83, 196.0, 246.94), (130.81, 164.81, 196.0), (123.47, 155.56, 185.0)],
        "dune_scifi": [(73.42, 110.0, 146.83), (65.41, 98.00, 130.81), (82.41, 110.0, 164.81), (73.42, 110.0, 146.83)],
        "monsterverse_titan": [(65.41, 98.00, 130.81), (61.74, 92.50, 123.47), (73.42, 110.0, 146.83), (65.41, 98.00, 130.81)],
        "batman_noir": [(110.0, 130.81, 155.56), (103.83, 130.81, 155.56), (98.00, 123.47, 146.83), (110.0, 130.81, 164.81)],
        "starwars_space": [(130.81, 164.81, 196.0), (116.54, 146.83, 174.61), (146.83, 174.61, 220.0), (130.81, 164.81, 196.0)],
        "stranger_synth": [(130.81, 155.56, 196.0), (116.54, 146.83, 174.61), (103.83, 130.81, 155.56), (98.00, 123.47, 146.83)],
        "mystery_dark": [(146.83, 174.61, 220.0), (116.54, 174.61, 233.08), (98.00, 146.83, 196.0), (110.0, 164.81, 220.0)],
    }
    chords = progressions.get(theme, progressions["mystery_dark"])
    vals, lp = [0.0] * n, 0.0
    for i in range(n):
        t = i / sr
        c_idx = min(3, int(t // 4.0))
        ct = t - c_idx * 4.0
        f1, f2, f3 = chords[c_idx]
        env = 0.35 + 0.65 * (math.sin(math.pi * (ct / 4.0)) ** 0.7)
        raw = (math.sin(two_pi * f1 * t) * 0.42 + math.sin(two_pi * (f1 * 0.5) * t) * 0.30 + math.sin(two_pi * f2 * t) * 0.18 + math.sin(two_pi * f3 * t) * 0.10) * env
        lp += 0.08 * (raw - lp)
        vals[i] = lp
    _write_wav(out_wav, vals, sr, peak=0.55)


def _synth_soft_sub_hit(out_wav, sr=44100):
    n = int(sr * 0.45)
    two_pi = 2.0 * math.pi
    vals = [
        math.sin(two_pi * (88.0 * math.exp(-(i / sr) * 7.5) + 34.0) * (i / sr))
        * math.exp(-(i / sr) * 6.5) * min(1.0, (i / sr) / 0.015)
        for i in range(n)
    ]
    _write_wav(out_wav, vals, sr, peak=0.65)


def auto_resolve_movie_music(music_query, theme, music_mode, work_dir):
    bgm_wav = os.path.join(work_dir, "auto_bgm.wav")
    if _fetch_movie_bgm_itunes(music_query, music_mode, bgm_wav, work_dir):
        bgm_source = "itunes_official_ost"
    elif _fetch_bgm_internet_archive(theme, bgm_wav, work_dir):
        bgm_source = "internet_archive_orchestral"
    else:
        _synth_smooth_cinematic_pad(bgm_wav, theme=theme)
        bgm_source = "smooth_pad_fallback"

    sub_hit = os.path.join(work_dir, "soft_sub_hit.wav")
    _synth_soft_sub_hit(sub_hit)
    return bgm_wav, sub_hit, bgm_source


def get_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ]).decode().strip()
    return max(0.35, float(out))


def _synth_line(text, voice_name, pause_ms, raw_mp3, trimmed_wav):
    client = texttospeech.TextToSpeechClient()
    voice = texttospeech.VoiceSelectionParams(language_code="en-US", name=voice_name)
    cfg = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3, speaking_rate=1.0)
    resp = client.synthesize_speech(input=texttospeech.SynthesisInput(text=_clean_for_tts(text)), voice=voice, audio_config=cfg)
    with open(raw_mp3, "wb") as f:
        f.write(resp.audio_content)
    pad_sec = max(0.04, min(0.16, (pause_ms or 55) / 1000.0))
    subprocess.run([
        "ffmpeg", "-y", "-i", raw_mp3,
        "-af", f"silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,"
               f"areverse,silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,areverse,"
               f"apad=pad_dur={pad_sec:.3f}",
        "-ar", "44100", "-ac", "2", trimmed_wav
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return get_duration(trimmed_wav)


def build_audio_track(beats, cfg, music_theme, music_query, work_dir):
    v_main = cfg.get("VOICE_NARRATOR", "en-US-Chirp3-HD-Charon")
    v_alt = cfg.get("VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Puck")
    music_mode = cfg.get("MUSIC_MODE", "ROYALTY_FREE").strip().upper()
    bgm_path, sub_hit, bgm_source = auto_resolve_movie_music(music_query, music_theme, music_mode, work_dir)

    beat_wavs, beat_durs = [None] * len(beats), [0.0] * len(beats)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for idx, b in enumerate(beats):
            voice = v_alt if (b.get("speaker", "NARRATOR").upper() == "ALT") else v_main
            raw_p = os.path.join(work_dir, f"tts_{idx}.mp3")
            trim_p = os.path.join(work_dir, f"trim_{idx}.wav")
            beat_wavs[idx] = trim_p
            futs[ex.submit(_synth_line, b["narration"], voice, int(b.get("pause_after_ms") or 55), raw_p, trim_p)] = idx
        for f in as_completed(futs):
            beat_durs[futs[f]] = f.result()

    concat_txt = os.path.join(work_dir, "aud_concat.txt")
    with open(concat_txt, "w", encoding="utf-8") as cf:
        for wp in beat_wavs:
            cf.write(f"file '{wp}'\n")
    dialogue_wav = os.path.join(work_dir, "dialogue.wav")
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-ar", "44100", "-ac", "2", dialogue_wav],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    total_dur = get_duration(dialogue_wav)
    twist_idx = max(1, len(beats) - 2)
    twist_ms = int(sum(beat_durs[:twist_idx]) * 1000)
    sfx_events = [(sub_hit, 0, 0.36), (sub_hit, twist_ms, 0.40)]

    out_m4a = os.path.join(work_dir, "final_mix.m4a")
    inputs = ["-i", dialogue_wav, "-stream_loop", "-1", "-i", bgm_path]
    for sp, _, _ in sfx_events:
        inputs.extend(["-i", sp])

    fade_st = max(0.5, total_dur - 1.3)
    fc = [
        "[0:a]aresample=44100,aformat=channel_layouts=stereo,asplit=2[voice][sc]",
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total_dur:.2f},volume=0.22,"
        f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_st:.2f}:d=1.3[bgm_raw]",
        "[bgm_raw][sc]sidechaincompress=threshold=0.025:ratio=6:attack=20:release=320:makeup=1[bgm_ducked]",
    ]
    labels = ["[voice]", "[bgm_ducked]"]
    for idx, (_, dms, vol) in enumerate(sfx_events):
        fc.append(f"[{idx + 2}:a]aresample=44100,aformat=channel_layouts=stereo,adelay={dms}|{dms},volume={vol:.2f}[s{idx}]")
        labels.append(f"[s{idx}]")
    fc.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]")

    subprocess.run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[aout]",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", out_m4a],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return beat_durs, total_dur, out_m4a, bgm_source
