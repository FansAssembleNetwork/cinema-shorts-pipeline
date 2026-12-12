import os
import io
import re
import json
import math
import time
import wave
import struct
import base64
import random
import threading
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed

import urllib.parse
import requests
import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance, ImageOps

VIDEO_W, VIDEO_H, FPS = 1080, 1920, 30
OVERSCAN_W, OVERSCAN_H = 810, 1440

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
GCS_CLIP_BUCKET = os.environ.get("GCS_CLIP_BUCKET", "").strip()
GIPHY_API_KEY = os.environ.get("GIPHY_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}

_YTDLP_LOCK = threading.Lock()
_FFMPEG_RENDER_SEM = threading.Semaphore(2)

_NSFW_SOFTEN_RE = re.compile(
    r"\b(blood|bloody|gore|flesh|corpse|dead|death|kill|killing|murder|skin|bare|naked|nude|body|bodies|wound|scar|scars|torn|rip|ripping|demon|hell|weapon|gun|knife|stab|torture|violence|violent|sexy|cleavage|tight|anatomical|anatomically)\b",
    flags=re.IGNORECASE,
)

# Replace text-prone props that trigger FLUX into drawing garbled labels
_TEXT_PROP_RE = re.compile(
    r"\b(vial|vials|bottle|bottles|jar|jars|flask|beaker|label|labels|labeled|screen|screens|monitor|monitors|sign|signs|billboard|book cover|newspaper|poster|posters|scroll|scrolls|rune|runes|glyph|glyphs)\b",
    flags=re.IGNORECASE,
)

# Strip artificial CGI/illustration buzzwords that make FLUX look plastic
_CGI_BUZZ_RE = re.compile(
    r"\b(3d render|cgi|digital art|concept art|illustration|illustrative|neon glow|cyberpunk|unreal engine|octane render|hyperrealistic art|cartoon|anime style)\b",
    flags=re.IGNORECASE,
)

# Pairs that must never be separated across the two caption cards
_STICKY_PAIRS = {
    ("part", "2"), ("part", "1"), ("part", "3"),
    ("earth", "616"), ("earth", "828"), ("earth", "10005"),
    ("at", "6:16"), ("at", "1:13"), ("for", "part"),
    ("doctor", "doom"), ("doctor", "strange"), ("tony", "stark"),
    ("peter", "parker"), ("eddie", "brock"), ("iron", "man"),
    ("paul", "atreides"), ("harry", "potter"), ("star", "wars"),
    ("no", "way"), ("way", "home"), ("brand", "new"), ("new", "day"),
    ("secret", "wars"), ("dark", "dimension"), ("hit", "like"),
    ("anchor", "being"), ("wanda", "maximoff"), ("scarlet", "witch"),
}

_SOFT_BREAK_WORDS = {"and", "but", "or", "for", "with", "into", "from", "when", "while", "before", "after", "that", "who"}

# High-impact words highlighted in cinematic gold on mobile captions
_HIGHLIGHT_WORDS = {
    "doom", "doomsday", "wanda", "maximoff", "scarlet", "witch", "loki", "tony", "stark",
    "strange", "spider-man", "peter", "parker", "venom", "symbiote", "eddie", "deadpool",
    "wolverine", "logan", "beast", "monica", "binary", "clea", "sentry", "void", "galactus",
    "thanos", "paradox", "anchor", "multiverse", "incursion", "battleworld", "yggdrasil",
    "earth-616", "616", "6:16", "1:13", "828", "10005", "paul", "atreides", "dune", "arrakis",
    "hogwarts", "dumbledore", "batman", "gotham", "grogu", "mandalore", "vecna", "hawkins",
    "secret", "hidden", "truth", "twist", "reveal", "proof", "real", "true", "never",
    "part", "2", "like", "subscribe", "comment",
}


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


def _frame_image_9x16(img_bytes, out_jpg, *args, **kwargs):
    """Full-bleed 9:16 theatrical center-crop (upper-center bias keeps faces framed, ZERO blur letterbox bars)."""
    from io import BytesIO
    from PIL import Image, ImageEnhance, ImageOps

    try:
        im = Image.open(BytesIO(img_bytes)).convert("RGB")
        if im.width < 640 or im.height < 360:
            return False
        framed = ImageOps.fit(im, (VIDEO_W, VIDEO_H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.36))
        framed = ImageEnhance.Sharpness(framed).enhance(1.12)
        framed = ImageEnhance.Contrast(framed).enhance(1.06)
        framed = ImageEnhance.Color(framed).enhance(1.05)
        framed.save(out_jpg, "JPEG", quality=94)
        return os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 18000
    except Exception as e:
        print(f"[FRAME 9x16 ERR] {e}", flush=True)
        return False

def _build_clean_ai_prompt(prompt_text, beat_idx=0):
    """Build a raw, live-action 35mm movie-frame prompt that avoids artificial CGI sheen."""
    lenses = (
        "medium close-up on 50mm anamorphic cinema lens",
        "candid dramatic medium shot on 35mm cinema lens",
        "low-angle wide theatrical frame on 40mm anamorphic lens",
        "over-the-shoulder live-action film frame on 85mm lens",
    )
    cleaned = _TEXT_PROP_RE.sub("luminous energy", prompt_text or "")
    cleaned = _CGI_BUZZ_RE.sub("live-action cinema", cleaned)
    cleaned = re.sub(r"\banchors?\b", "glowing multiverse nexus core", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bseeds?\b", "living cosmic energy spark", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    return (
        f"Authentic unedited live-action feature film screencap: {cleaned}. "
        f"{lenses[beat_idx % len(lenses)]}, shot on ARRI Alexa 65, authentic 35mm Kodak film grain, "
        f"natural realistic fabric weave and weathered costume materials, realistic practical on-set lighting, "
        f"natural depth of field, subtle theatrical color grading, genuine movie still frame, "
        f"strictly NO text, NO letters, NO runes, NO watermark, NO cartoon, NO plastic CGI sheen, NO movie poster."
    )[:1450]


def _generate_flux_cloudflare(prompt_text, out_jpg, beat_idx=0, state=None):
    """Cloudflare Workers AI FLUX.1 Schnell (6 steps ~= 249.6 Neurons/image -> crisp faces/costumes, <25% daily free cap)."""
    if (state and state.get("cf_blocked")) or not (CF_ACCOUNT_ID and CF_API_TOKEN):
        return False
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    sanitized = _NSFW_SOFTEN_RE.sub("weathered", prompt_text or "")
    prompts_to_try = [
        _build_clean_ai_prompt(sanitized, beat_idx),
        (
            "Authentic live-action sci-fi feature film screencap, silhouetted figure in dark heavy woven cloak "
            "facing a massive atmospheric golden-crimson sky rift with volumetric light rays through storm clouds, "
            "shot on ARRI Alexa 65 anamorphic lens, 35mm film grain, practical cinema lighting, strictly NO text, NO watermark."
        ),
    ]
    for attempt, p_txt in enumerate(prompts_to_try):
        try:
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
                json={"prompt": p_txt, "steps": 6},
                timeout=(5, 25),
            )
            if r.status_code == 429:
                if state is not None:
                    state["cf_blocked"] = True
                print("[CF FLUX QUOTA] HTTP 429; switching remaining AI beats to fallback.", flush=True)
                return False
            if r.status_code == 400 and ("8007" in r.text or "NSFW" in r.text) and attempt == 0:
                print(f"[CF FLUX NSFW RETRY] beat={beat_idx} triggered code 8007; retrying with safe film prompt.", flush=True)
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


_CHARACTER_VISUAL_BIBLE = [
    (
        ("clea",),
        "tight cinematic close-up of MCU Clea with flowing platinum-silver hair, dark violet smoky eye makeup, textured metallic deep-purple tactical collar, gripping a radiant violet crystal blade illuminating a jagged glowing amethyst dimensional tear in a rain-slicked New York night alley, NO crown, NO tiara, NO red cloak",
    ),
    (
        ("doctor doom", "victor von doom", "doom's", "dr doom", "dr. doom"),
        "dramatic tight close-up of Doctor Doom's brushed gunmetal-titanium Latverian steel mask with micro-scratches, riveted brow seams, and intense shadowed eye slits framed inside a heavy dark forest-green woven wool hood with silver clasps, glowing emerald arcane sparks reflecting off hammered steel gauntlets, NO red scarf, NO red fabric, NO crown",
    ),
    (
        ("scarlet witch", "wanda maximoff", "wanda"),
        "dramatic close-up of MCU Scarlet Witch with windswept auburn hair, dark crimson textured battle coat collar and sculpted burgundy tiara, glowing ruby-red chaos magic wisps swirling between her fingertips with intense red rim light",
    ),
    (
        ("doctor strange", "stephen strange", "strange"),
        "tight cinematic close-up of MCU Doctor Strange with silver-streaked temples, intricate embroidered crimson Cloak of Levitation high collar, weathered brass Eye of Agamotto glowing emerald, spinning golden-orange Eldritch mandala sparks illuminating his face",
    ),
    (
        ("spider-man", "spiderman", "peter parker"),
        "extreme macro close-up of textured red-and-navy woven Spider-Man suit fabric with raised black webbing and gleaming white mechanical eye lens catching wet neon city reflections, shallow f/1.4 bokeh",
    ),
    (
        ("venom", "symbiote", "eddie brock"),
        "extreme macro close-up of glossy pitch-black liquid alien symbiote tendrils with wet specular highlights creeping across textured fabric or pulsing inside a dark glowing laboratory glass containment vial, dramatic rim light, shallow f/1.4 bokeh",
    ),
    (
        ("deadpool", "wade wilson"),
        "tight close-up of scuffed matte crimson-and-black paneled Deadpool tactical mask and shoulder fabric with fine weave texture, dusty golden-hour desert backlight and shallow bokeh",
    ),
    (
        ("wolverine", "logan"),
        "dramatic tight close-up of Wolverine's rugged bearded jaw, weathered yellow-and-navy tactical shoulder armor, and three gleaming silver adamantium claws reflecting cold metallic rim light",
    ),
    (
        ("loki", "god of stories"),
        "dramatic close-up of MCU Loki with dark swept hair, textured emerald woven wool coat collar, glowing golden-green multiverse timeline threads weaving across his palms against deep cosmic darkness",
    ),
    (
        ("godzilla",),
        "monumental low-angle close-up of colossal MonsterVerse Godzilla's craggy charcoal armored scales and jagged dorsal plates pulsing with radiant electric-blue bioluminescence through storm rain and misty clouds",
    ),
    (
        ("spacegodzilla", "crystalline titan", "cosmic titan"),
        "monumental low-angle close-up of a colossal cosmic kaiju silhouette with massive jagged glowing amethyst-and-cyan crystal spires jutting from its shoulders against a meteor-lit storm sky",
    ),
    (
        ("kong",),
        "dramatic tight close-up of colossal MonsterVerse Kong's scarred silver-streaked dark fur, intense amber eyes, and glowing dark crystalline energy veins spreading along his massive fist in misty Hollow Earth jungle",
    ),
    (
        ("paul atreides", "muad'dib", "fremen", "chani", "stilgar"),
        "tight cinematic close-up of a Dune Fremen warrior in matte-charcoal weathered stillsuit collar and nose-tube catchpocket, piercing luminous sapphire-blue Eyes of Ibad reflecting golden Arrakis desert light, dusty windblown cloak",
    ),
    (
        ("sandworm", "shai-hulud"),
        "monumental close-up of a colossal Dune sandworm breaching from golden Arrakis dunes, thousands of translucent crystalline teeth emerging from a towering wall of sunlit ochre dust",
    ),
    (
        ("harry potter", "hermione", "ron weasley", "marauder", "hogwarts"),
        "tight moody close-up of dark wool Hogwarts robes, weathered wooden wand tip igniting warm golden sparks inside an ancient candlelit Scottish stone corridor with drifting dust motes and f/1.4 bokeh",
    ),
    (
        ("dumbledore", "voldemort", "snape", "ravenclaw", "slytherin"),
        "dramatic close-up of intricately embroidered dark medieval wizard robes and glowing arcane runes inside a towering gothic candlelit Hogwarts hall bathed in cold stormy moonlight",
    ),
    (
        ("batman", "bruce wayne"),
        "tight neo-noir close-up of rain-beaded matte dark-charcoal armored batsuit cowl and stitched leather collar illuminated by warm sodium-amber Gotham street reflections in pouring rain",
    ),
    (
        ("superman", "clark kent", "man of tomorrow"),
        "dramatic close-up of textured royal-blue Kryptonian suit fabric and embossed crimson-and-gold chest emblem catching warm golden sunrise rim light against blurred Metropolis glass towers",
    ),
    (
        ("targaryen", "daemon", "rhaenyra", "aemond", "dragon"),
        "dramatic close-up of braided platinum hair, embossed dark steel-and-crimson Targaryen armor, flickering torchlight reflections and drifting embers with a dragon silhouette in smoky sky behind",
    ),
    (
        ("star wars", "jedi", "sith", "darth", "mandalorian", "starfighter"),
        "tight cinematic close-up of weathered scuffed metallic armor or coarse woven Jedi hood illuminated by the intense blue or crimson glow of a plasma lightsaber blade in smoky corridor haze",
    ),
    (
        ("vecna", "upside down", "hawkins", "eleven", "stranger things"),
        "atmospheric 1980s close-up of wet dark Upside Down vines, floating white ash spores, and dramatic crimson storm lightning reflecting on a vintage suburban window at night",
    ),
]

_WORLD_CINEMA_BIBLE = [
    (
        ("marvel", "mcu", "avengers", "doomsday", "secret wars", "doctor strange", "deadpool", "spider-man", "loki", "x-men", "clea", "venom"),
        "IMAX 65mm anamorphic cinema still, f/1.4 ultra-shallow depth of field, rich tactile fabric and metal micro-textures, deep shadow falloff, crisp specular highlights, volumetric mist",
    ),
    (
        ("godzilla", "kong", "supernova", "monsterverse", "hollow earth", "titan"),
        "Legendary Pictures IMAX 70mm monumental cinematography, storm rain droplets, glowing cyan-and-amber volumetric atmosphere, rich dark contrast",
    ),
    (
        ("dune", "arrakis", "atreides", "fremen", "water of life", "messiah"),
        "Denis Villeneuve and Greig Fraser IMAX 65mm cinematography, muted desert ochre and slate-blue palette, fine 35mm film grain, brutalist scale",
    ),
    (
        ("harry potter", "hogwarts", "wizarding", "dumbledore", "ravenclaw"),
        "Warner Bros 35mm dark-fantasy cinematography, warm flickering candlelight gold against deep Scottish twilight blue, drifting dust motes, shallow bokeh",
    ),
    (
        ("batman", "gotham", "dc", "superman"),
        "Greig Fraser neo-noir anamorphic 35mm cinematography, rain-slicked specular reflections, deep shadow contrast with warm amber rim light",
    ),
    (
        ("house of the dragon", "game of thrones", "westeros", "targaryen", "dunk"),
        "HBO prestige 35mm medieval cinematography, natural flickering firelight, gritty practical leather, hammered iron, and atmospheric smoke",
    ),
    (
        ("star wars", "starfighter", "mandalorian"),
        "ILM practical live-action sci-fi cinematography, lived-in scuffed metal textures, subtle anamorphic lens flare, smoky industrial haze",
    ),
    (
        ("stranger things", "hawkins", "upside down"),
        "1980s Kodak 35mm practical film cinematography, nocturnal fog, deep indigo shadows, glowing red lightning highlights",
    ),
]

_FLUX_SAFETY_SUBS = [
    (r"\bslicing\b", "opening"),
    (r"\bslice\b", "open"),
    (r"\bslashing\b", "parting"),
    (r"\bdagger\b", "glowing arcane crystal shard"),
    (r"\bknife\b", "glowing arcane shard"),
    (r"\bblood(?:y|ied)?\b", "crimson arcane glow"),
    (r"\bkill(?:ing|ed|s)?\b", "defeating"),
    (r"\bmurder(?:ing|ed|s)?\b", "confronting"),
    (r"\bdead\b", "fallen"),
    (r"\bcorpse\b", "fallen figure"),
    (r"\bwar\b", "cosmic clash"),
    (r"\bweapon(?:s)?\b", "arcane relic"),
    (r"\bgun(?:s)?\b", "energy artifact"),
    (r"\brifle(?:s)?\b", "energy staff"),
    (r"\bexplod(?:e|ing|ed)\b", "radiating bright energy"),
    (r"\bdestroying\b", "fracturing"),
    (r"\bterrifying\b", "imposing"),
    (r"\bsoldier(?:s)?\b", "armored sentinel"),
]


def _sanitize_flux_prompt(text):
    s = str(text or "").strip()
    for pat, repl in _FLUX_SAFETY_SUBS:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def _enhance_cinematic_ai_prompt(prompt_text, state=None):
    """Build macro-cinematic, film-accurate 9:16 prompt matching tight close-up theatrical framing (zero costume bleed)."""
    base = _sanitize_flux_prompt(prompt_text)
    beat_low = base.lower()
    world_low = f"{beat_low} {(state or {}).get('fallback_entity', '')}".lower()

    char_hits = []
    for kws, spec in _CHARACTER_VISUAL_BIBLE:
        if any(k in beat_low for k in kws):
            char_hits.append(spec)
            if len(char_hits) >= 2:
                break

    world_spec = "IMAX 65mm anamorphic cinema still, f/1.4 ultra-shallow bokeh, crisp tactile textures, dramatic rim lighting, deep moody shadow falloff"
    for kws, spec in _WORLD_CINEMA_BIBLE:
        if any(k in world_low for k in kws):
            world_spec = spec
            break

    parts = [f"Ultra-detailed live-action theatrical film frame: {base}."]
    if char_hits:
        parts.append("Screen-accurate visual details: " + "; ".join(char_hits) + ".")
    parts.append(f"Camera & lighting: {world_spec}.")
    parts.append(
        "Dynamic tight close-up or dramatic angled vertical 9:16 composition filling the entire frame (NOT a stiff centered standing portrait). "
        "Photorealistic live-action film grain. STRICTLY NO text, NO words, NO logos, NO watermarks, NO comic style, NO poster collage, NO split screen."
    )
    return " ".join(parts)[:1850]


def _call_cf_flux_v18_1(prompt_text, out_jpg, state=None):
    """Generate 9:16 frame via FLUX.2 [klein] 4B (safe retry on 400 flag, NEVER globally disabled on 400) -> FLUX.1 [schnell] steps=8 fallback."""
    import base64
    from io import BytesIO
    from PIL import Image, ImageEnhance, ImageOps

    if state and state.get("cf_quota_hit"):
        return None

    cf_acc = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or os.environ.get("CF_ACCOUNT_ID") or "").strip()
    cf_tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CF_API_TOKEN") or "").strip()
    if not cf_acc or not cf_tok:
        print("[CF FLUX ERR] Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN", flush=True)
        return None

    full_prompt = _enhance_cinematic_ai_prompt(prompt_text, state=state)
    headers = {"Authorization": f"Bearer {cf_tok}"}

    def _save_cf_resp(resp):
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "image/" in ctype:
            raw_bytes = resp.content
        else:
            data = resp.json()
            b64_img = (data.get("result") or {}).get("image", "")
            raw_bytes = base64.b64decode(b64_img) if b64_img else b""
        if not raw_bytes or len(raw_bytes) < 10000:
            return None
        im = Image.open(BytesIO(raw_bytes)).convert("RGB")
        # ImageOps.fit keeps exact 9:16 proportions for BOTH 576x1024 (FLUX.2) and 1024x1024 (FLUX.1) without stretching!
        im = ImageOps.fit(im, (VIDEO_W, VIDEO_H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.36))
        im = ImageEnhance.Sharpness(im).enhance(1.08)
        im = ImageEnhance.Contrast(im).enhance(1.04)
        im.save(out_jpg, "JPEG", quality=94)
        return os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 15000

    # Attempt 1: FLUX.2 [klein] 4B (try full prompt, then softer cosmic/moody retry if safety-flagged)
    if not (state and state.get("flux2_unavailable")):
        url_f2 = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-2-klein-4b"
        f2_prompts = [
            full_prompt,
            f"Cinematic atmospheric close-up scene illustrating: {_sanitize_flux_prompt(prompt_text)}. Moody theatrical rim lighting, f/1.4 shallow bokeh, IMAX 65mm film grain, vertical 9:16, no text, no logos.",
        ]
        for attempt_i, fp in enumerate(f2_prompts):
            try:
                r2 = requests.post(
                    url_f2,
                    headers=headers,
                    files={
                        "prompt": (None, fp),
                        "width": (None, "576"),
                        "height": (None, "1024"),
                    },
                    timeout=(6, 32),
                )
                if r2.status_code == 200 and _save_cf_resp(r2):
                    return "flux2_ai"
                if r2.status_code == 429:
                    if state is not None:
                        state["cf_quota_hit"] = True
                    print("[CF FLUX QUOTA] HTTP 429 on flux-2-klein-4b.", flush=True)
                    return None
                if r2.status_code in (401, 403, 404):
                    if state is not None:
                        state["flux2_unavailable"] = True
                    print(f"[CF FLUX2 DISABLED] HTTP {r2.status_code}: {r2.text[:140]}", flush=True)
                    break
                # HTTP 400 (safety flag) is per-prompt ONLY — do NOT disable FLUX.2 for other beats!
                print(f"[CF FLUX2 RETRY {attempt_i+1}] HTTP {r2.status_code}: {r2.text[:120]}", flush=True)
            except Exception as e:
                print(f"[CF FLUX2 EXC] {e}", flush=True)
                break

    # Attempt 2: FLUX.1 [schnell] at full steps=8 (STRICTLY prompt + steps only — no width/height!)
    url_f1 = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    try:
        r1 = requests.post(
            url_f1,
            headers={**headers, "Content-Type": "application/json"},
            json={"prompt": full_prompt, "steps": 8},
            timeout=(6, 32),
        )
        if r1.status_code == 429:
            if state is not None:
                state["cf_quota_hit"] = True
            print("[CF FLUX QUOTA] HTTP 429 on flux-1-schnell.", flush=True)
            return None
        if r1.status_code == 200 and _save_cf_resp(r1):
            return "flux1_ai"
        print(f"[CF FLUX1 ERR] HTTP {r1.status_code}: {r1.text[:140]}", flush=True)
        return None
    except Exception as e:
        print(f"[CF FLUX1 EXC] {e}", flush=True)
        return None


def _generate_ai_scene(prompt_text, out_jpg, beat_idx=0, state=None, is_explicit_ai=True):
    return _call_cf_flux_v18_1(prompt_text, out_jpg, state=state)


_UNRELEASED_TMDB_RE = re.compile(
    r"\b(doomsday|secret wars|dune[:\s]+(?:part\s*three|messiah)|batman\s+part\s*ii|batman\s*2|"
    r"hunt for gollum|harry potter\s*\(?hbo|house of the dragon\s*season\s*3)\b",
    flags=re.IGNORECASE,
)

def _fetch_tmdb_assets_for_entity(entity_title):
    """Fetch real scene stills: TV episode stills FIRST (never posters), skipping unreleased titles."""
    if not TMDB_API_KEY or not entity_title or _UNRELEASED_TMDB_RE.search(entity_title):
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

            # For TV shows (WandaVision, Loki, Stranger Things, etc.), prioritize real episode stills FIRST (never promo posters!)
            if mtype == "tv":
                for season_num in (2, 1):
                    sr = requests.get(f"https://api.themoviedb.org/3/tv/{mid}/season/{season_num}", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
                    if sr.status_code == 200:
                        for ep in sr.json().get("episodes", [])[:12]:
                            sp = ep.get("still_path")
                            if sp:
                                u = f"https://image.tmdb.org/t/p/original{sp}"
                                if u not in seen:
                                    seen.add(u)
                                    stills.append(u)

            ir = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/images", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
            if ir.status_code == 200:
                clean_bds = [
                    b for b in ir.json().get("backdrops", [])[:30]
                    if b.get("iso_639_1") is None and b.get("file_path") and float(b.get("aspect_ratio") or 1.77) >= 1.70
                ]
                # Skip top 6 highest-voted backdrops on movies with deep galleries (usually floating-head posters/key art)
                if len(clean_bds) > 16:
                    clean_bds = clean_bds[8:]
                elif len(clean_bds) > 12:
                    clean_bds = clean_bds[6:]
                elif len(clean_bds) > 6:
                    clean_bds = clean_bds[3:]
                elif len(clean_bds) > 4:
                    clean_bds = clean_bds[2:]
                for b in clean_bds[:14]:
                    u = f"https://image.tmdb.org/t/p/original{b['file_path']}"
                    if u not in seen:
                        seen.add(u)
                        stills.append(u)

            vr = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/videos", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
            if vr.status_code == 200:
                tr_added = 0
                for v in vr.json().get("results", []):
                    if v.get("site") == "YouTube" and v.get("key") and v.get("type") in ("Clip", "Trailer", "Teaser"):
                        yt_keys.append(v["key"])
                        if tr_added < 3:
                            tu = f"https://i.ytimg.com/vi/{v['key']}/maxresdefault.jpg"
                            if tu not in seen:
                                seen.add(tu)
                                stills.append(tu)
                                tr_added += 1

            if len(stills) >= 12:
                break
    except Exception as e:
        print(f"[TMDB ASSETS ERR] {entity_title}: {e}", flush=True)
    return {"stills": stills[:16], "yt_keys": yt_keys[:2]}


_YT_REJECT_RE = re.compile(
    r"\b(explained|breakdown|theory|theories|review|reaction|reacts?|easter eggs?|things you missed|"
    r"details you missed|top\s*\d+|ranked|recap|podcast|interview|pitch meeting|honest trailer|"
    r"new rockstars|heavy spoilers|screencrush|screen crush|emergency awesome|canadian lad|watchmojo|"
    r"looper|nerdist|screen rant|screenrant|screen master|comicbook|edit|tribute|amv|fan\s*made|"
    r"concept trailer|who is|why\s|how\s|shorts|vs\.?|versus)\b|#shorts",
    flags=re.IGNORECASE,
)

_YT_PREFER_RE = re.compile(
    r"\b(clip|scene|4k|uhd|hd|1080p|imax|movieclips|official|post[-\s]?credit|mid[-\s]?credit|blu[-\s]?ray|fight|battle)\b",
    flags=re.IGNORECASE,
)


def _pick_clean_yt_candidate(lines):
    """Score ytsearch5 flat-playlist metadata and return the cleanest raw movie clip ID (rejecting hosts/commentary)."""
    best_id, best_score = None, -999
    for ln in lines:
        parts = ln.split("\t")
        if len(parts) < 4:
            continue
        vid_id, dur_s, channel, title = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if not vid_id or len(vid_id) < 8:
            continue
        blob = f"{title} {channel}"
        if _YT_REJECT_RE.search(blob):
            continue
        try:
            dur_val = float(dur_s) if dur_s and dur_s.upper() != "NA" else 120.0
        except ValueError:
            dur_val = 120.0
        # Reject tiny Shorts re-edits (<18s) and long video essays (>11 min)
        if dur_val < 18 or dur_val > 660:
            continue
        score = len(_YT_PREFER_RE.findall(blob)) * 10
        if 35 <= dur_val <= 320:
            score += 6
        if "movieclips" in channel.lower() or "official" in channel.lower() or "marvel entertainment" in channel.lower():
            score += 12
        if score > best_score:
            best_score = score
            best_id = vid_id
    return best_id


def _vision_pick_best_image(candidate_paths, expected_subject, narration, state, min_score=8):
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
            f"Narration: '{narration}'\nExpected movie/TV scene: '{expected_subject}'\n"
            f"Pick the ONE image index that is a CLEAN, unedited movie/TV scene frame matching the narration. "
            f"STRICTLY REJECT (give score <= 2): any YouTube host or commentator speaking to camera in a room/in front of shelves, "
            f"split-screen or side-by-side comparison frames, large channel watermarks or burned-in subtitles, "
            f"promotional cast posters, floating-head collages, movie/trailer title cards, YouTube thumbnail text overlays, burned-in captions or studio logos, cartoon stickers, blank/black frames, or ANY image showing a different character or unrelated scene than the narration. ONLY score 8-10 if the image clearly and accurately depicts the exact character, creature, prop, or location mentioned in the narration. "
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


_GIPHY_STUDIO_ACCOUNTS = {
    "marvel", "marvelstudios", "marvelentertainment", "avengers", "deadpoolmovie",
    "spidermanmovie", "venommovie", "xmen", "harrypotter", "wizardingworld",
    "dunemovie", "starwars", "dc", "batman", "hbo", "houseofthedragon",
    "gameofthrones", "strangerthings", "netflix", "sonypictures", "disneyplus",
    "20thcenturystudios", "wbpictures", "warnerbros", "primevideo", "lotronprime",
    "theboys", "peacock", "paramountmovies", "universalpictures", "lionsgate",
}

_GIPHY_MEME_REJECT_RE = re.compile(
    r"\b(happy birthday|good morning|good night|thank you|thanks|congrats|congratulations|"
    r"lol|lmao|rofl|meme|reaction|applause|clapping|bye|hello|hi there|monday|friday|"
    r"sticker|emoji|gif text|typography|quote|thumbs up|wink|kiss|love you|"
    r"blu[-\s]?ray|digital|in theaters|now playing|available now|dvd|caption|subtitle|come again)\b",
    flags=re.IGNORECASE,
)

_CLIP_QUERY_NOISE_RE = re.compile(
    r"\b(official|clip|clips|scene|scenes|4k|uhd|hd|1080p|720p|movie|film|post|mid|credit|credits|"
    r"trailer|teaser|full|ending|explained|breakdown|theory|reaction|reveal|revealed|secret|hidden)\b",
    flags=re.IGNORECASE,
)


def _clean_clip_query(entity, subject=""):
    base = _CLIP_QUERY_NOISE_RE.sub(" ", f"{entity} {subject}")
    words = []
    seen = set()
    for w in re.findall(r"[A-Za-z0-9'-]{2,}", base):
        lw = w.lower()
        if lw in ("the", "and", "of", "in", "to", "for", "with", "from", "its", "his", "her", "their", "this", "that"):
            continue
        if lw not in seen:
            seen.add(lw)
            words.append(w)
        if len(words) >= 4:
            break
    return " ".join(words).strip() or (entity or "").strip()


def _fetch_apple_preview_url(entity_title, state):
    """Fetch official HD .m4v preview URL from Apple iTunes Search API (0 keys, never expires)."""
    if not entity_title or _UNRELEASED_TMDB_RE.search(entity_title):
        return None
    cache = state.setdefault("apple_cache", {})
    with state["budget_lock"]:
        if entity_title in cache:
            return cache[entity_title]

    ent_toks = _vault_tokens(entity_title)
    found_url = None
    for media, entity in (("tvShow", "tvEpisode"), ("movie", "movie")):
        try:
            r = requests.get(
                "https://itunes.apple.com/search",
                params={"term": entity_title, "media": media, "entity": entity, "limit": 5, "country": "US"},
                headers=HTTP_HEADERS,
                timeout=(4, 7),
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("results", []):
                purl = (item.get("previewUrl") or "").strip()
                if not purl or not purl.startswith("http"):
                    continue
                cand_name = f"{item.get('collectionName', '')} {item.get('trackName', '')}"
                c_toks = _vault_tokens(cand_name)
                overlap = len(ent_toks & c_toks)
                if ent_toks and (overlap >= 2 or (len(ent_toks) <= 2 and overlap >= 1)):
                    found_url = purl
                    break
            if found_url:
                break
        except Exception:
            continue

    with state["budget_lock"]:
        cache[entity_title] = found_url
    return found_url


def _extract_apple_preview_clip(resolved_ent, expected_subject, narration, dur, out_mp4, work_dir, idx, claim_fn, state):
    """Disabled in v18.1: images-only high-accuracy pipeline (AI + original-res TMDB/trailer stills)."""
    return None, None

def _render_nonloop_montage(selected_clips, dur, out_mp4):
    """Stitch 1-5 DISTINCT clips end-to-end with clean edge/subtitle crop and ZERO looping."""
    if not selected_clips:
        return False

    max_caps = [min(cd * 1.25, dur) for _, _, _, cd in selected_clips]
    total_cap = sum(max_caps)
    if total_cap < dur * 0.78:
        return False

    inputs = []
    fc = []
    n = len(selected_clips)
    remaining = dur

    for k, (_, _, raw_mp4, cdur) in enumerate(selected_clips):
        inputs.extend(["-i", raw_mp4])
        if k == n - 1:
            seg_d = max(0.7, remaining)
        else:
            share = dur * (max_caps[k] / total_cap)
            seg_d = max(0.9, min(max_caps[k], share))
            remaining -= seg_d

        slow = min(1.25, max(1.0, seg_d / max(0.4, cdur)))
        raw_cut = min(cdur, seg_d / slow + 0.08)

        # Reset PTS BEFORE trim so clips with non-zero start timestamps never render blank
        crop_f = "crop=trunc(iw*0.94/2)*2:trunc(ih*0.80/2)*2:trunc(iw*0.03/2)*2:trunc(ih*0.02/2)*2"
        fc.append(
            f"[{k}:v]setpts=PTS-STARTPTS,trim=0:{raw_cut:.3f},setpts=(PTS-STARTPTS)*{slow:.3f},{crop_f},fps={FPS},split=2[bg{k}][fg{k}]"
        )
        fc.append(
            f"[bg{k}]scale=144:256:force_original_aspect_ratio=increase,"
            f"crop=144:256,gblur=sigma=4,eq=brightness=-0.18,scale={VIDEO_W}:{VIDEO_H}:flags=bilinear[bgb{k}]"
        )
        fc.append(
            f"[fg{k}]scale={VIDEO_W}:-2:flags=lanczos,eq=contrast=1.06:saturation=1.06[fgs{k}]"
        )
        fc.append(
            f"[bgb{k}][fgs{k}]overlay=(W-w)/2:(H-h)/2+30,trim=0:{seg_d:.3f},setpts=PTS-STARTPTS,setsar=1,format=yuv420p[v{k}]"
        )

    if n > 1:
        concat_in = "".join(f"[v{k}]" for k in range(n))
        fc.append(
            f"{concat_in}concat=n={n}:v=1:a=0,tpad=stop_mode=clone:stop_duration=1.2,trim=0:{dur:.3f},setpts=PTS-STARTPTS[vout]"
        )
    else:
        fc.append(f"[v0]tpad=stop_mode=clone:stop_duration=1.2,trim=0:{dur:.3f},setpts=PTS-STARTPTS[vout]")

    try:
        with _FFMPEG_RENDER_SEM:
            subprocess.run(
                [
                    "ffmpeg", "-y", *inputs,
                    "-filter_complex", ";".join(fc),
                    "-map", "[vout]", "-an", "-threads", "2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                    "-t", f"{dur:.3f}", out_mp4,
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=45,
            )
        return os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 35000
    except subprocess.CalledProcessError as e:
        err_tail = (e.stderr or "").strip().replace("\n", " ")[-240:]
        print(f"[MONTAGE FFMPEG ERR] {err_tail}", flush=True)
        return False
    except Exception as e:
        print(f"[MONTAGE RENDER ERR] {e}", flush=True)
        return False


def _search_giphy_cached(query, state):
    cache = state.setdefault("giphy_search_cache", {})
    key = query.lower().strip()
    with state["budget_lock"]:
        if key in cache:
            return cache[key]
    try:
        r = requests.get(
            "https://api.giphy.com/v1/gifs/search",
            params={"api_key": GIPHY_API_KEY, "q": query, "limit": 30, "rating": "pg-13", "lang": "en"},
            headers=HTTP_HEADERS,
            timeout=(4, 8),
        )
        if r.status_code in (401, 403, 429):
            state["giphy_blocked"] = True
            print(f"[GIPHY BLOCKED] HTTP {r.status_code}: {r.text[:140]}", flush=True)
            return []
        items = r.json().get("data") or [] if r.status_code == 200 else []
    except Exception as e:
        print(f"[GIPHY SEARCH EXC] {query}: {e}", flush=True)
        items = []
    with state["budget_lock"]:
        cache[key] = items
    return items


def _extract_giphy_studio_clip(resolved_ent, expected_subject, narration, dur, out_mp4, work_dir, idx, claim_fn, state):
    """Disabled in v18.0: GIF clips hurt retention; use FLUX 9:16 AI + Apple HD Previews + poster-free TMDB stills."""
    return None, None


def test_auto_clips_live():
    """Live 5-second diagnostic for /admin/test-clips: renders a real 5s non-looping montage on Cloud Run (0 FLUX Neurons)."""
    import tempfile, shutil
    res = {"giphy_key_set": bool(GIPHY_API_KEY), "apple_tv_ok": False, "montage_ok": False}
    tmp_dir = tempfile.mkdtemp(prefix="clip_test_")
    try:
        state = {
            "budget_lock": threading.Lock(),
            "apple_cache": {},
            "vision_blocked": True,
            "giphy_blocked": False,
            "auto_clips_left": 5,
            "session_giphy_used": set(),
        }
        res["apple_tv_ok"] = bool(_fetch_apple_preview_url("House of the Dragon", state))
        out_mp4 = os.path.join(tmp_dir, "test_montage.mp4")
        mp4_p, keys = _extract_giphy_studio_clip(
            "Deadpool & Wolverine", "Deadpool Wolverine fight scene",
            "Logan proved his sacrifice stabilized the timeline.", 5.0,
            out_mp4, tmp_dir, 0, lambda k, dry_run=False: True, state
        )
        if mp4_p and os.path.exists(mp4_p):
            res["montage_ok"] = True
            res["montage_dur_sec"] = round(_probe_video_duration(mp4_p), 2)
            res["montage_bytes"] = os.path.getsize(mp4_p)
            res["montage_clips"] = (keys or "").split(",") if keys else []
        res["ok"] = res["montage_ok"]
    except Exception as e:
        res["error"] = str(e)
        res["ok"] = False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return res


_VAULT_STOPWORDS = {
    "the", "and", "of", "in", "to", "a", "an", "for", "on", "at", "by", "from", "with",
    "mp4", "mov", "mkv", "webm", "hd", "4k", "1080p", "720p", "clip", "scene", "official",
}


def _vault_tokens(text):
    t = (text or "").lower()
    for a, b in (
        ("spiderman", "spider man"), ("ironman", "iron man"), ("antman", "ant man"),
        ("xmen", "x men"), ("starwars", "star wars"), ("harrypotter", "harry potter"),
        ("deadpoolandwolverine", "deadpool wolverine"),
    ):
        t = t.replace(a, b)
    return {w for w in re.findall(r"[a-z0-9]{2,}", t) if w not in _VAULT_STOPWORDS}


def _load_gcs_vault():
    """List all .mp4/.mov/.mkv/.webm clips in GCS_CLIP_BUCKET in a single free Class A call."""
    ctx = {"bucket": GCS_CLIP_BUCKET, "headers": {}, "blobs": [], "downloaded": {}, "dl_lock": threading.Lock()}
    if not GCS_CLIP_BUCKET:
        return ctx
    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
        creds.refresh(GoogleAuthRequest())
        headers = {"Authorization": f"Bearer {creds.token}"}
        url = f"https://storage.googleapis.com/storage/v1/b/{GCS_CLIP_BUCKET}/o?maxResults=1000"
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            items = r.json().get("items") or []
            blobs = [
                it["name"] for it in items
                if it.get("name") and it["name"].lower().endswith((".mp4", ".mov", ".mkv", ".webm"))
            ]
            ctx["headers"] = headers
            ctx["blobs"] = sorted(blobs)
            print(f"[GCS VAULT] Loaded {len(blobs)} clips from gs://{GCS_CLIP_BUCKET}", flush=True)
        else:
            print(f"[GCS VAULT ERR] HTTP {r.status_code}: {r.text[:140]}", flush=True)
    except Exception as e:
        print(f"[GCS VAULT EXC] {e}", flush=True)
    return ctx


def _probe_video_duration(path):
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=6,
        )
        val = float((p.stdout or "").strip())
        if val > 0.5:
            return val
    except Exception:
        pass
    return 12.0


def _download_vault_blob(vault_ctx, blob_name, work_dir):
    with vault_ctx["dl_lock"]:
        cached = vault_ctx["downloaded"].get(blob_name)
        if cached and os.path.exists(cached):
            return cached
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", blob_name)
        local_p = os.path.join(work_dir, f"vsrc_{safe_name}")
        enc = urllib.parse.quote(blob_name, safe="")
        url = f"https://storage.googleapis.com/storage/v1/b/{vault_ctx['bucket']}/o/{enc}?alt=media"
        try:
            with requests.get(url, headers=vault_ctx["headers"], stream=True, timeout=(5, 25)) as r:
                if r.status_code != 200:
                    return None
                with open(local_p, "wb") as f:
                    for chunk in r.iter_content(chunk_size=262144):
                        if chunk:
                            f.write(chunk)
            if os.path.exists(local_p) and os.path.getsize(local_p) > 30000:
                vault_ctx["downloaded"][blob_name] = local_p
                return local_p
        except Exception as e:
            print(f"[GCS DL ERR] {blob_name}: {e}", flush=True)
    return None


def _extract_gcs_vault_clip(beat, resolved_ent, dur, out_mp4, work_dir, idx, claim_fn, state):
    """Match a beat to the cleanest clip in GCS_CLIP_BUCKET and slice a non-repeating 9:16 moving segment."""
    vault_ctx = state.get("vault") or {}
    blobs = vault_ctx.get("blobs") or []
    if not blobs or state.get("vault_clips_left", 0) <= 0:
        return None, None, None

    entity_kw = _vault_tokens(f"{beat.get('beat_tmdb_title', '')} {resolved_ent} {state.get('fallback_entity', '')}")
    beat_kw = _vault_tokens(f"{beat.get('scene_clip_query', '')} {beat.get('expected_subject', '')} {beat.get('narration', '')}")

    scored = []
    for b in blobs:
        b_kw = _vault_tokens(b)
        ent_hits = len(b_kw & entity_kw)
        if ent_hits < 1:
            continue
        score = ent_hits * 5 + len(b_kw & beat_kw) * 2
        scored.append((score, b))
    if not scored:
        return None, None, None
    scored.sort(key=lambda x: x[0], reverse=True)

    # Pass 1: fresh slice not used in recent 40 Shorts; Pass 2: allow wrap-around (still unique within this Short)
    for allow_history_reuse in (False, True):
        for _, blob_name in scored[:4]:
            local_src = _download_vault_blob(vault_ctx, blob_name, work_dir)
            if not local_src:
                continue
            clip_dur = _probe_video_duration(local_src)
            max_start = max(0.0, clip_dur - dur - 0.25)
            if max_start <= 0.6:
                offsets = [0.0]
            else:
                step = max(dur + 0.5, 4.5)
                offsets = []
                t_cur = 0.8
                while t_cur <= max_start and len(offsets) < 8:
                    offsets.append(round(t_cur, 2))
                    t_cur += step
                if not offsets:
                    offsets = [0.5]

            chosen = None
            for slot_i, st_sec in enumerate(offsets):
                mkey = f"gcs:{blob_name}:{slot_i}"
                with state["budget_lock"]:
                    if mkey in state["session_vault_used"]:
                        continue
                if not allow_history_reuse and not claim_fn(mkey, dry_run=True):
                    continue
                with state["budget_lock"]:
                    if mkey in state["session_vault_used"]:
                        continue
                    state["session_vault_used"].add(mkey)
                if not allow_history_reuse:
                    claim_fn(mkey, dry_run=False)
                chosen = (st_sec, mkey)
                break

            if not chosen:
                continue
            st_sec, chosen_key = chosen
            vf = (
                f"split=2[bg][fg];"
                f"[bg]scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=increase,crop={VIDEO_W}:{VIDEO_H},"
                f"gblur=sigma=28,eq=brightness=-0.18[bgb];"
                f"[fg]scale={VIDEO_W}:-2,eq=contrast=1.06:saturation=1.06[fgs];"
                f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2+30,fps={FPS},tpad=stop_mode=clone:stop_duration=2,setsar=1,format=yuv420p"
            )
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-ss", f"{st_sec:.2f}", "-t", f"{dur + 0.15:.3f}", "-i", local_src,
                        "-an", "-vf", vf,
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-t", f"{dur:.3f}", out_mp4
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=16,
                )
                if os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 35000:
                    with state["budget_lock"]:
                        state["vault_clips_left"] = max(0, state.get("vault_clips_left", 0) - 1)
                    return out_mp4, (None if allow_history_reuse else chosen_key), os.path.basename(blob_name)
            except Exception as e:
                print(f"[GCS SLICE ERR] {blob_name}: {e}", flush=True)
    return None, None, None


def _resolve_beat_visual(idx, beat, dur, entity_cache, work_dir, claim_fn, state):
    vmode = (beat.get("visual_mode") or "ai_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or beat.get("image_prompt") or expected).strip()
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")
    last_idx = state.get("last_idx", -1)

    if vmode == "real_scene" and idx != last_idx:
        assets = entity_cache.get(entity) or {"stills": [], "yt_keys": []}
        resolved_ent = entity
        if not assets.get("stills") and state.get("fallback_entity"):
            assets = entity_cache.get(state["fallback_entity"]) or assets
            resolved_ent = state["fallback_entity"]

        if idx < last_idx and state.get("vault_clips_left", 0) > 0:
            vault_mp4 = os.path.join(work_dir, f"vault_clip_{idx:02d}.mp4")
            v_path, v_key, v_blob = _extract_gcs_vault_clip(
                beat, resolved_ent, dur, vault_mp4, work_dir, idx, claim_fn, state
            )
            if v_path:
                return idx, v_path, True, f"real_gcs_clip:{v_blob}", v_key

        if idx < last_idx and state.get("auto_clips_left", 0) > 0:
            apple_mp4 = os.path.join(work_dir, f"apple_clip_{idx:02d}.mp4")
            a_path, a_key = _extract_apple_preview_clip(
                resolved_ent, expected, beat.get("narration", ""), dur, apple_mp4, work_dir, idx, claim_fn, state
            )
            if a_path:
                return idx, a_path, True, f"real_apple_clip:{resolved_ent}", a_key

            giphy_mp4 = os.path.join(work_dir, f"giphy_clip_{idx:02d}.mp4")
            g_path, g_key = _extract_giphy_studio_clip(
                resolved_ent, expected, beat.get("narration", ""), dur, giphy_mp4, work_dir, idx, claim_fn, state
            )
            if g_path:
                return idx, g_path, True, f"real_giphy_clip:{resolved_ent}", g_key

        stills = assets.get("stills", [])
        unused_stills = [u for u in stills if claim_fn(f"tmdb:{os.path.basename(u)}", dry_run=True)]
        # Beat 0 (0-3s hook): never use static TMDB backdrops when FLUX AI is available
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
                    best_i = _vision_pick_best_image([cp for _, cp in cand_items], expected, beat.get("narration", ""), state, min_score=8)
                if best_i is None and state["vision_blocked"] and state.get("cf_quota_hit"):
                    best_i = 0
                if best_i is not None:
                    chosen_key, chosen_cp = cand_items[best_i]
                    if claim_fn(chosen_key, dry_run=False):
                        os.replace(chosen_cp, out_jpg)
                        return idx, out_jpg, False, f"real_tmdb_still:{resolved_ent}", chosen_key

    ai_tag = _generate_ai_scene(ai_prompt, out_jpg, beat_idx=idx, state=state, is_explicit_ai=(vmode == "ai_scene"))
    if ai_tag:
        tag = ai_tag if vmode == "ai_scene" else f"{ai_tag}_dynamic"
        return idx, out_jpg, False, tag, None

    # STRICT zero-cross-movie fallback: ONLY try this beat's own entity or the topic's released anchor
    cand_entities = []
    for ent_name in (entity, state.get("fallback_entity", "")):
        if ent_name and ent_name not in cand_entities:
            cand_entities.append(ent_name)

    for ent_name in cand_entities:
        unused = [
            u for u in (entity_cache.get(ent_name) or {}).get("stills", [])
            if claim_fn(f"tmdb:{os.path.basename(u)}", dry_run=True)
        ]
        if not unused:
            continue
        cands = []
        for c_i, u in enumerate(unused[:3]):
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                if r.status_code == 200 and len(r.content) > 15000:
                    cp = os.path.join(work_dir, f"cap_cand_{idx:02d}_{c_i}.jpg")
                    if _frame_image_9x16(r.content, cp):
                        cands.append((f"tmdb:{os.path.basename(u)}", cp))
            except Exception:
                continue
        if not cands:
            continue
        pick = None
        if not state["vision_blocked"]:
            pick = _vision_pick_best_image([cp for _, cp in cands], expected, beat.get("narration", ""), state, min_score=5)
        if pick is None:
            pick = 0
        chosen_k, chosen_cp = cands[pick]
        if claim_fn(chosen_k, dry_run=False):
            os.replace(chosen_cp, out_jpg)
            return idx, out_jpg, False, f"real_tmdb_budget_cap:{ent_name}", chosen_k

    for ent_name in cand_entities:
        stills_list = (entity_cache.get(ent_name) or {}).get("stills", [])
        if stills_list:
            u = stills_list[idx % len(stills_list)]
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_jpg):
                    return idx, out_jpg, False, f"real_tmdb_reuse:{ent_name}", None
            except Exception:
                continue

    raise RuntimeError(
        f"No visual available on beat {idx} (entity={entity!r}, fallback={state.get('fallback_entity')!r}, "
        f"cf_blocked={state.get('cf_blocked')}, hook_ai_left={state.get('hook_ai_left')}, "
        f"body_ai_left={state.get('body_ai_left')}, outro_ai_left={state.get('outro_ai_left')})."
    )


def _clean_tok(w):
    return re.sub(r"^[^a-z0-9:]+|[^a-z0-9:]+$", "", (w or "").lower())


def _is_sticky_split(words, split_idx):
    if split_idx <= 0 or split_idx >= len(words):
        return False
    a, b = _clean_tok(words[split_idx - 1]), _clean_tok(words[split_idx])
    return (a, b) in _STICKY_PAIRS


def _split_caption_chunks(text):
    """Split a beat into 1 or 2 natural caption cards—prefers punctuation and never splits 'Part 2' or names."""
    clean = re.sub(r"\?{2,}", "?", re.sub(r"!{2,}", "!", re.sub(r"\s+", " ", (text or "").strip())))
    words = clean.split()
    n = len(words)
    if n <= 5:
        return [clean] if clean else [""]

    mid = n / 2.0
    lo, hi = max(2, int(math.floor(n * 0.28))), min(n - 2, int(math.ceil(n * 0.72)))

    punct_cands = [
        i for i in range(lo, hi + 1)
        if re.search(r"[,—–?!.:]$", words[i - 1]) and not _is_sticky_split(words, i)
    ]
    if punct_cands:
        best = min(punct_cands, key=lambda i: abs(i - mid))
        return [" ".join(words[:best]), " ".join(words[best:])]

    soft_lo, soft_hi = max(2, int(math.floor(n * 0.35))), min(n - 2, int(math.ceil(n * 0.65)))
    soft_cands = [
        i for i in range(soft_lo, soft_hi + 1)
        if _clean_tok(words[i]) in _SOFT_BREAK_WORDS and not _is_sticky_split(words, i)
    ]
    if soft_cands:
        best = min(soft_cands, key=lambda i: abs(i - mid))
        return [" ".join(words[:best]), " ".join(words[best:])]

    best = (n + 1) // 2
    if _is_sticky_split(words, best):
        if best - 1 >= 2 and not _is_sticky_split(words, best - 1):
            best -= 1
        elif best + 1 <= n - 2 and not _is_sticky_split(words, best + 1):
            best += 1
    return [" ".join(words[:best]), " ".join(words[best:])]


def _is_highlight_word(word):
    tok = _clean_tok(word).rstrip("'s")
    if not tok:
        return False
    if tok in _HIGHLIGHT_WORDS:
        return True
    if any(ch.isdigit() for ch in tok):
        return True
    return False


def _render_caption_png(text_chunk, out_png):
    """Bold mobile-feed Shorts captions: thick black stroke, soft shadow, translucent dark scrim, gold keywords."""
    ov = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    clean = re.sub(r"\?{2,}", "?", re.sub(r"!{2,}", "!", re.sub(r"\s+", " ", (text_chunk or "").strip())))
    if not clean:
        ov.save(out_png)
        return

    max_w, pad_x, pad_y = VIDEO_W - 150, 34, 20
    chosen_font, chosen_lines = None, [clean]
    for fsize in (56, 50, 44, 38):
        f_try = _load_font(fsize)
        lines, cur = [], []
        for w in clean.split():
            cand = " ".join(cur + [w])
            if cur and d.textlength(cand, font=f_try) > (max_w - 2 * pad_x):
                lines.append(" ".join(cur))
                cur = [w]
            else:
                cur.append(w)
        if cur:
            lines.append(" ".join(cur))
        if len(lines) <= 2 or fsize == 38:
            chosen_font, chosen_lines = f_try, lines[:2]
            break

    lws = [int(round(d.textlength(ln, font=chosen_font))) for ln in chosen_lines]
    lh = int(chosen_font.size * 1.18)
    bw = min(max_w, max(lws) + 2 * pad_x + 12)
    bh = lh * len(chosen_lines) + 12 * (len(chosen_lines) - 1) + 2 * pad_y
    bx0, by0 = (VIDEO_W - bw) // 2, 255

    # Subtle dark cinema glass scrim so white/gold stroked text pops on any scene
    d.rounded_rectangle(
        [bx0, by0, bx0 + bw, by0 + bh],
        radius=26,
        fill=(10, 12, 20, 138),
        outline=(255, 255, 255, 36),
        width=2,
    )

    cy = by0 + pad_y - 2
    space_w = d.textlength(" ", font=chosen_font)
    for ln, lw in zip(chosen_lines, lws):
        cx = (VIDEO_W - lw) / 2.0
        for tok in ln.split():
            fill_col = (255, 212, 59, 255) if _is_highlight_word(tok) else (255, 255, 255, 255)
            # Soft drop shadow
            d.text((int(round(cx)) + 3, cy + 5), tok, font=chosen_font, fill=(0, 0, 0, 185), stroke_width=7, stroke_fill=(0, 0, 0, 185))
            # Crisp stroked foreground
            d.text((int(round(cx)), cy), tok, font=chosen_font, fill=fill_col, stroke_width=7, stroke_fill=(8, 10, 16, 255))
            cx += d.textlength(tok, font=chosen_font) + space_w
        cy += lh + 12
    ov.save(out_png)


def _render_cta_bottom_scrim(out_png):
    """Subtle dark gradient vignette over lower third so Like/Subscribe animations pop over rich outro imagery."""
    im = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    y_start = 1080
    span = float(VIDEO_H - y_start)
    for y in range(y_start, VIDEO_H, 4):
        u = (y - y_start) / span
        alpha = int(155 * (u ** 1.45))
        d.rectangle([0, y, VIDEO_W, min(VIDEO_H, y + 4)], fill=(6, 8, 14, alpha))
    im.save(out_png)


def _scale_alpha(img, factor):
    if factor >= 0.999:
        return img
    if factor <= 0.01:
        return Image.new("RGBA", img.size, (0, 0, 0, 0))
    r, g, b, a = img.split()
    a = a.point(lambda p: int(p * factor))
    return Image.merge("RGBA", (r, g, b, a))


def _draw_cursor(d, tip_x, tip_y, alpha=255):
    pts = [
        (tip_x, tip_y),
        (tip_x, tip_y + 48),
        (tip_x + 12, tip_y + 37),
        (tip_x + 21, tip_y + 56),
        (tip_x + 30, tip_y + 51),
        (tip_x + 21, tip_y + 33),
        (tip_x + 36, tip_y + 33),
    ]
    d.polygon(pts, fill=(255, 255, 255, alpha), outline=(15, 18, 25, alpha))


def _render_cta_overlays(work_dir, dur, cta_fps=20):
    n_frames = max(1, int(math.ceil(dur * cta_fps)))
    like_dir = os.path.join(work_dir, "cta_like")
    sub_dir = os.path.join(work_dir, "cta_sub")
    os.makedirs(like_dir, exist_ok=True)
    os.makedirs(sub_dir, exist_ok=True)

    f_like = _load_font(34)
    f_sub = _load_font(42)

    lw, lh = 340, 220
    sw, sh = 680, 210
    blank_like = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
    blank_sub = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))

    for i in range(n_frames):
        t = i / float(cta_fps)
        p = min(1.0, t / max(0.5, dur))

        # 1. LIKE POINTER + TAP RIPPLE (First half of CTA beat)
        like_path = os.path.join(like_dir, f"f_{i:04d}.png")
        if 0.03 <= p <= 0.54:
            im = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            in_prog = min(1.0, (p - 0.03) / 0.12)
            slide_x = int(-85 * ((1.0 - in_prog) ** 3))
            nudge = 0
            if 0.22 <= p <= 0.36:
                tap_u = (p - 0.22) / 0.14
                nudge = int(16 * math.sin(tap_u * math.pi))

            if 0.23 <= p <= 0.44:
                rip_u = (p - 0.23) / 0.21
                for ring_off in (0.0, 0.28):
                    ru = max(0.0, min(1.0, (rip_u - ring_off) / 0.72))
                    if ru > 0.0:
                        rad = int(14 + 44 * ru)
                        ra = int(235 * (1.0 - ru))
                        cx, cy = 304, 110
                        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(255, 75, 90, ra), width=5)

            px0, py0 = 36 + slide_x + nudge, 74
            px1, py1 = 248 + slide_x + nudge, 146
            d.rounded_rectangle([px0, py0, px1, py1], radius=36, fill=(18, 22, 34, 238), outline=(255, 65, 80, 245), width=4)
            d.ellipse([px0 + 18, py0 + 18, px0 + 54, py0 + 54], fill=(255, 45, 65, 255))
            d.polygon([(px0 + 30, py0 + 27), (px0 + 46, py0 + 36), (px0 + 30, py0 + 45)], fill=(255, 255, 255, 255))
            d.text((px0 + 68, py0 + 16), "LIKE", font=f_like, fill=(255, 255, 255, 255))
            ax = px1 + 10
            d.polygon([(ax, 84), (ax + 42, 110), (ax, 136), (ax + 10, 110)], fill=(255, 255, 255, 250), outline=(255, 55, 75, 255))

            fade = 1.0
            if p < 0.09:
                fade = (p - 0.03) / 0.06
            elif p > 0.45:
                fade = max(0.0, (0.54 - p) / 0.09)
            _scale_alpha(im, fade).save(like_path, compress_level=1)
        else:
            blank_like.save(like_path, compress_level=1)

        # 2. SUBSCRIBE POPUP -> CLICK -> SUBSCRIBED + RINGING BELL (Second half of CTA beat)
        sub_path = os.path.join(sub_dir, f"f_{i:04d}.png")
        if p >= 0.42:
            im = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)

            in_u = min(1.0, (p - 0.42) / 0.12)
            dy = int(72 * ((1.0 - in_u) ** 3))

            clicked = p >= 0.68
            pressing = 0.65 <= p <= 0.72
            shrink = 6 if pressing else 0

            bx0, by0 = 115 + shrink, 38 + dy + shrink // 2
            bx1, by1 = 565 - shrink, 142 + dy - shrink // 2

            d.rounded_rectangle([bx0 + 4, by0 + 8, bx1 + 4, by1 + 8], radius=50, fill=(0, 0, 0, 130))

            if not clicked:
                d.rounded_rectangle([bx0, by0, bx1, by1], radius=50, fill=(235, 24, 34, 252), outline=(255, 255, 255, 215), width=3)
                txt = "SUBSCRIBE"
                tb = d.textbbox((0, 0), txt, font=f_sub)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                d.text(((bx0 + bx1 - tw) // 2, (by0 + by1 - th) // 2 - 6), txt, font=f_sub, fill=(255, 255, 255, 255))
            else:
                d.rounded_rectangle([bx0, by0, bx1, by1], radius=50, fill=(36, 40, 50, 250), outline=(235, 240, 250, 235), width=3)
                txt = "SUBSCRIBED"
                tb = d.textbbox((0, 0), txt, font=f_sub)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                d.text((bx0 + 44, (by0 + by1 - th) // 2 - 6), txt, font=f_sub, fill=(255, 255, 255, 255))

                bell_cx = bx1 - 66
                bell_cy = (by0 + by1) // 2
                wiggle = int(4 * math.sin((p - 0.68) * 55.0)) if p < 0.90 else 0
                bell_col = (255, 206, 56, 255)
                d.ellipse([bell_cx - 16 + wiggle, bell_cy - 22, bell_cx + 16 + wiggle, bell_cy + 10], fill=bell_col)
                d.rectangle([bell_cx - 18 + wiggle, bell_cy - 4, bell_cx + 18 + wiggle, bell_cy + 13], fill=bell_col)
                d.rounded_rectangle([bell_cx - 24 + wiggle, bell_cy + 10, bell_cx + 24 + wiggle, bell_cy + 18], radius=4, fill=bell_col)
                d.ellipse([bell_cx - 6, bell_cy + 17, bell_cx + 6, bell_cy + 27], fill=bell_col)
                if 0.70 <= p <= 0.94:
                    arc_a = int(245 * (1.0 - max(0.0, (p - 0.80) / 0.14)))
                    d.arc([bell_cx - 34, bell_cy - 26, bell_cx + 34, bell_cy + 26], start=145, end=215, fill=(255, 224, 110, arc_a), width=4)
                    d.arc([bell_cx - 34, bell_cy - 26, bell_cx + 34, bell_cy + 26], start=325, end=35, fill=(255, 224, 110, arc_a), width=4)

            if 0.66 <= p <= 0.82:
                ru = (p - 0.66) / 0.16
                rad = int(12 + 46 * ru)
                ra = int(240 * (1.0 - ru))
                cx, cy = 365, 92 + dy
                d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(255, 255, 255, ra), width=5)

            if 0.50 <= p <= 0.84:
                move_u = min(1.0, (p - 0.50) / 0.15)
                ease = 1.0 - ((1.0 - move_u) ** 3)
                cur_x = int(565 - 200 * ease)
                cur_y = int(175 - 83 * ease) + dy + (4 if pressing else 0)
                c_alpha = 255 if p < 0.76 else int(255 * max(0.0, (0.84 - p) / 0.08))
                _draw_cursor(d, cur_x, cur_y, alpha=c_alpha)

            fade = min(1.0, (p - 0.42) / 0.07)
            _scale_alpha(im, fade).save(sub_path, compress_level=1)
        else:
            blank_sub.save(sub_path, compress_level=1)

    return os.path.join(like_dir, "f_%04d.png"), os.path.join(sub_dir, "f_%04d.png"), cta_fps


def _write_cta_sfx_wavs(work_dir):
    sr = 44100
    like_wav = os.path.join(work_dir, "sfx_like.wav")
    sub_wav = os.path.join(work_dir, "sfx_sub.wav")

    n1 = int(sr * 0.12)
    frames1 = bytearray()
    for i in range(n1):
        t = i / float(sr)
        env = math.exp(-t * 34.0) * min(1.0, t / 0.004)
        freq = 520.0 + 420.0 * math.exp(-t * 45.0)
        val = int(max(-32767, min(32767, 15000 * env * math.sin(2.0 * math.pi * freq * t))))
        frames1.extend(struct.pack("<h", val))
    with wave.open(like_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames1))

    n2 = int(sr * 0.50)
    frames2 = bytearray()
    for i in range(n2):
        t = i / float(sr)
        sig = 0.0
        if t < 0.05:
            sig += 0.55 * math.exp(-t * 65.0) * math.sin(2.0 * math.pi * 680.0 * t)
        if t >= 0.03:
            dt1 = t - 0.03
            sig += 0.45 * math.exp(-dt1 * 9.5) * math.sin(2.0 * math.pi * 1046.5 * dt1)
        if t >= 0.12:
            dt2 = t - 0.12
            sig += 0.50 * math.exp(-dt2 * 8.0) * math.sin(2.0 * math.pi * 1318.5 * dt2)
        val = int(max(-32767, min(32767, 13000 * sig)))
        frames2.extend(struct.pack("<h", val))
    with wave.open(sub_wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames2))

    return like_wav, sub_wav


def _motion_expr(motion, nf):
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
    last_idx = len(beats) - 1

    if beats:
        beats[-1]["visual_mode"] = "ai_scene"

    min_ai = min(5, max(2, math.ceil(len(beats) * 0.40)))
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
    vault_ctx = _load_gcs_vault()
    explicit_body_ai = sum(
        1 for i, b in enumerate(beats)
        if 0 < i < last_idx and (b.get("visual_mode") or "").lower() == "ai_scene"
    )
    reserved_body = min(3, explicit_body_ai)
    spare_body = max(0, 3 - reserved_body)
    print(f"[VISUAL INIT] giphy={bool(GIPHY_API_KEY)} gcs_vault_clips={len(vault_ctx['blobs'])} explicit_body_ai={explicit_body_ai} reserved_body={reserved_body}", flush=True)
    state = {
        "vault": vault_ctx,
        "vault_clips_left": 5,
        "session_vault_used": set(),
        "apple_cache": {},
        "giphy_blocked": False,
        "auto_clips_left": 5,
        "vision_blocked": False,
        "cf_blocked": False,
        "hook_ai_left": 1,
        "body_ai_left": reserved_body,
        "spare_ai_left": spare_body,
        "outro_ai_left": 1,
        "last_idx": last_idx,
        "budget_lock": threading.Lock(),
        "fallback_entity": fallback_entity,
    }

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
        chunks = _split_caption_chunks(b["narration"])

        cap1 = os.path.join(work_dir, f"c_{idx}_1.png")
        _render_caption_png(chunks[0], cap1)
        inputs = ["-i", media_path, "-loop", "1", "-t", f"{dur:.3f}", "-i", cap1]
        nf = max(1, int(round(dur * FPS)))

        if is_video:
            fc = [f"[0:v]setpts=PTS-STARTPTS,fps={FPS},scale={VIDEO_W}:{VIDEO_H},setsar=1,format=rgba[base]"]
        else:
            fc = [f"[0:v]{_motion_expr(b.get('motion'), nf)},format=rgba[base]"]

        next_in = 2
        if len(chunks) == 2:
            cap2 = os.path.join(work_dir, f"c_{idx}_2.png")
            _render_caption_png(chunks[1], cap2)
            inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", cap2])
            ht = dur * (len(chunks[0].split()) / float(max(1, len(chunks[0].split()) + len(chunks[1].split()))))
            ht = max(dur * 0.35, min(dur * 0.65, ht))
            fc.append(f"[base][1:v]overlay=0:0:enable='lt(t,{ht:.3f})'[c1]")
            fc.append(f"[c1][2:v]overlay=0:0:enable='gte(t,{ht:.3f})'[c2]")
            curr = "c2"
            next_in = 3
        else:
            fc.append("[base][1:v]overlay=0:0[c1]")
            curr = "c1"

        # Add bottom gradient vignette + animated Like pointer + Subscribe->Subscribed popup on final CTA beat
        if idx == last_idx:
            scrim_png = os.path.join(work_dir, "cta_scrim.png")
            _render_cta_bottom_scrim(scrim_png)
            like_pat, sub_pat, cta_fps = _render_cta_overlays(work_dir, dur, cta_fps=20)
            inputs.extend([
                "-loop", "1", "-t", f"{dur:.3f}", "-i", scrim_png,
                "-framerate", str(cta_fps), "-i", like_pat,
                "-framerate", str(cta_fps), "-i", sub_pat,
            ])
            fc.append(f"[{curr}][{next_in}:v]overlay=0:0[cs]")
            fc.append(f"[cs][{next_in + 1}:v]overlay=590:930:eof_action=pass[ct1]")
            fc.append(f"[ct1][{next_in + 2}:v]overlay=200:1310:eof_action=pass[ct2]")
            curr = "ct2"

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

    sfx_ok = False
    try:
        like_wav, sub_wav = _write_cta_sfx_wavs(work_dir)
        cta_start = sum(beat_durs[:-1]) if len(beat_durs) > 1 else 0.0
        last_dur = beat_durs[-1] if beat_durs else 3.0
        like_ms = max(0, int(round((cta_start + last_dur * 0.24) * 1000)))
        sub_ms = max(0, int(round((cta_start + last_dur * 0.67) * 1000)))
        afc = (
            f"[2:a]aformat=channel_layouts=stereo,volume=0.28,adelay={like_ms}|{like_ms}[s1];"
            f"[3:a]aformat=channel_layouts=stereo,volume=0.26,adelay={sub_ms}|{sub_ms}[s2];"
            f"[1:a][s1][s2]amix=inputs=3:duration=first:dropout_transition=0:normalize=0[aout]"
        )
        subprocess.run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt,
            "-i", mixed_m4a, "-i", like_wav, "-i", sub_wav,
            "-filter_complex", afc, "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", final_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sfx_ok = True
    except Exception as e:
        print(f"[CTA SFX FALLBACK] Using original audio track: {e}", flush=True)

    if not sfx_ok:
        subprocess.run([
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt, "-i", mixed_m4a,
            "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "copy", "-movflags", "+faststart", final_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    print(f"[TIMING] total_video_compose={time.time() - t0:.1f}s | cta_sfx={sfx_ok}", flush=True)
    return visual_report, real_pct, ai_pct, newly_used_media
