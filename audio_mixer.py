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

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FansAssembleAudioBot/19.0)"}
GCS_BGM_BUCKET = os.environ.get("GCS_CLIP_BUCKET", "versewatch-clips-yt-shorts-auto-hub").strip()

# 22-Universe priority matcher (specific universes checked before broad ones)
UNIVERSE_BGM_REGISTRY = [
    ("spiderverse", [r"spider[-\s]?verse", r"miles\s+morales", r"gwen\s+stacy", r"miguel\s+o'?hara", r"prowler"], "Across the Spider-Verse Daniel Pemberton"),
    ("atla", [r"last\s+airbender", r"\baang\b", r"\bzuko\b", r"\bkatara\b", r"\btoph\b", r"fire\s+nation", r"airbender", r"\bkorra\b"], "Avatar The Last Airbender Jeremy Zuckerman"),
    ("avatar_pandora", [r"\bpandora\b", r"na'?vi", r"jake\s+sully", r"\bneytiri\b", r"\beywa\b", r"fire\s+and\s+ash", r"way\s+of\s+water", r"james\s+cameron", r"\bavatar\b"], "Avatar James Horner"),
    ("got_westeros", [r"game\s+of\s+thrones", r"house\s+of\s+the\s+dragon", r"seven\s+kingdoms", r"\bwesteros\b", r"targaryen", r"\bdunk\b", r"iron\s+throne", r"valyria", r"rhaenyra", r"daemon", r"aemond", r"jon\s+snow", r"daenerys", r"winterfell", r"night\s+king", r"lannister"], "Main Title Game of Thrones Ramin Djawadi"),
    ("mcu", [r"\bmarvel\b", r"\bmcu\b", r"avengers", r"endgame", r"doomsday", r"secret\s+wars", r"doctor\s+doom", r"spider[-\s]?man", r"brand\s+new\s+day", r"doctor\s+strange", r"multiverse\s+of\s+madness", r"\bloki\b", r"deadpool", r"wolverine", r"x[-\s]?men", r"fantastic\s+four", r"galactus", r"steve\s+rogers", r"captain\s+america", r"iron\s+man", r"tony\s+stark", r"\bthor\b", r"\bhulk\b", r"scarlet\s+witch", r"\bwanda\b", r"daredevil", r"punisher", r"thunderbolts", r"\bsentry\b", r"black\s+panther", r"wakanda", r"\bvenom\b", r"\bkang\b", r"\bthanos\b", r"earth[-\s]?616", r"\btva\b", r"shang[-\s]?chi", r"moon\s+knight"], "Portals Avengers Endgame Alan Silvestri"),
    ("harry_potter", [r"harry\s+potter", r"hogwarts", r"wizarding", r"dumbledore", r"voldemort", r"hermione", r"\bsnape\b", r"horcrux", r"slytherin", r"gryffindor", r"hagrid", r"deathly\s+hallows", r"fantastic\s+beasts", r"azkaban"], "Hedwig Theme Harry Potter John Williams"),
    ("star_wars", [r"star\s+wars", r"\bjedi\b", r"\bsith\b", r"\bvader\b", r"skywalker", r"mandalorian", r"\bgrogu\b", r"\bahsoka\b", r"lightsaber", r"starfighter", r"palpatine", r"kenobi", r"\bandor\b", r"death\s+star", r"clone\s+wars"], "Star Wars Main Title John Williams"),
    ("dcu", [r"dc\s+universe", r"\bdcu\b", r"batman", r"\bgotham\b", r"superman", r"krypton", r"lanterns", r"green\s+lantern", r"\bjoker\b", r"supergirl", r"wonder\s+woman", r"darkseid", r"lex\s+luthor", r"clayface", r"justice\s+league", r"arkham", r"bruce\s+wayne", r"clark\s+kent", r"man\s+of\s+tomorrow"], "The Batman Michael Giacchino"),
    ("monsterverse", [r"monsterverse", r"godzilla", r"\bkong\b", r"supernova", r"spacegodzilla", r"\bmonarch\b", r"hollow\s+earth", r"ghidorah", r"mothra", r"\brodan\b", r"destoroyah", r"mechagodzilla", r"skull\s+island", r"\bshimo\b", r"skar\s+king"], "Godzilla Bear McCreary"),
    ("dune", [r"\bdune\b", r"arrakis", r"atreides", r"sandworm", r"shai[-\s]?hulud", r"fremen", r"bene\s+gesserit", r"harkonnen", r"\bchani\b", r"kwisatz", r"stilgar"], "Dune Hans Zimmer"),
    ("lotr", [r"lord\s+of\s+the\s+rings", r"middle[-\s]?earth", r"\bgollum\b", r"\bsauron\b", r"rings\s+of\s+power", r"gandalf", r"\bfrodo\b", r"aragorn", r"\bmordor\b", r"\bhobbit\b", r"one\s+ring", r"galadriel"], "Lord of the Rings Howard Shore"),
    ("stranger_things", [r"stranger\s+things", r"hawkins", r"upside\s+down", r"\bvecna\b", r"mind\s+flayer", r"demogorgon", r"\beleven\b", r"henry\s+creel"], "Stranger Things Kyle Dixon"),
    ("wednesday", [r"wednesday", r"addams\s+family", r"nevermore", r"morticia"], "Wednesday Danny Elfman"),
    ("one_piece", [r"one\s+piece", r"\bluffy\b", r"straw\s+hat", r"grand\s+line", r"\bzoro\b", r"devil\s+fruit", r"\bshanks\b", r"joy\s+boy", r"marineford"], "One Piece Sonya Belousova"),
    ("demon_slayer", [r"demon\s+slayer", r"kimetsu", r"tanjiro", r"nezuko", r"hashira", r"\bmuzan\b", r"infinity\s+castle", r"akaza", r"nichirin", r"rengoku"], "Demon Slayer Yuki Kajiura"),
    ("sonic", [r"\bsonic\b", r"shadow\s+the\s+hedgehog", r"knuckles", r"eggman", r"robotnik", r"chaos\s+emerald"], "Sonic the Hedgehog Tom Holkenborg"),
    ("minecraft", [r"minecraft", r"creeper", r"\bnether\b", r"ender\s+dragon", r"enderman", r"overworld"], "Minecraft C418"),
    ("nintendo", [r"nintendo", r"\bzelda\b", r"hyrule", r"ganondorf", r"triforce", r"\bmario\b", r"\bluigi\b", r"\bbowser\b", r"donkey\s+kong"], "Super Mario Bros Movie Brian Tyler"),
    ("pixar", [r"\bpixar\b", r"toy\s+story", r"buzz\s+lightyear", r"incredibles", r"\bcoco\b", r"inside\s+out", r"monsters\s+inc", r"finding\s+nemo", r"wall[-\s]?e", r"ratatouille", r"hoppers"], "The Incredibles Michael Giacchino"),
    ("dreamworks", [r"dreamworks", r"\bshrek\b", r"puss\s+in\s+boots", r"how\s+to\s+train\s+your\s+dragon", r"\bhttyd\b", r"toothless", r"hiccup", r"kung\s+fu\s+panda", r"wild\s+robot"], "Test Drive How to Train Your Dragon John Powell"),
    ("disney", [r"\bdisney\b", r"\bfrozen\b", r"\belsa\b", r"lion\s+king", r"\bmufasa\b", r"\bmoana\b", r"zootopia", r"pirates\s+of\s+the\s+caribbean", r"jack\s+sparrow", r"encanto", r"\btron\b"], "Pirates of the Caribbean Hans Zimmer"),
    ("nostalgia_reboots", [r"jumanji", r"ice\s+age", r"simpsons", r"\bbluey\b", r"nostalgia"], "Jumanji Henry Jackman"),
]

_UNIVERSE_OST_MAP = {slug: ost for slug, _, ost in UNIVERSE_BGM_REGISTRY}


def detect_universe_slug(*texts):
    blob = " ".join(str(t or "") for t in texts).lower()
    for slug, patterns, _ in UNIVERSE_BGM_REGISTRY:
        for pat in patterns:
            if re.search(pat, blob, flags=re.IGNORECASE):
                return slug
    return "default"


def is_marvel_universe(universe_slug, *texts):
    if universe_slug in ("mcu", "spiderverse"):
        return True
    blob = " ".join(str(t or "") for t in texts).lower()
    return bool(re.search(r"\b(marvel|mcu|avengers|spider[-\s]?man|spider[-\s]?verse|x[-\s]?men|deadpool|wolverine|fantastic\s+four|loki|doctor\s+strange|captain\s+america|steve\s+rogers|iron\s+man|thor|doom)\b", blob))


def _clean_for_tts(text):
    text = text or ""
    for _pat, _rep in (
        (r"\bLatveria\b", "Lat-veer-ee-ah"),
        (r"\bSokovia\b", "So-ko-vee-ah"),
        (r"\bKamar-Taj\b", "Kah-mar Tahj"),
        (r"\bArrakis\b", "Ah-rack-iss"),
        (r"\bScytale\b", "Sky-tale"),
        (r"\bTleilaxu\b", "Tlay-lack-soo"),
        (r"\bChani\b", "Chah-nee"),
        (r"\bGhanima\b", "Gah-nee-mah"),
        (r"\bAhsoka\b", "Ah-so-kah"),
        (r"\bCoruscant\b", "Kor-uh-sahnt"),
        (r"\bTargaryen\b", "Tar-gair-ee-en"),
    ):
        text = re.sub(_pat, _rep, text, flags=re.IGNORECASE)
    s = re.sub(r"\bMCU\b", "M.C.U.", text)
    s = re.sub(r"\bDCU\b", "D.C.U.", s)
    s = re.sub(r"\bHBO\b", "H.B.O.", s)
    s = re.sub(r"\bTVA\b", "T.V.A.", s)
    s = re.sub(r"\bF\.A\.N\.?\b", "Fans Assemble Network", s)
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


def _prepare_bgm_wav(src_audio, out_wav):
    """Loop/trim any BGM track smoothly to 64s stereo 44.1kHz WAV with clean EQ."""
    cdur = get_duration(src_audio)
    if cdur >= 58.0:
        subprocess.run([
            "ffmpeg", "-y", "-i", src_audio, "-t", "64",
            "-vn", "-ar", "44100", "-ac", "2",
            "-af", "highpass=f=55,lowpass=f=6800,afade=t=in:st=0:d=0.6",
            out_wav,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16)
    elif cdur >= 16.0:
        seg = max(14.0, min(28.0, cdur - 0.5))
        fc = (
            f"[0:a]atrim=0:{seg:.2f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.6[a1];"
            f"[0:a]atrim=0:{seg:.2f},asetpts=PTS-STARTPTS[a2];"
            f"[0:a]atrim=0:{seg:.2f},asetpts=PTS-STARTPTS[a3];"
            f"[a1][a2]acrossfade=d=1.8:c1=tri:c2=tri[a12];"
            f"[a12][a3]acrossfade=d=1.8:c1=tri:c2=tri,"
            f"highpass=f=55,lowpass=f=6800,atrim=0:64,asetpts=PTS-STARTPTS[out]"
        )
        subprocess.run([
            "ffmpeg", "-y", "-i", src_audio,
            "-filter_complex", fc, "-map", "[out]",
            "-vn", "-ar", "44100", "-ac", "2", out_wav,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16)
    else:
        subprocess.run([
            "ffmpeg", "-y", "-stream_loop", "6", "-i", src_audio, "-t", "64",
            "-vn", "-ar", "44100", "-ac", "2",
            "-af", "highpass=f=55,lowpass=f=6800,afade=t=in:st=0:d=0.6",
            out_wav,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16)
    return os.path.exists(out_wav) and os.path.getsize(out_wav) > 200000


def _fetch_bgm_from_gcs_vault(universe_slug, out_wav, work_dir):
    """Tier 1: Load user-uploaded universe BGM from gs://<bucket>/bgm/<slug>.(mp3|m4a|wav)."""
    if not GCS_BGM_BUCKET or not universe_slug or universe_slug == "default":
        return False
    try:
        from google.cloud import storage
        client = storage.Client()
        bucket = client.bucket(GCS_BGM_BUCKET)
        candidates = [
            f"bgm/{universe_slug}.mp3",
            f"bgm/{universe_slug}.m4a",
            f"bgm/{universe_slug}.wav",
        ]
        # Also allow prefix match if user uploads multiple variants like bgm/mcu_endgame.mp3
        found_blob = None
        for path in candidates:
            b = bucket.blob(path)
            if b.exists():
                found_blob = b
                break
        if found_blob is None:
            pref_blobs = [
                b for b in bucket.list_blobs(prefix=f"bgm/{universe_slug}")
                if b.name.lower().endswith((".mp3", ".m4a", ".wav"))
            ]
            if pref_blobs:
                found_blob = random.choice(pref_blobs)
        if found_blob is None:
            return False
        ext = os.path.splitext(found_blob.name)[1] or ".mp3"
        local_raw = os.path.join(work_dir, f"gcs_bgm_{universe_slug}{ext}")
        found_blob.download_to_filename(local_raw)
        if _prepare_bgm_wav(local_raw, out_wav):
            print(f"[BGM GCS-VAULT] Loaded gs://{GCS_BGM_BUCKET}/{found_blob.name} (universe={universe_slug})", flush=True)
            return True
    except Exception as e:
        print(f"[BGM GCS-VAULT SKIP] universe={universe_slug}: {e}", flush=True)
    return False


_BGM_REJECT_RE = re.compile(
    r"\b(feat\.|ft\.|metallica|rock|metal|guitar|remix|karaoke|ringtone|podcast|dialogue|interview|8-bit|lullaby|vocal|singer|pop|rap|hip\s*hop|parody|tik\s*tok|pt\.\s*2)\b",
    flags=re.IGNORECASE,
)


def _fetch_movie_bgm_itunes(base_query, music_mode, out_wav, work_dir, universe_slug="default"):
    """Tier 2: Fetch universe-matched official soundtrack preview via Apple iTunes Search API."""
    print(f"[BGM MODE] universe={universe_slug!r} music_mode={music_mode!r} query={base_query!r}", flush=True)
    if (music_mode or "").upper() in ("CC_ONLY", "SYNTH_ONLY"):
        return False

    curated_q = _UNIVERSE_OST_MAP.get(universe_slug, "")
    q_base = re.sub(r"[^A-Za-z0-9\s:&'-]+", " ", (base_query or "").strip()).strip()
    queries = []
    if curated_q:
        # Enforce universe iconic themes first (e.g. Endgame for MCU, Main Title GoT for all Westeros shows)
        queries.append(curated_q)
        queries.append(f"{curated_q} soundtrack")
    if q_base and q_base.lower() not in (curated_q or "").lower():
        queries.extend([f"{q_base} original motion picture soundtrack", f"{q_base} soundtrack"])
    if not queries:
        return False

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
                if genre.lower() in ("soundtrack", "classical", "instrumental", "tv soundtrack", "anime"):
                    score += 35
                if any(k in blob.lower() for k in ("soundtrack", "score", "motion picture", "theme", "suite", "main title", "endgame", "portals")):
                    score += 25
                if any(k in tname.lower() for k in ("theme", "suite", "main title", "end credits", "overture", "portal", "avengers", "hedwig")):
                    score += 18
                q_toks = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", sq) if w.lower() not in ("the", "and", "part", "movie", "series", "soundtrack", "original", "motion", "picture")}
                b_toks = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", blob)}
                score += len(q_toks & b_toks) * 14

                if score > best_score:
                    best_score = score
                    best_url = purl
                    best_label = f"{aname} - {tname} ({cname})"
        except Exception:
            continue
        if best_score >= 65:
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
        if _prepare_bgm_wav(tmp_m4a, out_wav):
            print(f"[BGM AUTO-ITUNES] Loaded '{best_label}' (universe={universe_slug}, score={best_score})", flush=True)
            return True
    except Exception as e:
        print(f"[BGM ITUNES SKIP] {e}", flush=True)
    return False


_PROVEN_CINEMA_PIANO_STRINGS = [
    ("jamendo-606800", "01-2261117-Nargo-Fading Hope _ver 2_.mp3"),
]


def _fetch_bgm_internet_archive(theme, out_wav, work_dir):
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


def auto_resolve_movie_music(music_query, theme, music_mode, work_dir, universe_slug="default"):
    bgm_wav = os.path.join(work_dir, "auto_bgm.wav")
    if _fetch_bgm_from_gcs_vault(universe_slug, bgm_wav, work_dir):
        bgm_source = f"gcs_bgm:{universe_slug}"
    elif _fetch_movie_bgm_itunes(music_query, music_mode, bgm_wav, work_dir, universe_slug=universe_slug):
        bgm_source = f"itunes_ost:{universe_slug}"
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


def _build_marvel_stinger_audio(voice_name, work_dir):
    """Build the Steve Rogers 'Fans... Assemble...' ending stinger audio (GCS custom clip or Endgame-cadence TTS)."""
    stinger_wav = os.path.join(work_dir, "marvel_stinger.wav")

    # Tier 1: Custom GCS audio (fans_assemble.*) OR all-in-one MP4 with custom audio baked in
    if GCS_BGM_BUCKET:
        try:
            from google.cloud import storage
            bucket = storage.Client().bucket(GCS_BGM_BUCKET)
            for cand in (
                "stingers/fans_assemble.mp3",
                "stingers/fans_assemble.wav",
                "stingers/fans_assemble.m4a",
                "stingers/steve_rogers_outro_with_audio.mp4",
            ):
                blob = bucket.blob(cand)
                if blob.exists():
                    raw_c = os.path.join(work_dir, "custom_stinger" + os.path.splitext(cand)[1])
                    blob.download_to_filename(raw_c)
                    subprocess.run([
                        "ffmpeg", "-y", "-i", raw_c, "-t", "8.5",
                        "-vn", "-ar", "44100", "-ac", "2", stinger_wav
                    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    dur = get_duration(stinger_wav)
                    print(f"[MARVEL STINGER] Loaded custom GCS audio gs://{GCS_BGM_BUCKET}/{cand} ({dur:.2f}s)", flush=True)
                    split_pt = max(1.0, dur - 1.6) if "with_audio" in cand else max(0.55, dur * 0.44)
                    return stinger_wav, dur, split_pt, f"gcs:{os.path.basename(cand)}"
        except Exception as e:
            print(f"[MARVEL STINGER GCS SKIP] {e}", flush=True)

    # Tier 2: Dramatic Endgame-cadence TTS ("Fans..." -> tense 0.65s hold -> "Assemble.")
    try:
        p1_raw = os.path.join(work_dir, "stinger_fans_raw.mp3")
        p1_wav = os.path.join(work_dir, "stinger_fans.wav")
        p2_raw = os.path.join(work_dir, "stinger_asm_raw.mp3")
        p2_wav = os.path.join(work_dir, "stinger_asm.wav")

        _synth_line("Fans.", voice_name, 120, p1_raw, p1_wav)
        _synth_line("Assemble.", voice_name, 160, p2_raw, p2_wav)

        p1_fx = os.path.join(work_dir, "stinger_fans_fx.wav")
        p2_fx = os.path.join(work_dir, "stinger_asm_fx.wav")
        fx_base = "asetrate=44100*0.91,aresample=44100,atempo=0.93,equalizer=f=105:t=q:w=1.2:g=4.5,aecho=0.8:0.75:42:0.18"
        subprocess.run([
            "ffmpeg", "-y", "-i", p1_wav,
            "-af", fx_base + ",apad=pad_dur=0.65",
            "-ar", "44100", "-ac", "2", p1_fx
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([
            "ffmpeg", "-y", "-i", p2_wav,
            "-af", fx_base + ",volume=1.22,apad=pad_dur=0.45",
            "-ar", "44100", "-ac", "2", p2_fx
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        d1 = get_duration(p1_fx)
        sc = os.path.join(work_dir, "stinger_concat.txt")
        with open(sc, "w", encoding="utf-8") as f:
            f.write(f"file '{p1_fx}'\nfile '{p2_fx}'\n")
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", sc, "-ar", "44100", "-ac", "2", stinger_wav],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        dur = get_duration(stinger_wav)
        print(f"[MARVEL STINGER] Generated Endgame-cadence 'Fans... Assemble.' stinger ({dur:.2f}s, split={d1:.2f}s)", flush=True)
        return stinger_wav, dur, d1, "tts_endgame_cadence"
    except Exception as e:
        print(f"[MARVEL STINGER SKIP] {e}", flush=True)
        return None, 0.0, 0.0, "none"


def build_audio_track(beats, cfg, music_theme, music_query, work_dir, universe_slug="default", is_marvel=False, stinger_out=None):
    v_main = cfg.get("VOICE_NARRATOR", "en-US-Chirp3-HD-Charon")
    v_alt = cfg.get("VOICE_NARRATOR", "en-US-Chirp3-HD-Charon")
    music_mode = cfg.get("MUSIC_MODE", "UNIVERSE_OST").strip().upper()
    bgm_path, sub_hit, bgm_source = auto_resolve_movie_music(
        music_query, music_theme, music_mode, work_dir, universe_slug=universe_slug
    )

    def _synth_line_fast(text, voice_id, pause_ms, raw_p, trim_p):
        _synth_line(text, voice_id, pause_ms, raw_p, trim_p)
        fast_p = trim_p + ".fast.wav"
        try:
            subprocess.run([
                "ffmpeg", "-y", "-i", trim_p,
                "-af", "silenceremove=start_periods=1:start_duration=0.02:start_threshold=-45dB,atempo=1.12",
                "-ar", "44100", "-ac", "2", fast_p,
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.replace(fast_p, trim_p)
        except Exception:
            if os.path.exists(fast_p):
                os.remove(fast_p)
        return get_duration(trim_p)

    beat_wavs, beat_durs = [None] * len(beats), [0.0] * len(beats)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {}
        for idx, b in enumerate(beats):
            voice = v_alt if (b.get("speaker", "NARRATOR").upper() == "ALT") else v_main
            raw_p = os.path.join(work_dir, f"tts_{idx}.mp3")
            trim_p = os.path.join(work_dir, f"trim_{idx}.wav")
            beat_wavs[idx] = trim_p
            futs[ex.submit(_synth_line_fast, b["narration"], voice, (0 if idx == len(beats) - 1 else min(40, int(b.get("pause_after_ms") or 40))), raw_p, trim_p)] = idx
        for f in as_completed(futs):
            beat_durs[futs[f]] = f.result()

    base_dur = sum(beat_durs)
    stinger_wav, stinger_dur, stinger_split, stinger_src = None, 0.0, 0.0, "none"
    # Keep Shorts safely under 59.5s even with the Marvel stinger
    if os.getenv("ENABLE_MARVEL_STINGER", "OFF").strip().upper() == "ON" and is_marvel and base_dur < 72.0:
        stinger_wav, stinger_dur, stinger_split, stinger_src = _build_marvel_stinger_audio(v_main, work_dir)
        if stinger_wav and base_dur + stinger_dur > 82.0:
            stinger_wav, stinger_dur, stinger_split, stinger_src = None, 0.0, 0.0, "skipped_len"
    if isinstance(stinger_out, dict):
        stinger_out.update({"dur": stinger_dur, "split_s": stinger_split, "source": stinger_src})

    concat_txt = os.path.join(work_dir, "aud_concat.txt")
    with open(concat_txt, "w", encoding="utf-8") as cf:
        for wp in beat_wavs:
            cf.write(f"file '{wp}'\n")
        if stinger_wav:
            cf.write(f"file '{stinger_wav}'\n")
    dialogue_wav = os.path.join(work_dir, "dialogue.wav")
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-ar", "44100", "-ac", "2", dialogue_wav],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    total_dur = get_duration(dialogue_wav)
    twist_idx = max(1, len(beats) - 2)
    twist_ms = int(sum(beat_durs[:twist_idx]) * 1000)
    sfx_events = [(sub_hit, 0, 0.36), (sub_hit, twist_ms, 0.40)]
    is_custom_av_stinger = stinger_src.startswith("gcs:steve_rogers_outro_with_audio")
    if stinger_wav and stinger_dur > 0 and not is_custom_av_stinger:
        assemble_ms = int((base_dur + stinger_split) * 1000)
        sfx_events.append((sub_hit, assemble_ms, 0.55))

    out_m4a = os.path.join(work_dir, "final_mix.m4a")
    inputs = ["-i", dialogue_wav, "-stream_loop", "-1", "-i", bgm_path]
    for sp, _, _ in sfx_events:
        inputs.extend(["-i", sp])

    bgm_end = (base_dur + 0.35) if is_custom_av_stinger else total_dur
    fade_d = 0.7 if is_custom_av_stinger else 1.3
    fade_st = max(0.5, bgm_end - fade_d)
    fc = [
        "[0:a]aresample=44100,aformat=channel_layouts=stereo,asplit=2[voice][sc]",
        f"[1:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{bgm_end:.2f},volume=0.24,"
        f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_st:.2f}:d={fade_d:.2f}[bgm_raw]",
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
