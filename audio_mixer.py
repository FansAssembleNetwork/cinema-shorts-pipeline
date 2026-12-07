import os
import re
import math
import wave
import struct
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


def _synth_smooth_cinematic_pad(out_wav, theme="mystery_dark", sr=44100):
    """Smooth, warm, non-disturbing orchestral string pad tailored to franchise key (zero harsh beeps)."""
    dur = 16.0
    n = int(sr * dur)
    two_pi = 2.0 * math.pi

    progressions = {
        "marvel_epic": [(110.0, 130.81, 164.81), (87.31, 130.81, 174.61), (98.00, 146.83, 196.00), (110.0, 164.81, 220.0)],
        "dragon_fantasy": [(146.83, 174.61, 220.0), (130.81, 174.61, 220.0), (116.54, 146.83, 174.61), (110.0, 138.59, 164.81)],
        "wizarding_magic": [(164.81, 196.0, 246.94), (146.83, 196.0, 246.94), (130.81, 164.81, 196.0), (123.47, 155.56, 185.0)],
        "dune_scifi": [(73.42, 110.0, 146.83), (65.41, 98.00, 130.81), (82.41, 110.0, 164.81), (73.42, 110.0, 146.83)],
        "mystery_dark": [(146.83, 174.61, 220.0), (116.54, 174.61, 233.08), (98.00, 146.83, 196.0), (110.0, 164.81, 220.0)],
    }
    chords = progressions.get(theme, progressions["mystery_dark"])

    vals = [0.0] * n
    lp = 0.0
    for i in range(n):
        t = i / sr
        c_idx = min(3, int(t // 4.0))
        ct = t - c_idx * 4.0
        f1, f2, f3 = chords[c_idx]
        # Smooth cosine crossfade envelope per chord (zero clicks)
        env = 0.35 + 0.65 * (math.sin(math.pi * (ct / 4.0)) ** 0.7)
        raw = (
            math.sin(two_pi * f1 * t) * 0.42
            + math.sin(two_pi * (f1 * 0.5) * t) * 0.30
            + math.sin(two_pi * f2 * t) * 0.18
            + math.sin(two_pi * f3 * t) * 0.10
        ) * env
        # Warm low-pass filter so pad sits smoothly underneath voice
        lp += 0.08 * (raw - lp)
        vals[i] = lp

    _write_wav(out_wav, vals, sr, peak=0.58)


def _synth_soft_sub_hit(out_wav, sr=44100):
    """Deep, subtle cinema bass thud ONLY for hook/twist (no harsh high-pitched pops or noise)."""
    n = int(sr * 0.45)
    two_pi = 2.0 * math.pi
    vals = [
        math.sin(two_pi * (88.0 * math.exp(-(i / sr) * 7.5) + 34.0) * (i / sr))
        * math.exp(-(i / sr) * 6.5) * min(1.0, (i / sr) / 0.015)
        for i in range(n)
    ]
    _write_wav(out_wav, vals, sr, peak=0.68)


def resolve_music_and_sfx(theme, work_dir):
    # 1. Franchise-specific royalty-free track in assets/music/<theme>.mp3 or .wav
    bgm_path = None
    for cand in (theme, "mystery_dark"):
        for ext in (".mp3", ".wav"):
            p = os.path.join(MUSIC_DIR, cand + ext)
            if os.path.exists(p):
                bgm_path = p
                break
        if bgm_path:
            break
    if not bgm_path:
        bgm_path = os.path.join(work_dir, f"pad_{theme}.wav")
        _synth_smooth_cinematic_pad(bgm_path, theme=theme)

    # 2. Only subtle cinema bass hit (or user's real .wav SFX if uploaded to assets/sfx/)
    sub_hit = os.path.join(SFX_DIR, "bass_hit.wav")
    if not os.path.exists(sub_hit):
        sub_hit = os.path.join(work_dir, "soft_sub_hit.wav")
        _synth_soft_sub_hit(sub_hit)

    return bgm_path, sub_hit


def get_duration(path):
    out = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", path
    ]).decode().strip()
    return max(0.35, float(out))


def _synth_line(text, voice_name, pause_ms, raw_mp3, trimmed_wav):
    client = texttospeech.TextToSpeechClient()
    voice = texttospeech.VoiceSelectionParams(language_code="en-US", name=voice_name)
    cfg = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3, speaking_rate=1.02)
    resp = client.synthesize_speech(input=texttospeech.SynthesisInput(text=_clean_for_tts(text)), voice=voice, audio_config=cfg)
    with open(raw_mp3, "wb") as f:
        f.write(resp.audio_content)
    pad_sec = max(0.08, min(0.24, (pause_ms or 90) / 1000.0))
    subprocess.run([
        "ffmpeg", "-y", "-i", raw_mp3,
        "-af", f"silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,"
               f"areverse,silenceremove=start_periods=1:start_duration=0:start_threshold=-48dB:detection=peak,areverse,"
               f"apad=pad_dur={pad_sec:.3f}",
        "-ar", "44100", "-ac", "2", trimmed_wav
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return get_duration(trimmed_wav)


def build_audio_track(beats, cfg, music_theme, work_dir):
    v_main = cfg.get("VOICE_NARRATOR", "en-US-Chirp3-HD-Charon")
    v_alt = cfg.get("VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Puck")
    bgm_path, sub_hit = resolve_music_and_sfx(music_theme, work_dir)

    beat_wavs, beat_durs = [None] * len(beats), [0.0] * len(beats)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for idx, b in enumerate(beats):
            voice = v_alt if (b.get("speaker", "NARRATOR").upper() == "ALT") else v_main
            raw_p = os.path.join(work_dir, f"tts_{idx}.mp3")
            trim_p = os.path.join(work_dir, f"trim_{idx}.wav")
            beat_wavs[idx] = trim_p
            futs[ex.submit(_synth_line, b["narration"], voice, int(b.get("pause_after_ms") or 90), raw_p, trim_p)] = idx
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

    # Subtle sub-hit ONLY on Beat 0 (hook) and Beat N-2 (twist/cliffhanger) — ZERO annoying chirps!
    twist_idx = max(1, len(beats) - 2)
    twist_ms = int(sum(beat_durs[:twist_idx]) * 1000)
    sfx_events = [(sub_hit, 0, 0.38), (sub_hit, twist_ms, 0.42)]

    out_m4a = os.path.join(work_dir, "final_mix.m4a")
    inputs = ["-i", dialogue_wav, "-stream_loop", "-1", "-i", bgm_path]
    for sp, _, _ in sfx_events:
        inputs.extend(["-i", sp])

    fade_st = max(0.5, total_dur - 1.3)
    fc = [
        "[0:a]aresample=44100,aformat=channel_layouts=stereo,asplit=2[voice][sc]",
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{total_dur:.2f},volume=0.20,"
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
    return beat_durs, total_dur, out_m4a
