import os
import re
import math
import wave
import struct
import random
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from google.cloud import texttospeech

ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
MUSIC_DIR = os.path.join(ASSETS_DIR, "music")
SFX_DIR = os.path.join(ASSETS_DIR, "sfx")


def _clean_for_tts(text):
    s = re.sub(r"\bMCU\b", "M.C.U.", text)
    s = re.sub(r"\bDCU\b", "D.C.U.", s)
    s = re.sub(r"\bHBO\b", "H.B.O.", s)
    s = re.sub(r"\bRDJ\b", "Robert Downey Junior", s)
    return s.strip()


def _write_wav(path, samples, sr=44100, peak=0.88):
    mx = max((abs(v) for v in samples), default=1.0)
    scale = (peak / mx) if mx > 1e-6 else 1.0
    buf = bytearray(len(samples) * 2)
    for i, v in enumerate(samples):
        clamped = max(-0.96, min(0.96, v * scale))
        struct.pack_into("<h", buf, i * 2, int(clamped * 32767))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(buf)


def _synth_suspense_bgm(out_wav, sr=44100):
    dur = 16.0
    n = int(sr * dur)
    two_pi = 2.0 * math.pi
    chords = [(146.83, 174.61, 220.00), (116.54, 174.61, 233.08), (98.00, 146.83, 196.00), (110.00, 164.81, 220.00)]
    piano = [587.33, 659.25, 698.46, 587.33, 587.33, 698.46, 659.25, 523.25, 587.33, 659.25, 783.99, 698.46, 659.25, 587.33, 554.37, 440.00]
    vals = [0.0] * n
    for i in range(n):
        t = i / sr
        c_idx = min(3, int(t // 4.0))
        ct = t - c_idx * 4.0
        f1, f2, f3 = chords[c_idx]
        swell = 0.55 + 0.45 * math.sin(math.pi * (ct / 4.0))
        strings = (math.sin(two_pi * f1 * t) * 0.36 + math.sin(two_pi * (f1 * 0.5) * t) * 0.28 + math.sin(two_pi * f2 * t) * 0.20 + math.sin(two_pi * f3 * t) * 0.16) * swell * 0.46
        p_idx = min(15, int(t))
        pt = t - p_idx
        pf = piano[p_idx]
        p_env = math.exp(-pt * 3.4) * min(1.0, pt / 0.012)
        pn = (math.sin(two_pi * pf * pt) * 0.65 + math.sin(two_pi * pf * 2.0 * pt) * 0.22) * p_env * 0.32
        hb_t = t % 2.0
        hb = math.sin(two_pi * 52.0 * hb_t) * math.exp(-hb_t * 9.0) * 0.20 if hb_t < 0.35 else 0.0
        vals[i] = strings + pn + hb
    _write_wav(out_wav, vals, sr, peak=0.70)


def ensure_sfx_and_music(work_dir):
    sfx_map = {}
    sr, two_pi, rng = 44100, 2.0 * math.pi, random.Random(42)
    for name in ("whoosh", "pop", "suspense_riser", "bass_hit"):
        ap = os.path.join(SFX_DIR, f"{name}.wav")
        if os.path.exists(ap):
            sfx_map[name] = ap
            continue
        op = os.path.join(work_dir, f"fb_{name}.wav")
        if name == "whoosh":
            n, lp, vals = int(sr * 0.20), 0.0, []
            for i in range(n):
                env = math.sin(math.pi * (i / n)) ** 1.7
                lp += (0.07 + 0.28 * env) * ((rng.random() * 2 - 1) - lp)
                vals.append(lp * env)
            _write_wav(op, vals, sr, 0.70)
        elif name == "pop":
            n = int(sr * 0.10)
            vals = [math.sin(two_pi * (560 + 480 * (i / n)) * (i / sr)) * math.sin(math.pi * (i / n)) for i in range(n)]
            _write_wav(op, vals, sr, 0.78)
        elif name == "suspense_riser":
            n, ph, vals = int(sr * 1.15), 0.0, []
            for i in range(n):
                u = i / float(n)
                ph += two_pi * (85.0 + 460.0 * (u ** 2.2)) / sr
                vals.append(math.tanh(math.sin(ph) * 1.9) * (u ** 1.5))
            _write_wav(op, vals, sr, 0.80)
        else:
            n = int(sr * 0.45)
            vals = [math.sin(two_pi * (110.0 * math.exp(-(i / sr) * 8.0) + 36.0) * (i / sr)) * math.exp(-(i / sr) * 5.8) for i in range(n)]
            _write_wav(op, vals, sr, 0.90)
        sfx_map[name] = op

    bgm_path = None
    if os.path.isdir(MUSIC_DIR):
        files = [os.path.join(MUSIC_DIR, f) for f in os.listdir(MUSIC_DIR) if f.endswith((".mp3", ".wav"))]
        if files:
            bgm_path = random.choice(files)
    if not bgm_path:
        bgm_path = os.path.join(work_dir, "fb_suspense.wav")
        _synth_suspense_bgm(bgm_path, sr)
    return sfx_map, bgm_path


def get_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ]).decode().strip()
    return max(0.35, float(out))


def _synth_line(text, voice_name, pause_ms, raw_mp3, trimmed_wav):
    client = texttospeech.TextToSpeechClient()
    voice = texttospeech.VoiceSelectionParams(language_code="en-US", name=voice_name)
    cfg = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3, speaking_rate=1.03)
    resp = client.synthesize_speech(input=texttospeech.SynthesisInput(text=_clean_for_tts(text)), voice=voice, audio_config=cfg)
    with open(raw_mp3, "wb") as f:
        f.write(resp.audio_content)
    pad_sec = max(0.06, min(0.22, (pause_ms or 80) / 1000.0))
    subprocess.run([
        "ffmpeg", "-y", "-i", raw_mp3,
        "-af", f"silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,"
               f"areverse,silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,areverse,"
               f"apad=pad_dur={pad_sec:.3f}",
        "-ar", "44100", "-ac", "2", trimmed_wav
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return get_duration(trimmed_wav)


def build_audio_track(beats, cfg, work_dir):
    v_main = cfg.get("VOICE_NARRATOR", "en-US-Chirp3-HD-Charon")
    v_alt = cfg.get("VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Puck")
    sfx_map, bgm_path = ensure_sfx_and_music(work_dir)

    beat_wavs, beat_durs = [None] * len(beats), [0.0] * len(beats)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for idx, b in enumerate(beats):
            voice = v_alt if (b.get("speaker", "NARRATOR").upper() == "ALT") else v_main
            raw_p = os.path.join(work_dir, f"tts_{idx}.mp3")
            trim_p = os.path.join(work_dir, f"trim_{idx}.wav")
            beat_wavs[idx] = trim_p
            futs[ex.submit(_synth_line, b["narration"], voice, int(b.get("pause_after_ms") or 80), raw_p, trim_p)] = idx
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
    sfx_events, cursor = [], 0.0
    for idx, b in enumerate(beats):
        cue = (b.get("sfx") or "none").strip().lower()
        if idx == 0 and cue == "none":
            cue = "bass_hit"
        elif (b.get("callout_type") or "none") in ("red_arrow", "red_circle") and cue == "none":
            cue = "pop"
        elif idx > 0 and cue == "none" and idx % 2 == 1:
            cue = "whoosh"
        if cue in sfx_map:
            sfx_events.append((sfx_map[cue], max(0, int(cursor * 1000)), 0.55 if cue in ("bass_hit", "suspense_riser") else 0.34))
        cursor += beat_durs[idx]

    out_m4a = os.path.join(work_dir, "final_mix.m4a")
    inputs = ["-i", dialogue_wav, "-stream_loop", "-1", "-i", bgm_path]
    for sp, _, _ in sfx_events:
        inputs.extend(["-i", sp])

    fade_st = max(0.5, total_dur - 1.2)
    fc = [
        "[0:a]aresample=44100,aformat=channel_layouts=stereo,asplit=2[voice][sc]",
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total_dur:.2f},volume=0.22,afade=t=in:st=0:d=0.4,afade=t=out:st={fade_st:.2f}:d=1.2[bgm_raw]",
        "[bgm_raw][sc]sidechaincompress=threshold=0.025:ratio=7:attack=15:release=280:makeup=1[bgm_ducked]",
    ]
    labels = ["[voice]", "[bgm_ducked]"]
    for idx, (_, dms, vol) in enumerate(sfx_events):
        fc.append(f"[{idx + 2}:a]aresample=44100,aformat=channel_layouts=stereo,adelay={dms}|{dms},volume={vol:.2f}[s{idx}]")
        labels.append(f"[s{idx}]")
    fc.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]")

    subprocess.run(["ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[aout]",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2", out_m4a],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return beat_durs, total_dur, out_m4a
