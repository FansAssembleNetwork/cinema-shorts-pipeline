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
    "doom", "", "wanda", "maximoff", "scarlet", "witch", "loki", "tony", "stark",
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


_VISION_CALL_LOCK = threading.Lock()


def _gemini_vision_rest(parts, state):
    if state.get("vision_blocked") or not GEMINI_API_KEY:
        return None
    with _VISION_CALL_LOCK:
        if state.get("vision_blocked"):
            return None
        hard_err_models = 0
        for v_model in ("gemini-3.5-flash-lite", "gemini-3.8-flash"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{v_model}:generateContent"
            for attempt in range(2):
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
                        cands = r.json().get("candidates") or []
                        if not cands:
                            print(f"[VISION WARN] {v_model}: empty candidates (safety/filter)", flush=True)
                            break
                        raw_text = ((cands[0].get("content") or {}).get("parts") or [{}])[0].get("text", "")
                        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.IGNORECASE).strip()
                        try:
                            parsed = json.loads(clean)
                        except Exception:
                            m = re.search(r"\{[^{}]*\}", clean, flags=re.DOTALL)
                            parsed = json.loads(m.group(0)) if m else None
                        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                            parsed = parsed[0]
                        if isinstance(parsed, dict):
                            state["vision_fail_streak"] = 0
                            time.sleep(0.45)
                            return parsed
                        print(f"[VISION WARN] {v_model}: non-dict response '{clean[:80]}'", flush=True)
                        break
                    print(f"[VISION HTTP {r.status_code}] {v_model} (try {attempt+1}): {(r.text or '')[:120]}", flush=True)
                    if r.status_code in (429, 500, 503, 504):
                        if attempt == 0:
                            time.sleep(1.8)
                            continue
                        hard_err_models += 1
                    break
                except Exception as e:
                    print(f"[VISION EXC] {v_model}: {e}", flush=True)
                    hard_err_models += 1
                    break
        if hard_err_models >= 2:
            streak = state.get("vision_fail_streak", 0) + 1
            state["vision_fail_streak"] = streak
            if streak >= 4:
                state["vision_blocked"] = True
                print("[VISION CIRCUIT OPEN] Vision models unavailable; skipping Vision for remaining beats.", flush=True)
        return None


def _estimate_focus_x_pillow(im):
    """Pure-Pillow horizontal saliency fallback: picks the sharpest upper-frame column so faces stay centered."""
    from PIL import ImageFilter
    try:
        w, h = im.size
        if w <= h * 1.1:
            return 0.5
        small = im.resize((240, max(90, int(240 * h / w))), Image.Resampling.BILINEAR)
        # Focus on upper 68% where faces/heads appear in theatrical shots
        upper = small.crop((0, int(small.height * 0.06), small.width, int(small.height * 0.72)))
        edges = upper.convert("L").filter(ImageFilter.FIND_EDGES)
        ew, eh = edges.size
        win_w = max(24, int(ew * 0.34))
        best_fx, best_score = 0.5, -1.0
        for fx in (0.28, 0.39, 0.50, 0.61, 0.72):
            cx = int(ew * fx)
            x0 = max(0, min(ew - win_w, cx - win_w // 2))
            patch = edges.crop((x0, 0, x0 + win_w, eh))
            px = list(patch.getdata())
            # Slight natural center preference (0.94..1.0) to avoid latching onto edge signage
            center_bias = 1.0 - abs(fx - 0.5) * 0.22
            sc = (sum(px) / max(1, len(px))) * center_bias
            if sc > best_score:
                best_score = sc
                best_fx = fx
        return best_fx
    except Exception:
        return 0.5


def _frame_image_9x16(img_bytes, out_jpg, focus_x=None, focus_y=0.34, *args, **kwargs):
    """Full-bleed 9:16 smart crop centered on Vision's (focus_x, focus_y) face/subject coordinates (never slices faces)."""
    from io import BytesIO
    from PIL import Image, ImageEnhance, ImageOps

    try:
        im = Image.open(BytesIO(img_bytes)).convert("RGB")
        min_w = int(kwargs.get("min_w", 640))
        min_h = int(kwargs.get("min_h", 360))
        if im.width < min_w or im.height < min_h:
            return False
        fx = _estimate_focus_x_pillow(im) if focus_x is None else max(0.08, min(0.92, float(focus_x)))
        fy = max(0.16, min(0.58, float(focus_y if focus_y is not None else 0.34)))
        target_ratio = VIDEO_W / float(VIDEO_H)
        src_ratio = im.width / float(im.height)
        if src_ratio > target_ratio:
            crop_h = im.height
            crop_w = min(im.width, max(1, int(round(crop_h * target_ratio))))
            x0 = int(round(max(0, min(im.width - crop_w, fx * im.width - crop_w / 2.0))))
            y0 = 0
        else:
            crop_w = im.width
            crop_h = min(im.height, max(1, int(round(crop_w / target_ratio))))
            x0 = 0
            y0 = int(round(max(0, min(im.height - crop_h, fy * im.height - crop_h / 2.0))))
        framed = im.crop((x0, y0, x0 + crop_w, y0 + crop_h)).resize((VIDEO_W, VIDEO_H), Image.Resampling.LANCZOS)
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
    # ==================== MARVEL / MCU / MULTIVERSE ====================
    (
        ("doctor doom", "victor von doom", "doom's", "dr doom", "dr. doom"),
        "dramatic tight close-up of Doctor Doom's brushed gunmetal-titanium Latverian steel faceplate mask with riveted brow seams and shadowed eye slits framed inside a heavy dark forest-green woven wool hood pinned with twin silver clasps, glowing emerald arcane sparks reflecting off hammered steel gauntlets",
    ),
    (
        ("clea",),
        "dramatic over-the-shoulder cinematic shot from behind of MCU Clea with long flowing platinum-silver hair and sleek textured metallic deep-purple tactical suit, gripping a radiant violet crystal blade opening a jagged glowing amethyst dimensional rift in a rain-slicked New York night street",
    ),
    (
        ("doctor strange", "stephen strange", "strange"),
        "macro cinematic close-up of weathered brass Eye of Agamotto amulet glowing emerald over embroidered crimson Cloak of Levitation high collar with spinning golden-orange Eldritch mandala sparks",
    ),
    (
        ("scarlet witch", "wanda maximoff", "wanda"),
        "dramatic over-the-shoulder cinematic shot of glowing ruby-red chaos magic wisps swirling across dark crimson textured battle fabric inside a misty shadowed sanctuary",
    ),
    (
        ("miles morales", "brooklyn spider-man"),
        "extreme macro close-up of matte black Spider-Man tactical fabric with spray-painted crimson chest emblem and crackling blue-orange bio-electric venom sparks in rain-lit Brooklyn night",
    ),
    (
        ("spider-man 2099", "miguel o'hara", "miguel ohara"),
        "tight cinematic close-up of futuristic dark-cobalt holographic Spider-Man 2099 mask with glowing jagged crimson spider emblem and translucent laser web cape inside a neon multiverse HQ",
    ),
    (
        ("spider-gwen", "gwen stacy", "ghost-spider"),
        "tight cinematic close-up of crisp white hooded tactical suit with magenta-and-teal web lining and expressive sleek mask lenses against vibrant painterly skyline bokeh",
    ),
    (
        ("black suit spider-man", "symbiote spider-man"),
        "extreme macro close-up of glossy pitch-black living alien symbiote suit with raised pearlescent white chest spider emblem and liquid organic tendrils flexing in dark rainlight",
    ),
    (
        ("spider-man", "spiderman", "peter parker"),
        "extreme macro close-up of textured red-and-navy woven Spider-Man suit fabric with raised black webbing and gleaming white mechanical eye lens catching wet neon city reflections, shallow f/1.4 bokeh",
    ),
    (
        ("knull", "king in black"),
        "monumental dark-fantasy cinematic shot from behind of Knull, a tall pale cosmic symbiote god in obsidian spiked armor with long flowing silver-white hair gripping a blazing crimson-black Necrosword inside a spiral abyss of living black tendrils",
    ),
    (
        ("carnage", "cletus kasady"),
        "extreme macro close-up of glossy wet blood-crimson and pitch-black braided liquid alien symbiote tendrils coiling with razor-like organic sheen in moody neon shadow",
    ),
    (
        ("venom", "symbiote", "eddie brock"),
        "extreme macro close-up of glossy pitch-black liquid alien symbiote tendrils with wet specular highlights creeping across woven fabric or pulsing inside a dark glowing laboratory glass containment vial, dramatic rim light, shallow f/1.4 bokeh",
    ),
    (
        ("iron man", "tony stark", "mark 85", "ironman"),
        "extreme macro close-up of battle-scuffed crimson-and-gold titanium Iron Man helmet faceplate with glowing cyan arc reactor light reflecting off rain-beaded metallic armor seams",
    ),
    (
        ("captain america", "steve rogers", "sam wilson"),
        "macro cinematic close-up of scratched metallic red-white-and-blue Vibranium circular shield with silver star emblem catching golden dust motes and stormy battlefield embers",
    ),
    (
        ("thor", "odinson", "mjolnir", "stormbreaker"),
        "macro cinematic close-up of ancient Uru hammer Mjolnir and Stormbreaker axe crackling with blinding electric-blue Norse lightning across weathered Asgardian iron and dark storm clouds",
    ),
    (
        ("red hulk", "thaddeus ross"),
        "monumental low-angle close-up of colossal glowing crimson-skinned Red Hulk fist radiating intense orange thermal heat waves and rising embers over shattered concrete",
    ),
    (
        ("hulk", "bruce banner"),
        "monumental low-angle close-up of massive textured emerald-green Hulk clenched fist slamming down with glowing gamma energy cracks splitting asphalt in storm dust",
    ),
    (
        ("loki", "god of stories", "sylvie"),
        "dramatic close-up of textured dark-emerald woven wool coat sleeves and glowing golden-green multiverse timeline threads weaving between hands against deep cosmic darkness",
    ),
    (
        ("thanos", "infinity gauntlet"),
        "extreme macro close-up of battle-scarred golden Infinity Gauntlet embedded with six radiant glowing Infinity Stones casting prismatic light across smoky ruined Titan sky",
    ),
    (
        ("galactus",),
        "monumental colossal scale low-angle cosmic shot of Galactus, a planet-sized armored celestial titan wearing an iconic towering twin-pillar metallic violet-and-steel helm blotting out glowing nebulae and swirling planetary rings in deep space",
    ),
    (
        ("silver surfer", "shalla-bal", "norrin radd"),
        "sleek reflective liquid-chrome cosmic figure gliding on a gleaming mirror-silver surfboard carving blinding cosmic trails across swirling deep-space nebulae and blazing starlight",
    ),
    (
        ("reed richards", "mister fantastic", "mr fantastic"),
        "tight cinematic retro-futuristic close-up of textured sky-blue and white ribbed Fantastic Four uniform collar with circular 4 emblem beside glowing 1960s holographic multiverse blueprints",
    ),
    (
        ("sue storm", "invisible woman"),
        "macro cinematic shot of shimmering translucent refractive hexagonal force-field energy rippling through floating dust particles in a futuristic Baxter Building lab",
    ),
    (
        ("johnny storm", "human torch"),
        "dramatic cinematic shot of a blazing incandescent plasma flame silhouette ascending vertically into a twilight city sky trailing swirling orange embers and heat distortion",
    ),
    (
        ("ben grimm", "the thing", "ever-lovin"),
        "extreme macro close-up of craggy interlocking burnt-orange rocky stone plates and massive pebbled crag-stone fist cracking asphalt under dramatic rim light",
    ),
    (
        ("franklin richards",),
        "awe-inspiring macro cosmic shot of tiny swirling miniature galaxies and sparkling golden starlight orbiting peacefully inside a dark shadowed room bathed in celestial glow",
    ),
    (
        ("black panther", "t'challa", "shuri", "wakanda"),
        "extreme macro close-up of matte obsidian Vibranium Black Panther kinetic-weave mask and silver claw necklace pulsing with glowing royal-violet energy veins in Wakandan twilight",
    ),
    (
        ("sentry", "the void", "robert reynolds"),
        "dramatic backlit cinematic silhouette hovering midair inside a blinding golden-sun corona bleeding outward into pitch-black abyssal shadow tendrils over a darkened skyscraper skyline",
    ),
    (
        ("daredevil", "matt murdock"),
        "tight neo-noir close-up of battle-scuffed matte dark-crimson armored Daredevil helmet cowl with subtle brow ridges glistening in pouring Hell's Kitchen rain under neon red streetlight glow",
    ),
    (
        ("punisher", "frank castle"),
        "gritty macro close-up of worn matte-black Kevlar tactical vest painted with a distressed weathered white skull emblem catching cold alley streetlight rain",
    ),
    (
        ("kingpin", "wilson fisk"),
        "dramatic backlit low-angle shot from behind of an imposing broad-shouldered figure in a crisp tailored white suit jacket gazing out a rain-streaked Manhattan penthouse window",
    ),
    (
        ("moon knight", "khonshu", "marc spector"),
        "dramatic tight close-up of ancient wrapped linen bandages forming a stark white hooded Moon Knight mask with glowing crescent eyes beneath a massive full moon over Egyptian stone",
    ),
    (
        ("ghost rider", "johnny blaze", "robbie reyes"),
        "dramatic macro close-up of glowing molten hellfire flames engulfing weathered black leather jacket chains and scorched chrome motorcycle handlebars on a wet midnight highway",
    ),
    (
        ("mephisto",),
        "moody gothic close-up of an antique crimson velvet throne room illuminated by flickering hellfire candlelight and smoldering arcane contract parchment floating in dark smoke",
    ),
    (
        ("kang", "kang the conqueror", "he who remains"),
        "tight sci-fi close-up of glowing sapphire holographic faceplate visor over brushed metallic violet-and-emerald futuristic chronal armor inside a swirling golden timeline citadel",
    ),
    (
        ("beyonder", "battleworld"),
        "monumental cosmic aerial shot of Battleworld, a fractured patchwork planet forged from glowing colliding earth continents held together by blinding white cosmic energy seams in deep space",
    ),
    (
        ("shang-chi", "ten rings"),
        "extreme macro close-up of ten ancient engraved mystical iron-and-gold arm rings levitating in midair radiating luminous azure-and-amber dragon energy arcs",
    ),
    (
        ("ant-man", "scott lang", "quantum realm"),
        "macro close-up of weathered brushed-steel and crimson Pym-tech helmet visor reflecting luminous swirling subatomic Quantum Realm nebulae",
    ),
    (
        ("ultron", "white vision"),
        "extreme macro close-up of sleek articulated brushed titanium cybernetic jaw and glowing crimson or luminous pale-cyan optical circuits humming inside a dark server chamber",
    ),
    (
        ("rocket raccoon", "groot", "guardians of the galaxy"),
        "cinematic close-up of intricate braided living tree-bark armor twigs sprouting tiny glowing yellow bioluminescent spores inside a weathered metallic starship cockpit",
    ),
    # ==================== X-MEN & MUTANTS ====================
    (
        ("deadpool", "wade wilson"),
        "tight close-up of scuffed matte crimson-and-black paneled Deadpool tactical mask and shoulder fabric with fine weave texture, dusty golden-hour desert backlight and shallow bokeh",
    ),
    (
        ("wolverine", "logan", "x-23", "laura kinney"),
        "dramatic macro close-up of weathered yellow-and-navy tactical gauntlet and three gleaming silver adamantium claws reflecting cold metallic rim light through misty smoke",
    ),
    (
        ("magneto", "erik lehnsherr"),
        "dramatic tight close-up of iconic brushed burgundy-and-gunmetal Magneto telepathy-proof steel helmet hovering amidst levitating twisted steel girders and glowing electromagnetic sparks",
    ),
    (
        ("professor x", "charles xavier", "cerebro"),
        "atmospheric wide-to-tight cinematic shot inside the spherical dark metallic Cerebro chamber illuminated by glowing cerulean psychic light grid and gleaming silver telemetry helmet",
    ),
    (
        ("cyclops", "scott summers"),
        "dramatic tight close-up of sleek ruby-quartz metallic X-Men visor glowing intensely with a blazing scarlet optic beam illuminating rain and floating dust motes",
    ),
    (
        ("dark phoenix", "jean grey", "phoenix force"),
        "awe-inspiring cosmic silhouette engulfed in colossal swirling golden-orange fiery solar Phoenix wings erupting across starry deep-space dust",
    ),
    (
        ("gambit", "remy lebeau"),
        "extreme macro close-up of gloved fingertips gripping a weathered playing card supercharged with crackling hot-magenta kinetic plasma sparks beneath a dark leather trench coat",
    ),
    (
        ("nightcrawler", "kurt wagner"),
        "dramatic moody atmospheric shot of swirling indigo-black brimstone teleportation smoke cloud bursting with tiny crimson embers inside a gothic cathedral hallway",
    ),
    (
        ("ororo munroe", "x-men storm", "mutant storm"),
        "monumental dramatic shot from behind of flowing white hair billowing beneath towering dark thunderheads split by blinding white arcs of atmospheric lightning",
    ),
    (
        ("apocalypse", "en sabah nur", "sentinel"),
        "monumental low-angle shot of a colossal towering metallic violet-and-steel Sentinel robot glowing with intense palm plasma thrusters looming over smoky ruined city streets",
    ),
    # ==================== DCU / BATMAN / SUPERMAN / JUSTICE LEAGUE ====================
    (
        ("batman", "bruce wayne", "gotham", "batmobile"),
        "tight neo-noir close-up of rain-beaded matte dark-charcoal armored batsuit cowl and stitched leather collar illuminated by warm sodium-amber Gotham street reflections in pouring rain",
    ),
    (
        ("superman", "clark kent", "man of tomorrow", "supergirl", "kara zor-el"),
        "macro close-up of textured royal-blue Kryptonian suit fabric and embossed crimson-and-gold shield crest catching warm golden sunrise rim light against blurred Metropolis glass towers",
    ),
    (
        ("krypto",),
        "cinematic low-angle shot of a heroic scruffy white dog wearing a fluttering weathered crimson Kryptonian cape standing on gleaming crystalline Fortress of Solitude ice at sunrise",
    ),
    (
        ("lex luthor", "lexcorp"),
        "sleek dramatic macro close-up of a glowing translucent emerald Kryptonite crystal shard held inside a high-tech brushed titanium containment chamber overlooking Metropolis at night",
    ),
    (
        ("joker", "arthur fleck", "harley quinn"),
        "moody neo-noir macro close-up of a rain-soaked weathered playing card pinned to a wet brick Gotham alley wall under flickering green-and-magenta neon reflections",
    ),
    (
        ("wonder woman", "diana prince", "themyscira"),
        "macro cinematic close-up of battle-scarred golden Lasso of Truth glowing with warm celestial light beside brushed bronze Amazonian gauntlets and engraved shield",
    ),
    (
        ("green lantern", "hal jordan", "john stewart", "lanterns"),
        "extreme macro close-up of an intricate emerald-green cosmic power ring and glowing metallic lantern battery casting radiant jade energy constructs across dark cosmic space",
    ),
    (
        ("the flash", "barry allen", "wally west", "speed force"),
        "dynamic motion-blurred cinematic macro shot of crimson armored runner boots crackling with blistering golden Speed Force lightning arcs down a rain-slicked midnight highway",
    ),
    (
        ("darkseid", "apokolips", "anti-life"),
        "monumental low-angle cosmic shot of Darkseid, a colossal craggy obsidian-armored stone tyrant standing before fiery lava firepits of Apokolips with twin blazing crimson Omega eyes",
    ),
    (
        ("brainiac",),
        "eerie high-tech sci-fi close-up of a glowing emerald-lit metallic skull-shaped alien dreadnought ship projecting luminous green tractor beams over a miniaturized bottled glass city",
    ),
    (
        ("lobo",),
        "gritty cosmic macro close-up of heavy spiked metal space-bike exhaust pipes blasting neon-blue plasma flames through a gritty asteroid belt",
    ),
    (
        ("clayface", "riddler", "court of owls"),
        "moody gothic noir close-up of an antique porcelain white owl mask resting on dark mahogany beside flickering candlelight in a rain-drenched Gotham manor",
    ),
    # ==================== MONSTERVERSE (GODZILLA x KONG / MONARCH) ====================
    (
        ("spacegodzilla", "space godzilla", "crystalline titan", "cosmic titan"),
        "colossal live-action MonsterVerse SpaceGodzilla, a gigantic hunched reptilian dinosaur kaiju with heavy blunt crocodilian snout, wide roaring fanged reptile jaws, fierce glowing amber lizard eyes, small flat golden crystal brow crest, thick armored dark-indigo reptile scales, two enormous jagged translucent white-and-cyan crystal monolith spires erupting vertically from its scaly reptilian shoulders, rows of glowing white-violet crystal dorsal fins running down its hunched dinosaur spine and thick lizard tail, towering through storm clouds over ruined city buildings",
    ),
    (
        ("mechagodzilla", "mecha godzilla"),
        "monumental low-angle shot of colossal matte-titanium armored Mechagodzilla, a gigantic mechanical robotic dinosaur titan with glowing crimson visor optics and glowing red photon dorsal vents roaring through rain and neon city smoke",
    ),
    (
        ("destoroyah",),
        "colossal live-action demonic crimson-plated crustacean kaiju titan with jagged obsidian exoskeleton wings, glowing golden micro-oxygen chest core, and volcanic smoke rising from a burning metropolis",
    ),
    (
        ("king ghidorah", "ghidorah"),
        "monumental low-angle shot of colossal three-headed golden-scaled winged dragon kaiju King Ghidorah spreading gigantic storm-blocking wings amidst crackling golden tropical hurricane lightning",
    ),
    (
        ("mothra",),
        "awe-inspiring luminous shot of colossal ethereal Mothra spreading gigantic bioluminescent emerald-and-gold patterned wings shining like heavenly sunbeams through dark storm clouds",
    ),
    (
        ("shimo",),
        "colossal live-action four-legged pale pearlescent-white crystalline reptile titan with shimmering frost-blue dorsal ice crystals breathing freezing glacial mist inside Hollow Earth",
    ),
    (
        ("godzilla",),
        "colossal live-action MonsterVerse Godzilla, a gigantic hunched reptilian dinosaur kaiju with heavy blunt crocodilian snout, roaring reptile jaws, thick craggy dark-charcoal armored lizard hide, towering jagged coral-like dorsal plates running down its hunched dinosaur back pulsing with intense neon-blue atomic bioluminescence, massive reptile tail, emerging through storm rain and mist",
    ),
    (
        ("kong", "skar king", "suko"),
        "colossal live-action MonsterVerse Kong, a gigantic prehistoric mountain gorilla kaiju with weathered silver-streaked dark brown fur, broad battle-scarred gorilla chest, fierce amber ape eyes, gripping a glowing atomic dorsal-plate battle axe in misty Hollow Earth jungle",
    ),
    # ==================== DUNE (PART THREE / MESSIAH) ====================
    (
        ("sandworm", "shai-hulud"),
        "monumental low-angle shot of a colossal Dune sandworm breaching from golden Arrakis desert dunes, vast circular maw of thousands of translucent crystalline teeth emerging from a towering wall of sunlit ochre dust",
    ),
    (
        ("paul atreides", "muad'dib", "fremen", "chani", "stilgar", "alia atreides", "duncan idaho", "bene gesserit"),
        "dramatic atmospheric over-the-shoulder shot of a cloaked Dune Fremen figure in matte-charcoal weathered stillsuit hood gazing out across endless windblown golden Arrakis dunes and a monolithic brutalist citadel at twilight",
    ),
    (
        ("harkonnen", "feyd-rautha", "baron harkonnen", "giedi prime"),
        "stark monochrome high-contrast brutalist cinema frame of a colossal obsidian Harkonnen ornithopter hovering beneath an eclipsed black sun over Giedi Prime arena",
    ),
    # ==================== HARRY POTTER / WIZARDING WORLD ====================
    (
        ("voldemort", "tom riddle", "horcrux", "nagini"),
        "eerie macro dark-fantasy close-up of a weathered antique jeweled locket and cracked diary radiating swirling emerald-black smoky magic beside a coiled dark serpent in shadowed stone ruins",
    ),
    (
        ("dementor", "azkaban"),
        "chilling dark-fantasy shot of ragged shadowy cloaked Dementor wraith gliding silently through freezing white frost mist over a towering stormy stone castle bridge",
    ),
    (
        ("harry potter", "hermione", "ron weasley", "marauder", "hogwarts", "mirror of erised", "sorting hat"),
        "macro cinematic close-up of an antique carved wooden wand igniting warm golden sparks beside leather spellbooks and an ornate ancient gilded mirror inside a candlelit Scottish gothic stone corridor with drifting dust motes and f/1.4 bokeh",
    ),
    (
        ("dumbledore", "snape", "sirius black", "draco malfoy", "ravenclaw", "slytherin", "gryffindor", "hufflepuff"),
        "atmospheric wide-to-tight cinematic shot of a towering candlelit gothic Scottish castle Great Hall with floating warm candles, ancient stone arches, and cold stormy moonlight streaming through tall stained glass",
    ),
    # ==================== STAR WARS ====================
    (
        ("darth vader", "anakin skywalker"),
        "dramatic tight close-up of glossy scarred obsidian Darth Vader helmet mask catching vivid crimson plasma lightsaber reflections through dense white starship corridor steam",
    ),
    (
        ("darth maul", "darth sidious", "palpatine", "kylo ren", "sith"),
        "dramatic moody close-up of a jagged crackling crimson crossguard or double-bladed lightsaber blade illuminating a dark hooded silhouette inside a smoky obsidian Sith temple",
    ),
    (
        ("mandalorian", "din djarin", "boba fett", "grogu"),
        "tight cinematic close-up of gleaming forged silver Beskar Mandalorian T-visor helmet reflecting warm desert campfire glow with tiny hovering metallic pod beside it",
    ),
    (
        ("thrawn", "ahsoka", "baylan skoll", "luke skywalker", "obi-wan", "yoda", "rey skywalker", "star wars", "jedi", "starfighter"),
        "tight cinematic close-up of a weathered metallic lightsaber hilt igniting a glowing azure or twin white plasma blade casting crisp light across a smoky industrial starship bridge overlooking starry hyperspace",
    ),
    # ==================== WESTEROS / HOUSE OF THE DRAGON / GOT ====================
    (
        ("night king", "white walker"),
        "chilling close-up of crystalline ice-blue forged blade glistening amidst swirling blizzard snow and glowing sapphire frost eyes in dark northern winter night",
    ),
    (
        ("vhagar", "caraxes", "syrax", "balerion", "drogon", "sunfyre", "vermithor", "targaryen", "daemon", "rhaenyra", "aemond", "dragon"),
        "monumental cinematic close-up of a colossal scaly dark-crimson and bronze medieval dragon with glowing amber reptile eyes and curling furnace smoke emerging above a torchlit gothic stone keep in storm mist",
    ),
    (
        ("dunk and egg", "ser duncan", "westeros", "iron throne"),
        "atmospheric prestige medieval cinema shot of the jagged forged-sword Iron Throne standing in a cavernous torchlit stone hall bathed in dusty shafts of morning sunlight",
    ),
    # ==================== LORD OF THE RINGS ====================
    (
        ("gollum", "smeagol", "one ring"),
        "extreme macro cinematic close-up of the gleaming golden One Ring resting on dark wet cavern stone with blazing fiery Elvish script glowing across its polished gold band",
    ),
    (
        ("sauron", "mordor", "nazgul", "witch-king", "balrog"),
        "monumental dark-fantasy shot of colossal jagged black obsidian armor and towering dark spire of Barad-dur crowned by a blazing molten-orange lidless Eye of Fire over smoky volcanic ash",
    ),
    (
        ("gandalf", "aragorn", "frodo", "legolas", "galadriel", "middle-earth", "lord of the rings"),
        "sweeping atmospheric cinema shot of a glowing weathered wooden wizard staff and forged Elven silver sword illuminated by ethereal blue glow inside ancient misty stone ruins of Middle-earth",
    ),
    # ==================== STRANGER THINGS ====================
    (
        ("vecna", "henry creel", "mind flayer", "demogorgon"),
        "eerie 1980s practical-effects horror shot of a colossal shadowy spider-like Mind Flayer silhouette towering behind crimson lightning clouds over wet tangled dark Upside Down vines and floating white ash spores",
    ),
    (
        ("upside down", "hawkins", "eleven", "stranger things", "hopper"),
        "atmospheric 1980s close-up of flickering glowing Christmas string lights, vintage grandfather clock chimes, floating white ash spores, and crimson storm lightning illuminating a dark suburban house at night",
    ),
    # ==================== AVATAR (PANDORA / FIRE AND ASH) ====================
    (
        ("varang", "ash people", "fire and ash"),
        "dramatic nocturnal Pandora scene of glowing molten-orange volcanic ash drifting across charred bioluminescent jungle vines and obsidian rock under twin alien moons",
    ),
    (
        ("jake sully", "neytiri", "eywa", "toruk", "pandora", "na'vi", "avatar"),
        "awe-inspiring lush bioluminescent Pandoran night rainforest with glowing neon-cyan floating Tree of Souls woodsprites drifting past towering misty Hallelujah floating mountains",
    ),
    # ==================== JUMANJI / JURASSIC / ALIEN / PREDATOR / SCI-FI ====================
    (
        ("jumanji", "bravestone", "ruby roundhouse"),
        "macro cinematic close-up of a weathered antique carved wooden Jumanji board game box and glowing emerald Jaguar jewel pulsing with mysterious jungle mist on an attic floor",
    ),
    (
        ("jurassic", "t-rex", "tyrannosaurus", "velociraptor", "spinosaurus", "mosasaurus", "dinosaur"),
        "monumental low-angle cinema shot of a massive scaly prehistoric Tyrannosaurus rex dinosaur head emerging from pouring tropical storm rain with water droplets beading on leathery hide and piercing amber reptile eye",
    ),
    (
        ("xenomorph", "alien romulus", "predator", "yautja"),
        "chilling dark sci-fi close-up of glossy wet biomechanical obsidian Xenomorph dome or glowing crimson triple-dot laser sight cutting through misty industrial spaceship steam",
    ),
    (
        ("jack sparrow", "davy jones", "black pearl", "pirates of the caribbean"),
        "atmospheric stormy nautical cinema shot of an ancient brass compass resting on rain-soaked weathered pirate ship timber beneath tattered black sails and green sea lightning",
    ),
    # ==================== MAJOR ANIMATED FRANCHISES (SHREK / ICE AGE / PIXAR / SONIC / MARIO) ====================
    (
        ("shrek", "donkey", "puss in boots", "far far away"),
        "rich cinematic fairy-tale scene of a mossy gnarled swamp treehouse glowing warmly at twilight with an antique storybook opening in golden magical sparkles",
    ),
    (
        ("scrat", "ice age", "boiling point", "manny", "ice age sid", "diego"),
        "dramatic cinematic prehistoric scene of a gleaming golden acorn wedged into a colossal cracking sapphire glacier wall erupting with glowing volcanic steam vents beneath aurora skies",
    ),
    (
        ("woody", "buzz lightyear", "toy story"),
        "warm nostalgic macro Pixar-style cinematic shot of a weathered stitched sheriff badge and scuffed green-and-white space ranger wing glowing softly in golden bedroom window sunbeams",
    ),
    (
        ("incredibles", "mr. incredible", "elastigirl", "jack-jack", "syndrome"),
        "sleek retro-futuristic mid-century cinematic close-up of a matte crimson super-suit fabric with iconic bold golden-black i crest reflecting glowing island volcano skyline",
    ),
    (
        ("elsa", "frozen", "arendelle", "olaf"),
        "breathtaking luminous cinematic shot of intricate spiraling crystalline ice magic fractals forming a towering translucent sapphire glacier castle under shimmering emerald Northern Lights",
    ),
    (
        ("miguel", "coco", "land of the dead"),
        "vibrant magical nocturnal cinema shot of a glowing golden marigold petal bridge stretching toward a towering lantern-lit Mexican afterlife city under deep indigo stars",
    ),
    (
        ("toothless", "hiccup", "how to train your dragon", "night fury"),
        "cinematic close-up of a sleek pitch-black scaled Night Fury dragon with luminous emerald-green eyes and glowing violet plasma breath sparks soaring through misty Viking sea stacks",
    ),
    (
        ("kung fu panda", "dragon warrior", "tai lung"),
        "atmospheric golden-hour cinematic shot of an ancient jade dragon scroll unfurling amidst drifting pink peach blossoms on a misty Chinese mountain temple courtyard",
    ),
    (
        ("sonic", "shadow the hedgehog", "knuckles", "tails", "chaos emerald"),
        "dynamic macro cinematic shot of a gleaming floating golden warp ring and glowing cyan-and-crimson Chaos Emeralds crackling with electric speed lightning over rain-slicked Tokyo asphalt",
    ),
    (
        ("super mario", "bowser", "luigi", "mushroom kingdom"),
        "vivid cinematic fantasy shot of a gleaming golden Super Star glowing brightly above mossy brick fortress battlements with volcanic embers rising in the distant twilight sky",
    ),
]


_WORLD_CINEMA_BIBLE = [
    (
        ("marvel", "mcu", "avengers", "doomsday", "secret wars", "doctor strange", "deadpool", "spider-man", "loki", "x-men", "clea", "venom", "fantastic four", "wakanda", "daredevil", "sentry", "galactus"),
        "IMAX 65mm anamorphic cinema still, f/1.4 ultra-shallow depth of field, rich tactile fabric and metal micro-textures, deep shadow falloff, crisp specular highlights, volumetric mist",
    ),
    (
        ("godzilla", "kong", "supernova", "monsterverse", "hollow earth", "titan", "spacegodzilla", "ghidorah", "mothra"),
        "Legendary Pictures IMAX 70mm monumental cinematography, storm rain droplets, glowing cyan-and-amber volumetric atmosphere, rich dark contrast",
    ),
    (
        ("dune", "arrakis", "atreides", "fremen", "water of life", "messiah", "harkonnen"),
        "Denis Villeneuve and Greig Fraser IMAX 65mm cinematography, muted desert ochre and slate-blue palette, fine 35mm film grain, brutalist scale",
    ),
    (
        ("harry potter", "hogwarts", "wizarding", "dumbledore", "ravenclaw", "voldemort", "slytherin", "azkaban"),
        "Warner Bros 35mm dark-fantasy cinematography, warm flickering candlelight gold against deep Scottish twilight blue, drifting dust motes, shallow bokeh",
    ),
    (
        ("batman", "gotham", "dc", "superman", "metropolis", "green lantern", "darkseid", "joker"),
        "Greig Fraser neo-noir anamorphic 35mm cinematography, rain-slicked specular reflections, deep shadow contrast with warm amber rim light",
    ),
    (
        ("house of the dragon", "game of thrones", "westeros", "targaryen", "dunk", "dragon", "night king"),
        "HBO prestige 35mm medieval cinematography, natural flickering firelight, gritty practical leather, hammered iron, and atmospheric smoke",
    ),
    (
        ("lord of the rings", "middle-earth", "mordor", "gollum", "sauron", "gandalf"),
        "New Zealand epic 35mm fantasy cinematography, sweeping misty valleys, warm torchlight against volcanic obsidian gloom, timeless rich film grain",
    ),
    (
        ("star wars", "starfighter", "mandalorian", "jedi", "sith", "darth vader", "ahsoka"),
        "ILM practical live-action sci-fi cinematography, lived-in scuffed metal textures, subtle anamorphic blue lens flare, smoky industrial haze",
    ),
    (
        ("stranger things", "hawkins", "upside down", "vecna", "mind flayer"),
        "1980s Kodak 35mm practical film cinematography, nocturnal fog, deep indigo shadows, glowing red lightning highlights",
    ),
    (
        ("avatar", "pandora", "eywa", "na'vi", "fire and ash"),
        "James Cameron 3D IMAX high-clarity cinematography, glowing bioluminescent flora, deep atmospheric twilight mist and rich cyan-gold contrast",
    ),
    (
        ("jumanji", "jurassic", "dinosaur", "t-rex"),
        "lush blockbuster 35mm adventure cinematography, misty emerald jungle canopy, dramatic golden sunbeams, tactile weathered wood and storm rain",
    ),
    (
        ("alien", "xenomorph", "predator", "pirates"),
        "high-contrast Ridley Scott anamorphic 35mm sci-fi/adventure cinematography, moody wet steam, dramatic backlight and deep shadow textures",
    ),
    (
        ("shrek", "ice age", "toy story", "incredibles", "frozen", "coco", "how to train your dragon", "kung fu panda", "sonic", "super mario"),
        "feature-film theatrical CGI lighting, rich subsurface scattering, atmospheric volumetric sunbeams, ultra-detailed micro-textures, shallow cinematic depth of field",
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


_MASKED_ICON_RE = re.compile(
    r"\b(doctor doom|victor von doom|dr\.?\s*doom|spider-?man|deadpool|batman|darth vader|mandalorian|iron man|kylo ren|stormtrooper)\b",
    flags=re.IGNORECASE,
)


def _enhance_cinematic_ai_prompt(prompt_text, state=None):
    """Build ultra-detailed, film-accurate single-frame 9:16 prompt using a 38-character positive-only live-action Visual Bible."""
    base = _sanitize_flux_prompt(prompt_text)
    # Strip real actor names so Cloudflare FLUX never trips celebrity likeness 400 flags
    base = re.sub(
        r"\b(robert downey jr\.?|robert downey junior|rdj|chris evans|benedict cumberbatch|tom holland|"
        r"hugh jackman|ryan reynolds|elizabeth olsen|scarlett johansson|chris hemsworth|mark ruffalo|"
        r"teyonah parris|lashana lynch|brie larson|kelsey grammer|lewis pullman|florence pugh|"
        r"pedro pascal|vanessa kirby|joseph quinn|ebon moss-bachrach|tom hiddleston|anthony mackie|"
        r"sebastian stan|patrick stewart|ian mckellen|james marsden|channing tatum|ryan gosling|"
        r"flynn gray|amy adams|matt smith|mia goth|timoth[eé]e chalamet|zendaya|robert pattinson|"
        r"david corenswet|daniel radcliffe|alan rickman|michael gambon|ralph fiennes)\b",
        "",
        base,
        flags=re.IGNORECASE,
    )
    # Strip negative clauses ("NO X", "without X") that FLUX misinterprets as positive visual tokens
    base = re.sub(r"\((?:strictly\s+)?no\b[^)]*\)", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\b(?:strictly\s+)?no\s+[a-z0-9\-\s]{2,28}(?=[,.;]|$)", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s+", " ", base).strip(" ,.-")
    beat_low = base.lower()
    world_low = f"{beat_low} {(state or {}).get('fallback_entity', '')}".lower()

    master_char_bible = (
        # --- MCU / AVENGERS: DOOMSDAY ---
        (("doctor doom", "victor von doom", "dr doom"),
         "Doctor Doom: imposing live-action Latverian sovereign wearing a sleek sculpted brushed-silver metallic faceplate molded smoothly to human facial contours with sharp angular brow ridges and deep recessed shadowed eye slits, heavy rough-woven dark forest-green hooded wool cloak fastened by twin tarnished brass circular clasps over dark charcoal gunmetal high-tech plated armor and armored gauntlets crackling with emerald-green arcane energy inside a stormy misty steel citadel"),
        (("monica rambeau", "photon"),
         "Monica Rambeau: heroic Black woman in her early 30s with voluminous natural dark coiled hair and determined expression, wearing a sleek fitted matte white-and-black paneled tactical space flight suit with subtle silver seam lines and faint white-blue cosmic energy shimmering along her fingertips"),
        (("maria rambeau", "binary"),
         "Maria Rambeau as Binary: heroic Black woman in her late 30s with neat dark braided hair and radiant glowing golden-white eyes, wearing a sleek structured white-and-deep-crimson armored superhero flight suit with metallic red shoulder pauldrons, crimson sash, and blazing golden solar aura illuminating her face"),
        (("sentry", "bob reynolds"),
         "Sentry (Bob Reynolds): athletic clean-shaven young man in his early 30s with bare unmasked human face, short tousled golden-blonde hair, intense glowing golden eyes, wearing a form-fitting matte-gold and dark-navy paneled superhero suit with a weathered navy fabric cape and brushed-gold S belt buckle radiating subtle warm golden light in overcast city haze"),
        (("the void", "void shadow", "shadow walls", "black room"),
         "The Void: eerie pitch-black ink-shadow human silhouette with two tiny incandescent white pinpoint eyes and curling dark smoke tendrils creeping across cracked urban concrete under cold desaturated Thunderbolts cinema lighting"),
        (("doctor strange", "stephen strange", "sorcerer supreme"),
         "Doctor Strange: rugged man in his 40s with neat dark goatee and silver-streaked temples, wearing layered dark-navy textured mystic sorcerer robes with stitched cloth sashes, billowing crimson Cloak of Levitation with sculpted high gold-trimmed collar, weathered bronze Eye of Agamotto medallion, and glowing golden-orange Eldritch mandala sparks orbiting his hands"),
        (("clea",),
         "Clea: fierce pale platinum-blonde woman in a sleek textured dark-violet and gunmetal paneled superhero battle suit with geometric silver-purple armor trim and flowing violet cape, gripping a glowing violet-white crystalline mystic blade slicing an electrified purple dimensional tear"),
        (("dormammu",),
         "Dormammu: colossal cosmic entity towering inside swirling violet-and-obsidian fractal space, immense face formed of shifting dark-purple cosmic energy ridges and burning incandescent violet eyes surrounded by floating geometric astral monoliths"),
        (("loki", "god of stories"),
         "Loki: lean pale man with windswept shoulder-length black hair and intense green eyes, wearing weathered dark-emerald woven linen and leather Asgardian robes with aged bronze clasps, gripping luminous emerald-gold braided timeline light strands in deep cosmic shadow"),
        (("scarlet witch", "wanda maximoff", "wanda"),
         "Scarlet Witch: pale woman with windswept auburn waves and glowing crimson eyes, wearing a weathered dark-crimson sculpted leather bodice and tattered burgundy wool coat with a forged dark-red metallic tiara crown, translucent crimson chaos magic wisps curling around her fingertips"),
        (("tony stark", "iron man"),
         "Iron Man: battle-scuffed dark-crimson and brushed-gold interlocking nanotech superhero armor with glowing cyan-white chest arc reactor, micro-scratched titanium seams, and drifting sparks on a smoky overcast battlefield"),
        (("nano gauntlet", "infinity stones", "infinity gauntlet"),
         "Nano Gauntlet: dramatic close-up of battle-scarred crimson-and-gold interlocking nanotech armor gauntlet embedded with six blindingly radiant faceted Infinity Stones across the knuckles, golden-violet energy lightning veining up the scratched forearm"),
        (("steve rogers", "captain america"),
         "Steve Rogers Captain America: athletic broad-shouldered man in weathered dark-navy tactical chainmail-textured star-spangled superhero suit with brown leather straps, battle-scratched circular vibranium red-silver-blue shield strapped to his arm"),
        (("sam wilson",),
         "Sam Wilson Captain America: heroic Black man in sleek dark-navy, silver, and red Vibranium flight suit with high-tech articulated metallic wing pack and brushed circular vibranium shield"),
        (("thor",),
         "Thor: muscular bearded Asgardian warrior with windswept shoulder-length blonde hair and crackling electric-blue lightning arcing from his eyes, wearing dark gunmetal etched scale armor, flowing crimson cape, gripping battle-worn Stormbreaker axe"),
        (("spider-man", "peter parker", "symbiote"),
         "Spider-Man: athletic young superhero in finely woven red-and-navy textured fabric suit with raised matte-black webbing and expressive white lenses, glossy black organic liquid symbiote tendrils creeping over his shoulder under wet night streetlights"),
        (("deadpool", "wade wilson"),
         "Deadpool: lean agile mercenary in scuffed matte red-and-black paneled tactical leather suit with fine black stitching, expressive white eye lenses, twin katana hilts strapped across his back"),
        (("wolverine", "logan"),
         "Wolverine: grizzled muscular man in his late 40s with messy spiky dark hair and thick mutton-chop sideburns, wearing a battle-worn matte yellow-and-navy paneled tactical X-Men suit with three gleaming brushed-adamantium claws extended from each fist"),
        (("hulk", "bruce banner"),
         "Hulk: towering hyper-muscular emerald-green gamma giant with realistic skin pores, veins, tangled dark hair, and torn charcoal trousers standing amid shattered concrete dust"),
        (("black panther", "shuri"),
         "Black Panther: agile warrior in sleek matte-black woven vibranium panther suit etched with subtle silver-gold geometric Wakandan patterns and faint violet kinetic energy highlights"),
        (("daredevil", "matt murdock"),
         "Daredevil: grim urban vigilante in scuffed dark-oxblood armored tactical suit with sculpted horned cowl over the upper face and wrapped boxing hand wraps under rain-slicked Hell's Kitchen neon"),
        # --- X-MEN ---
        (("hank mccoy", "beast"),
         "Dr. Hank McCoy (X-Men Beast): sturdy broad-shouldered stocky athletic blue-furred humanoid mutant scientist with refined human facial features and intelligent scholarly expression, prominent thin round wire-frame eyeglasses resting on his nose, neatly groomed cobalt-blue fur across his cheeks, brow, and hands, swept-back dark-blue hair and sideburns, wearing a buttoned white medical lab coat over a dark navy crew-neck shirt inside a sleek brushed-steel X-Mansion medical laboratory"),
        (("professor x", "charles xavier"),
         "Professor Charles Xavier: dignified bald older man in a tailored charcoal tweed suit seated in a sleek futuristic metallic hoverchair inside the curved silver steel Cerebro chamber"),
        (("magneto", "erik lehnsherr"),
         "Magneto: commanding silver-haired older mutant wearing a sculpted dark-burgundy and deep-plum armored suit with flowing crimson cape and sleek curved crimson metallic helmet, floating steel girders suspended behind him"),
        (("cyclops", "scott summers"),
         "Cyclops: athletic man in dark-navy and gold-piped tactical X-Men uniform wearing a sleek metallic ruby-quartz combat visor glowing with an intense crimson optic beam"),
        (("gambit", "remy lebeau"),
         "Gambit: lean charismatic mutant with messy brown hair in a worn brown leather duster trench coat over dark-magenta plated vest and metallic head-sock, gripping a kinetic glowing magenta playing card and brushed-steel bo staff"),
        (("storm", "ororo"),
         "Storm: regal Black woman with flowing billowing pure-white hair and luminous glowing white eyes, wearing a sleek dark-charcoal textured tactical cape-suit surrounded by crackling atmospheric thunderclouds and lightning"),
        # --- FANTASTIC FOUR ---
        (("reed richards", "mister fantastic"),
         "Reed Richards: thoughtful man in his 40s with neatly trimmed mustache and silver-templed dark hair, wearing a retro-futuristic ribbed sky-blue and white knit Fantastic Four uniform with circular blue-white 4 chest emblem"),
        (("sue storm", "invisible woman"),
         "Sue Storm: poised blonde woman in a retro-futuristic ribbed sky-blue and white Fantastic Four uniform projecting a shimmering translucent crystalline force-field barrier from her outstretched hands"),
        (("johnny storm", "human torch"),
         "Johnny Storm: athletic young blonde man in a scorched sky-blue and white Fantastic Four uniform wreathed in realistic roaring orange-gold plasma flames trailing embers into the night sky"),
        (("ben grimm", "the thing"),
         "Ben Grimm (The Thing): massive hulking rocky humanoid hero composed of realistically weathered interlocking terracotta-orange stone plates with expressive pale-blue eyes, wearing a blue-and-white Fantastic Four tunic"),
        # --- STAR WARS: STARFIGHTER & STAR WARS ---
        (("kade auberon", "starfighter", "rogue pilot"),
         "Kade Auberon: ruggedly handsome jaded rogue pilot in his early 40s with tousled sandy-blonde hair and stubble, wearing a weathered olive-and-tan distressed leather flight jacket with worn metal utility buckles inside a gritty, lived-in starfighter cockpit lit by warm amber instrument gauges and hyperspace starlight"),
        (("rone acroline",),
         "Rone Acroline: determined teenage boy in worn layered earth-toned galactic traveler tunic clutching a small mysterious glowing artifact inside a dusty industrial starport hangar"),
        (("darth vader", "vader"),
         "Darth Vader: towering obsidian-armored Sith Lord in gleaming black sculpted respirator helmet, ribbed leather body armor, blinking chest control box, heavy flowing black cape, gripping a blazing crimson lightsaber blade in misty dark Imperial corridors"),
        (("mandalorian", "din djarin", "grogu"),
         "The Mandalorian: lone armored bounty hunter in mirror-polished hammered beskar steel T-visor helmet, weathered brown cape, and bandolier walking through dusty Outer Rim canyon light alongside a tiny green wide-eared Force child in a tan robe"),
        # --- DUNE / MONSTERVERSE / DC / HARRY POTTER ---
        (("paul atreides",),
         "Paul Atreides: pale intense young man with tousled dark curls and vivid ice-blue spice eyes wearing a dusty matte-charcoal Fremen stillsuit with nose-tubes under harsh golden Arrakis desert sunlight"),
        (("chani",),
         "Chani: fierce young Fremen warrior woman with sun-kissed skin, windswept dark curls, and vivid blue-within-blue eyes wearing a sand-dusted charcoal Fremen stillsuit and desert headscarf"),
        (("sandworm", "shai-hulud"),
         "Shai-Hulud Sandworm: colossal eyeless circular-mawed desert worm lined with thousands of crystalline teeth erupting from golden Arrakis dunes, weathered tan segmented hide enveloped in towering airborne sand plumes"),
        (("spacegodzilla", "space godzilla", "cosmic titan"),
         "SpaceGodzilla: colossal 400-foot upright bipedal MonsterVerse kaiju with charcoal-obsidian armored crocodilian scales, twin towering jagged translucent amethyst-crystal spires erupting from both shoulders, glowing golden-orange crystal brow crest, massive muscular tail, filmed from low street level through torrential storm rain and burning skyscrapers"),
        (("godzilla",),
         "Godzilla: colossal 400-foot upright bipedal MonsterVerse kaiju with rough charcoal-black armored reptilian hide and jagged bioluminescent electric-blue dorsal fins glowing through dense storm fog and rain, low-angle ground camera with tiny distant helicopters"),
        (("kong",),
         "Kong: colossal 350-foot battle-scarred giant titan ape with weathered dark shaggy fur, deep intelligent eyes, and scarred brow standing amid misty Hollow Earth cliffs with tiny helicopters for scale"),
        (("batman", "bruce wayne"),
         "Batman: grim broad-shouldered vigilante in heavily textured charcoal-grey tactical armor, stitched matte-black leather cowl with pointed ears, heavy wet black cape standing on a rain-drenched Gothic rooftop under sodium streetlights"),
        (("superman", "clark kent"),
         "Superman: heroic clean-shaven man with neat dark hair and curl, wearing a bright textured royal-blue suit with bold crimson-and-gold diamond S emblem and flowing crimson cape backlit by golden daylight clouds"),
        (("dumbledore",),
         "Albus Dumbledore: wise elderly wizard with long flowing silver beard, half-moon spectacles, and richly embroidered midnight-blue and silver velvet robes gripping the carved Elder Wand inside a torch-lit stone cavern"),
        (("snape",),
         "Severus Snape: gaunt pale wizard with shoulder-length jet-black hair and dark piercing eyes wearing a high-collared flowing black wool frock coat inside a candlelit stone dungeon"),
        (("voldemort",),
         "Lord Voldemort: chilling gaunt hairless dark wizard with chalk-pale serpentine features, slit nostrils, and tattered flowing black robes raising a pale yew wand amid billowing emerald-black smoke"),
        (("harry potter",),
         "Harry Potter: determined young wizard with messy dark hair, round thin glasses, and faint lightning forehead scar wearing dark Hogwarts robes raising an illuminated wand in moody castle mist"),
        (("time heist", "quantum", "sacred timeline", "branching timeline"),
         "Quantum Timeline Rupture: luminous golden-blue braided quantum timeline filaments fracturing in dark cosmic space, intricate metallic quantum rings emitting refracted prismatic light and floating crystalline shards"),
        (("paradox", "tva", "time variance authority"),
         "TVA Control Room: sleek 1970s retro-futuristic wood-paneled Time Variance Authority command deck with warm amber-gold CRT timeline monitors, holographic golden branching timeline filaments, and moody tungsten lighting"),
        # --- EXPANDED UNIVERSE CHARACTER ANCHORS ---
        (("bene gesserit", "reverend mother", "lady jessica", "kwisatz haderach"),
         "Bene Gesserit Sisterhood: austere robed mystic women in draped matte-black monastic silk veils and heavy metallic head-chains standing inside a shadowed brutalist monolithic Arrakis sandstone hall lit by sparse shafts of desert dust"),
        (("leto ii", "leto 2", "god emperor of dune", "sandworm trout", "sandtrout"),
         "Leto II Atreides: solemn desert heir with piercing ice-blue spice eyes in a matte-charcoal Fremen stillsuit as pale leathery translucent organic sandtrout scales fuse across his forearms amid windswept golden Arrakis dunes"),
        (("stilgar", "fremen"),
         "Fremen Warriors: weathered desert fighters with vivid blue-in-blue spice eyes, sand-dusted charcoal Fremen stillsuits, nose-tubes, and tattered desert cloaks crouching along jagged Arrakis rock ridges"),
        (("harkonnen", "feyd-rautha", "baron harkonnen"),
         "House Harkonnen: chalk-pale bald imperial aristocrat in stark sculpted matte-black obsidian armor inside a cold monochrome brutalist Giedi Prime arena under harsh white-grey light"),
        (("vecna", "upside down", "hawkins", "stranger things", "demogorgon"),
         "Stranger Things Hawkins & Upside Down: atmospheric 1980s retro-cinema frame on 35mm grain showing shadowy ash-filled Upside Down tangled with wet obsidian vines, crackling crimson storm lightning, and eerie blue flashlight beams"),
        (("wednesday addams", "nevermore"),
         "Wednesday Addams: pale deadpan gothic teenage girl with twin braided jet-black pigtails wearing a tailored black-and-white striped Nevermore Academy blazer inside a misty Gothic stone courtyard"),
        (("sauron", "gandalf", "aragorn", "frodo", "mordor", "ring of power"),
         "Middle-earth Epic Fantasy: weathered medieval high-fantasy warriors and cloaked wizards amid misty jagged New Zealand peaks, forged ancient steel, and fiery volcanic ash under dramatic golden-hour clouds"),
        (("jake sully", "neytiri", "na'vi", "pandora"),
         "Pandora Na'vi: tall slender bioluminescent blue-skinned alien warriors with braided dark hair, glowing white facial freckles, and woven jungle harnesses perched on giant mossy rainforest branches at twilight"),
        (("luffy", "zoro", "straw hat", "grand line", "one piece"),
         "Grand Line Pirate Adventure: sun-drenched cinematic timber pirate galleon slicing through turquoise ocean spray, young captain in crimson vest and iconic yellow straw hat against towering sunlit clouds"),
        (("tanjiro", "nezuko", "muzan", "hashira", "demon slayer"),
         "Taisho-Era Demon Slayer: atmospheric moonlit Japanese cedar forest and timber shrine, swordsman in green-and-black checkered haori cloak gripping a razor-sharp katana wreathed in blazing amber-crimson fire arcs"),
        (("aang", "zuko", "katara", "airbender", "fire nation"),
         "Four Nations Elemental World: martial-arts fantasy temple inspired by East Asian architecture, young Air Nomad monk with glowing pale-blue arrow markings on his brow channeling swirling wind and elemental light"),
        (("daemon targaryen", "rhaenyra", "jon snow", "targaryen", "westeros", "dragonstone"),
         "Westeros Prestige Fantasy: weathered charcoal-stone castle cliffs over stormy seas, silver-haired Targaryen royal in heavy black-and-crimson fur-trimmed armor beneath a colossal scaled fire-breathing dragon"),
        (("miles morales", "gwen stacy", "spider-verse", "miguel o'hara"),
         "Spider-Verse Stylized Cinema: hyper-detailed graphic-novel 3D animation with crisp ink linework, halftone texture highlights, and agile black-and-red webbed Spider-Man swinging through neon-magenta and cyan Brooklyn skies"),
        (("sonic the hedgehog", "shadow the hedgehog", "knuckles", "miles tails"),
         "Sonic Live-Action Hybrid: sleek cobalt-blue anthropomorphic speedster hedgehog with vivid emerald eyes and red sneakers surrounded by crackling electric-blue kinetic lightning bolts on wet rain-slicked city asphalt"),
        (("toothless", "hiccup", "shrek", "puss in boots"),
         "DreamWorks Feature CGI: richly textured 3D cinematic fantasy frame with expressive sculpted lighting, dramatic coastal Nordic cliffs or emerald storybook forest, and detailed leather, scale, and foliage textures"),
        (("super mario", "luigi", "bowser", "zelda", "hyrule"),
         "Nintendo Feature Animation: vibrant hyper-detailed 3D animated fantasy kingdom with lush saturated colors, towering sunlit stone castles, gleaming gold accents, and dramatic volumetric skies"),
        (("minecraft", "creeper", "ender dragon", "overworld"),
         "Cinematic Voxel World: epic stylized blocky cubic landscapes with lush mossy oak blocks, glowing orange lava rivers, atmospheric volumetric sunbeams, and crisp tactile voxel textures"),
    )

    extra_env_bible = (
        (("dark dimension",),
         "Environment: surreal Marvel Dark Dimension packed with floating iridescent violet, magenta, and obsidian fractal crystal monoliths, inverted gravity shards, glowing cosmic dust nebulae and refracted violet light shafts"),
        (("incursion", "timeline collision", "multiverse collapse", "fractured reality", "cosmic rift", "violet portal", "purple portal", "secret wars"),
         "Environment: catastrophic sky-splitting multiversal incursion where fractured city skylines bleed upside-down into each other through torn blazing crimson-and-violet dimensional shockwaves, floating concrete debris, and volumetric light rays"),
    )

    suppress_base = {
        "spacegodzilla": "godzilla",
        "mechagodzilla": "godzilla",
        "maria rambeau": "monica rambeau",
        "darth vader": "kade auberon",
    }
    suppressed = set()
    char_hits = []
    env_hits = []
    max_prev_count = 0
    matched_keys = set()

    for kws, spec in list(master_char_bible) + list(_CHARACTER_VISUAL_BIBLE):
        primary_key = kws[0]
        if primary_key in suppressed or primary_key in matched_keys:
            continue
        if any(re.search(rf"\b{re.escape(k)}\b", beat_low) for k in kws):
            matched_keys.add(primary_key)
            if primary_key in suppress_base:
                suppressed.add(suppress_base[primary_key])
            prev_count = 0
            if isinstance(state, dict):
                with _SESSION_DEDUP_LOCK:
                    counts = state.setdefault("bible_char_counts", {})
                    prev_count = counts.get(primary_key, 0)
                    counts[primary_key] = prev_count + 1
            max_prev_count = max(max_prev_count, prev_count)
            char_hits.append(spec)
            if len(char_hits) >= 2:
                break

    universe_structure_bible = (
        (('dune', 'arrakis', 'fremen', 'sandworm', 'shai-hulud', 'bene gesserit', 'kwisatz', 'leto ii', 'paul atreides', 'chani', 'stilgar', 'harkonnen', 'golden path', 'water of life', 'sandtrout'),
         'Universe Structure (Dune): Denis Villeneuve brutalist monolithic sandstone and concrete Arrakis architecture, vast sunlit desert dunes, dusty matte-charcoal Fremen stillsuits with blue-in-blue eyes, austere bronze daylight, grounded sci-fi realism'),
        (('avengers', 'doomsday', 'secret wars', 'marvel', 'mcu', 'x-men', 'mutant', 'doctor doom', 'latveria', 'loki', 'sentry', 'thunderbolts', 'spider-man', 'fantastic four', 'wakanda', 'deadpool', 'wolverine', 'vibranium', 'earth-616', 'earth-10005'),
         'Universe Structure (MCU): IMAX theatrical Marvel live-action cinema, realistic weathered tactical armor and practical urban or cosmic sets, crisp 35mm film grain, dramatic teal-and-amber key lighting'),
        (('harry potter', 'hogwarts', 'wizarding', 'dumbledore', 'voldemort', 'snape', 'hermione', 'gryffindor', 'slytherin', 'horcrux', 'quidditch'),
         'Universe Structure (Wizarding World): atmospheric British Gothic fantasy cinema, rain-slicked Scottish stone Hogwarts corridors, warm flickering torchlight and mist, heavy dark wool wizard robes and carved wooden wands'),
        (('godzilla', 'kong', 'monsterverse', 'monarch', 'kaiju', 'hollow earth', 'spacegodzilla', 'mechagodzilla', 'ghidorah', 'supernova'),
         'Universe Structure (MonsterVerse): colossal 400-foot photorealistic kaiju filmed from low human street level amid torrential storm rain, ruined skyscrapers, smoke, and tiny distant helicopters for immense scale'),
        (('star wars', 'starfighter', 'jedi', 'sith', 'darth vader', 'mandalorian', 'grogu', 'tatooine', 'coruscant', 'lightsaber', 'galactic empire', 'hyperspace', 'skywalker'),
         'Universe Structure (Star Wars): gritty lived-in galactic sci-fi cinema, weathered brushed-metal starships, dusty Outer Rim sandstone outposts, worn layered earth-toned tunics, subtle glowing lightsaber or blaster light, anamorphic lens flare'),
        (('batman', 'superman', 'gotham', 'metropolis', 'dcu', 'dc universe', 'joker', 'lex luthor', 'supergirl', 'justice league', 'krypton', 'arkham', 'wonder woman'),
         'Universe Structure (DCU): high-contrast theatrical DC superhero cinema, rain-drenched Gothic Gotham gargoyles or sunlit Metropolis Art Deco skyline, heavy textured tactical suits, moody cinema lighting'),
        (('westeros', 'targaryen', 'winterfell', "king's landing", 'house of the dragon', 'game of thrones', 'knight of the seven kingdoms', 'iron throne', 'valyrian', 'dragonstone'),
         'Universe Structure (Westeros): prestige HBO medieval fantasy realism, weathered grey stone fortresses on misty craggy cliffs, heavy fur-trimmed wool cloaks and hammered steel armor, overcast northern twilight and ember glow'),
        (('lord of the rings', 'middle-earth', 'mordor', 'gandalf', 'sauron', 'gollum', 'hobbit', 'shire', 'gondor', 'rohan', 'rings of power', 'tolkien'),
         'Universe Structure (Middle-earth): sweeping New Zealand epic high-fantasy cinema, misty jagged mountain peaks, intricately carved ancient elven stone and iron citadels, weathered leather cloaks, volumetric golden-hour sunbeams'),
        (('stranger things', 'hawkins', 'upside down', 'vecna', 'demogorgon', 'mind flayer'),
         'Universe Structure (Stranger Things): 1980s Spielberg-meets-horror 35mm cinema, small-town Hawkins pine woods and neon arcades contrasting with the dark ash-filled Upside Down tangled in wet obsidian vines and crimson lightning'),
        (('wednesday', 'nevermore', 'addams', 'jericho'),
         'Universe Structure (Wednesday): gothic Tim Burton dark-academia cinema, towering black-spired Nevermore Academy stonework, misty monochrome pines, cool violet-silver moonlight, crisp black-and-white tailored silhouettes'),
        (('pandora', "na'vi", 'avatar: fire', 'avatar: the way', 'eywa', 'jake sully', 'neytiri'),
         "Universe Structure (Pandora): lush bioluminescent alien rainforest of Pandora, floating Hallelujah Mountains, glowing cyan-and-violet flora at twilight, tall sleek blue-skinned Na'vi figures in woven jungle gear"),
        (('spider-verse', 'spiderverse', 'miles morales', 'gwen stacy', 'prowler', "miguel o'hara", 'beyond the spider-verse'),
         'Universe Structure (Spider-Verse): stylized hyper-detailed animated comic-book cinema, crisp ink linework, subtle halftone print textures, vivid neon-magenta and electric-cyan Brooklyn skyline lighting'),
        (('pixar', 'toy story', 'incredibles', 'inside out', 'monsters inc', 'monsters, inc', 'coco', 'wall-e', 'finding nemo'),
         'Universe Structure (Pixar): feature-film Pixar 3D CGI cinematography with tactile cloth, wood, and painted-plastic micro-textures, expressive stylized characters, warm cinematic rim lighting, shallow depth of field'),
        (('disney', 'frozen', 'moana', 'zootopia', 'encanto', 'tangled', 'lion king', 'aladdin', 'lilo & stitch'),
         'Universe Structure (Disney): lush feature-film Walt Disney 3D animated fantasy cinematography, grand sunlit storybook kingdoms, rich magical atmospheric light, painterly skies and finely detailed textures'),
        (('dreamworks', 'shrek', 'how to train your dragon', 'kung fu panda', 'puss in boots', 'wild robot', 'madagascar'),
         'Universe Structure (DreamWorks): dynamic DreamWorks 3D CGI feature cinematography, dramatic sculpted landscapes, rich weathered textiles and scales, theatrical teal-and-amber rim lighting'),
        (('one piece', 'luffy', 'grand line', 'straw hat', 'zoro', 'devil fruit', 'pirate king', 'marineford'),
         'Universe Structure (One Piece): sun-drenched grand nautical adventure cinema, towering weathered timber pirate galleons on vivid turquoise seas, dramatic coastal fortresses, colorful vibrant maritime wardrobe, ocean spray'),
        (('demon slayer', 'tanjiro', 'nezuko', 'muzan', 'hashira', 'infinity castle', 'kimetsu'),
         'Universe Structure (Demon Slayer): Taisho-era Japanese dark-fantasy cinema, misty cedar forests and moonlit traditional timber shrines, bold geometric haori cloaks, gleaming katana blades trailing elemental flame or water arcs'),
        (('airbender', 'atla', 'aang', 'zuko', 'katara', 'fire nation', 'ba sing se', 'water tribe', 'earth kingdom'),
         'Universe Structure (Avatar: The Last Airbender): elemental martial-arts fantasy cinema inspired by East Asian and Inuit architecture, sweeping stone mountain temples, layered four-nation traditional robes, vivid elemental bending energy'),
        (('sonic the hedgehog', 'sonic 3', 'sonic 4', 'shadow the hedgehog', 'knuckles', 'eggman', 'robotnik', 'chaos emerald'),
         'Universe Structure (Sonic): high-speed live-action hybrid sci-fi cinema, realistic rain-slicked city streets and sleek steel laboratories illuminated by crackling electric-cobalt and golden ring-portal energy'),
        (('minecraft', 'creeper', 'nether', 'ender dragon', 'overworld'),
         'Universe Structure (Minecraft): stylized cinematic voxel-world adventure with dramatic volumetric god-rays, tactile blocky oak forests, glowing orange lava caverns, and mossy cubic stone architecture'),
        (('nintendo', 'super mario', 'luigi', 'bowser', 'zelda', 'hyrule', 'pokemon', 'pikachu', 'donkey kong', 'metroid'),
         'Universe Structure (Nintendo): vibrant high-budget Nintendo cinematic 3D animation, lush stylized fantasy kingdoms, rich saturated primary colors, gleaming golden artifacts, and dramatic sunlit skies'),
        (('jurassic', 'back to the future', 'the matrix', 'terminator', 'indiana jones', 'ghostbusters', 'planet of the apes', 'xenomorph', 'mission: impossible', 'james bond', 'transformers'),
         'Universe Structure (Classic Blockbuster): prestige modern theatrical blockbuster cinematography on 35mm anamorphic film grain, grounded practical locations, tactile retro-modern props and wardrobe, dramatic cinema lighting'),
    )
    for kws, spec in extra_env_bible:
        if any(re.search(rf"\b{re.escape(k)}\b", beat_low) for k in kws):
            env_hits.append(spec)

    if not env_hits:
        for _ukws, _uspec in universe_structure_bible:
            if any(_uk in world_low for _uk in _ukws):
                env_hits.append(_uspec)
                break
    world_spec = "IMAX 65mm anamorphic cinema still, f/1.4 shallow bokeh, hyper-detailed practical surfaces, micro-scratches on metal, realistic woven fabric threads, volumetric rim lighting, deep shadow falloff"
    for kws, spec in _WORLD_CINEMA_BIBLE:
        if any(re.search(rf"\b{re.escape(k)}\b", world_low) for k in kws):
            world_spec = spec
            break

    camera_angles = (
        "dramatic medium theatrical hero frame on 50mm anamorphic cinema lens",
        "dynamic over-the-shoulder action shot on 35mm anamorphic lens showing motion and environment depth",
        "cinematic low-angle three-quarter theatrical shot on 40mm anamorphic lens with volumetric rim lighting",
        "tight dramatic close-up focusing on intense expression, costume craftsmanship, and practical energy on 85mm cinema lens",
    )
    shot_framing = camera_angles[max_prev_count % len(camera_angles)]

    parts = [f"Single continuous full-bleed theatrical live-action blockbuster film still ({shot_framing}): {base}."]
    if char_hits:
        parts.append("Character and costume craft: " + "; ".join(char_hits) + ".")
    if env_hits:
        parts.append(" ".join(env_hits) + ".")
    parts.append(
        "Ultra-crisp layered foreground, midground, and atmospheric background detail with practical volumetric lighting, "
        "airborne sparks, dust motes, realistic reflections, weathered metal and woven cloth textures."
    )
    parts.append(f"Cinematography: {world_spec}.")
    parts.append(
        "One unified uninterrupted borderless vertical 9:16 live-action cinema photograph filling edge to edge, "
        "authentic 35mm Kodak film grain, clean pure visual scene free of overlaid graphics or typography."
    )
    return " ".join(parts)[:2350]





def _is_split_collage(img_path):
    """Detect 2-panel horizontal split-screen collages (solid divider line or abrupt mid-frame horizontal seam)."""
    from PIL import Image
    try:
        with Image.open(img_path) as im:
            g = im.convert("L").resize((90, 160), Image.Resampling.BILINEAR)
        px = list(g.getdata())
        w, h = 90, 160
        rows = [px[y * w:(y + 1) * w] for y in range(h)]
        means = [sum(r) / w for r in rows]
        stds = [(sum((v - m) ** 2 for v in r) / w) ** 0.5 for r, m in zip(rows, means)]

        for y in range(int(h * 0.28), int(h * 0.72)):
            if stds[y] < 12.0:
                if abs(means[y] - means[y - 4]) > 26.0 or abs(means[y] - means[y + 4]) > 26.0:
                    return True

        def _row_diff(y1, y2):
            r1, r2 = rows[y1], rows[y2]
            return sum(abs(a - b) for a, b in zip(r1, r2)) / w

        for y in range(int(h * 0.44), int(h * 0.56)):
            seam = _row_diff(y - 1, y + 1)
            above = _row_diff(y - 4, y - 2)
            below = _row_diff(y + 2, y + 4)
            if seam > 36.0 and above < 16.0 and below < 16.0:
                return True
        return False
    except Exception:
        return False


_CF_FLUX_LOCK = threading.Lock()


def _call_cf_flux_v18_1(prompt_text, out_jpg, state=None, force_flux1=False):
    """Generate single-frame 9:16 image via neuron-safe FLUX.2 [klein] 4B (1 shot) -> FLUX.1 [schnell] steps=4."""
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

    try:
        from shorts_growth_filters import build_bible_flux_prompt
        _f_hint = str((state or {}).get('franchise') or (state or {}).get('fallback_entity') or '')
        _clean_base = re.sub(
            r'\b(robert downey jr\.?|robert downey junior|rdj|chris evans|benedict cumberbatch|tom holland|hugh jackman|timothee chalamet|daniel radcliffe)\b',
            '', _sanitize_flux_prompt(prompt_text), flags=re.IGNORECASE
        ).strip()
        full_prompt = build_bible_flux_prompt(_clean_base, franchise_hint=_f_hint)
    except Exception:
        full_prompt = _enhance_cinematic_ai_prompt(prompt_text, state=state)
    safe_retry_core = re.sub(
        r"\b(blood|dead|kill|corpse|biological|flesh|weapon|sacrifice|corrupt\w*|prisoner|victim\w*|trapping|shatter\w*|curse|infection|actor|robert downey jr\.?|rdj|chris evans|tom holland|hugh jackman)\b",
        "cosmic energy",
        _sanitize_flux_prompt(prompt_text),
        flags=re.IGNORECASE,
    )
    try:
        from shorts_growth_filters import build_bible_flux_prompt
        _r_hint = str((state or {}).get("franchise") or (state or {}).get("fallback_entity") or "")
        safe_retry_prompt = build_bible_flux_prompt(safe_retry_core, franchise_hint=_r_hint)
    except Exception:
        safe_retry_prompt = (
            f"Single unified full-bleed theatrical cinema still: {safe_retry_core}. "
            f"Authentic costume textures, glowing atmospheric lighting, rich layered background, "
            f"dramatic volumetric rim lighting, f/1.4 shallow bokeh, shot on IMAX 65mm cinema lens, "
            f"crisp 35mm film grain, vertical 9:16 composition, pure wordless visual frame, blank unlabelled surfaces."
        )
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
            return False
        im = Image.open(BytesIO(raw_bytes)).convert("RGB")
        im = ImageOps.fit(im, (VIDEO_W, VIDEO_H), method=Image.Resampling.LANCZOS, centering=(0.5, 0.36))
        im = ImageEnhance.Sharpness(im).enhance(1.12)
        im = ImageEnhance.Contrast(im).enhance(1.05)
        im.save(out_jpg, "JPEG", quality=95)
        return os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 15000

    def _is_daily_exhausted(resp_text):
        low = (resp_text or "").lower()
        return any(k in low for k in ("daily free allocation", "10,000 neurons", "4006", "neurons"))

    flux2_flagged = False
    with _CF_FLUX_LOCK:
        if state and state.get("cf_quota_hit"):
            return None

        # Single-attempt FLUX.2: if HTTP 400 flagged or split-collage, jump straight to low-neuron FLUX.1 (no double FLUX.2 burn)
        if not force_flux1 and not (state and state.get("flux2_unavailable")):
            url_f2 = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-2-klein-4b"
            try:
                r2 = requests.post(
                    url_f2,
                    headers=headers,
                    files={
                        "prompt": (None, full_prompt),
                        "width": (None, "768"),
                        "height": (None, "1024"),
                    },
                    timeout=(6, 32),
                )
                if r2.status_code == 200 and _save_cf_resp(r2):
                    if _is_split_collage(out_jpg):
                        print("[AI SPLIT-COLLAGE RETRY] FLUX.2 produced 2-panel split -> regenerating clean single frame on FLUX.1", flush=True)
                    else:
                        time.sleep(0.5)
                        return "flux2_ai"
                elif r2.status_code == 429:
                    err_msg = (r2.text or "")[:220]
                    print(f"[CF FLUX2 429] {err_msg}", flush=True)
                    if _is_daily_exhausted(err_msg):
                        if state is not None:
                            state["cf_quota_hit"] = True
                        return None
                    time.sleep(2.0)
                elif r2.status_code in (401, 403, 404):
                    if state is not None:
                        state["flux2_unavailable"] = True
                    print(f"[CF FLUX2 DISABLED] HTTP {r2.status_code}: {r2.text[:140]}", flush=True)
                else:
                    flux2_flagged = (r2.status_code == 400)
                    print(f"[CF FLUX2 FALLBACK->FLUX1] HTTP {r2.status_code}: {r2.text[:120]}", flush=True)
            except Exception as e:
                print(f"[CF FLUX2 EXC] {e}", flush=True)

        url_f1 = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-1-schnell"
        f1_prompts = (safe_retry_prompt,) if flux2_flagged else (full_prompt, safe_retry_prompt)
        for try_i, f1_p in enumerate(f1_prompts):
            try:
                r1 = requests.post(
                    url_f1,
                    headers={**headers, "Content-Type": "application/json"},
                    json={"prompt": f1_p, "steps": 4},
                    timeout=(6, 32),
                )
                if r1.status_code == 200 and _save_cf_resp(r1):
                    time.sleep(0.4)
                    return "flux1_ai"
                if r1.status_code == 429:
                    err_msg = (r1.text or "")[:220]
                    print(f"[CF FLUX1 429] {err_msg}", flush=True)
                    if _is_daily_exhausted(err_msg) or try_i == len(f1_prompts) - 1:
                        if state is not None:
                            state["cf_quota_hit"] = True
                        return None
                    time.sleep(2.5)
                    continue
                print(f"[CF FLUX1 ERR] HTTP {r1.status_code}: {r1.text[:140]}", flush=True)
            except Exception as e:
                print(f"[CF FLUX1 EXC] {e}", flush=True)
                return None
        return None


def _generate_ai_scene(prompt_text, out_jpg, beat_idx=0, state=None, is_explicit_ai=True, force_flux1=False):
    return _call_cf_flux_v18_1(prompt_text, out_jpg, state=state, force_flux1=force_flux1)



_UNRELEASED_TMDB_RE = re.compile(
    r"\b(secret wars|open world|supernova|boiling point|beyond the spider-verse|"
    r"dune[:\s]+(?:part\s*three|messiah)|batman\s+part\s*ii|batman\s*2|shrek\s*5|incredibles\s*3|"
    r"frozen\s*3|coco\s*2|avatar\s*[45]|black panther\s*iii|starfighter|man of tomorrow|"
    r"hunt for gollum|harry potter\s*\(?hbo|house of the dragon\s*season\s*[34])\b",
    flags=re.IGNORECASE,
)

_FRANCHISE_RELEASED_PARENTS = [
    (("jumanji",), ["Jumanji: Welcome to the Jungle", "Jumanji: The Next Level"]),
    (("godzilla", "kong", "supernova", "monsterverse"), ["Godzilla x Kong: The New Empire", "Godzilla vs. Kong", "Godzilla: King of the Monsters", "Kong: Skull Island"]),
    (("doomsday", "secret wars", "doctor doom", "mcu", "marvel", "avenger", "tony stark", "iron man"), ["Avengers: Endgame", "Avengers: Infinity War", "Iron Man 3", "Doctor Strange in the Multiverse of Madness", "Loki", "Deadpool & Wolverine"]),
    (("brand new day", "spider-man", "spiderman", "venom"), ["Spider-Man: No Way Home", "Venom: The Last Dance"]),
    (("dune", "arrakis", "atreides"), ["Dune: Part Two", "Dune"]),
    (("harry potter", "hogwarts", "wizarding"), ["Harry Potter and the Half-Blood Prince", "Harry Potter and the Deathly Hallows: Part 2", "Harry Potter and the Chamber of Secrets", "Harry Potter and the Goblet of Fire"]),
    (("batman", "gotham"), ["The Batman"]),
    (("superman", "man of tomorrow"), ["Superman", "Man of Steel"]),
    (("star wars", "starfighter"), ["Star Wars: The Rise of Skywalker", "The Mandalorian"]),
    (("house of the dragon", "targaryen"), ["House of the Dragon"]),
    (("stranger things", "hawkins", "vecna"), ["Stranger Things"]),
    (("lord of the rings", "gollum"), ["The Lord of the Rings: The Return of the King"]),
    (("ice age", "boiling point"), ["Ice Age: Dawn of the Dinosaurs", "Ice Age"]),
    (("shrek",), ["Shrek 2", "Shrek"]),
    (("avatar",), ["Avatar: The Way of Water", "Avatar"]),
    (("incredibles",), ["Incredibles 2", "The Incredibles"]),
    (("spider-verse", "miles morales"), ["Spider-Man: Across the Spider-Verse"]),
    (("x-men", "wolverine", "deadpool"), ["Deadpool & Wolverine", "X-Men: Days of Future Past"]),
]


def _resolve_released_tmdb_queries(entity_title):
    """Map unreleased sequels to a randomized subset of released franchise movies so consecutive Shorts use fresh stills."""
    ent = (entity_title or "").strip()
    if not ent:
        return []
    low = ent.lower()
    queries = []
    if not _UNRELEASED_TMDB_RE.search(ent):
        queries.append(ent)
    for kws, parents in _FRANCHISE_RELEASED_PARENTS:
        if any(re.search(rf"\b{re.escape(k)}\b", low) for k in kws):
            shuffled_parents = list(parents)
            random.shuffle(shuffled_parents)
            for p in shuffled_parents:
                if p not in queries:
                    queries.append(p)
            break
    if not queries:
        root = re.split(r"[:\(\-–]", ent)[0].strip()
        root = re.sub(r"\b(part\s*[2345ii]+|season\s*\d+|\d+)$", "", root, flags=re.IGNORECASE).strip()
        if root and len(root) >= 3:
            queries.append(root)
    return queries[:3]


def _fetch_tmdb_assets_for_entity(entity_title):
    """Fetch candid live-action screencaps: TV episode stills, press stills for 2025+ releases (including official trailer HD frames), and low-vote 1080p frames for older movies."""
    if not TMDB_API_KEY or not entity_title:
        return {"stills": [], "yt_keys": []}

    search_queries = _resolve_released_tmdb_queries(entity_title)
    if not search_queries:
        return {"stills": [], "yt_keys": []}

    stills, cast_stills, trailer_stills, yt_keys, seen = [], [], [], [], set()
    visited_ids = set()

    for q_title in search_queries:
        try:
            r = requests.get(
                "https://api.themoviedb.org/3/search/multi",
                params={"api_key": TMDB_API_KEY, "query": q_title, "include_adult": "false"},
                timeout=(4, 6),
            )
            if r.status_code != 200:
                continue
            for item in r.json().get("results", [])[:2]:
                mtype, mid = item.get("media_type"), item.get("id")
                if mtype not in ("movie", "tv") or not mid or (mtype, mid) in visited_ids:
                    continue
                visited_ids.add((mtype, mid))
                rel_date = (item.get("release_date") or item.get("first_air_date") or "")
                is_recent_release = (rel_date >= "2025-01-01") or any(
                    k in q_title.lower() for k in ("doomsday", "thunderbolts", "starfighter", "supernova", "dune: part three")
                )

                if mtype == "tv":
                    tv_ep_stills = []
                    for season_num in (3, 2, 1):
                        sr = requests.get(
                            f"https://api.themoviedb.org/3/tv/{mid}/season/{season_num}",
                            params={"api_key": TMDB_API_KEY},
                            timeout=(4, 6),
                        )
                        if sr.status_code == 200:
                            eps = list(sr.json().get("episodes", [])[:16])
                            random.shuffle(eps)
                            for ep in eps:
                                sp = ep.get("still_path")
                                if sp:
                                    u = f"https://image.tmdb.org/t/p/original{sp}"
                                    if u not in seen:
                                        seen.add(u)
                                        tv_ep_stills.append(u)
                    random.shuffle(tv_ep_stills)
                    stills.extend(tv_ep_stills[:24])
                    break

                # Movies: recent 2025+ releases keep 4K press stills; older movies skip top-voted theatrical posters
                ir = requests.get(
                    f"https://api.themoviedb.org/3/{mtype}/{mid}/images",
                    params={"api_key": TMDB_API_KEY},
                    timeout=(4, 6),
                )
                if ir.status_code == 200:
                    all_bds = [
                        b for b in ir.json().get("backdrops", [])[:80]
                        if b.get("iso_639_1") is None
                        and b.get("file_path")
                        and float(b.get("aspect_ratio") or 0) >= 1.60
                        and (b.get("width") or 0) >= 1200
                        and (b.get("height") or 0) >= 650
                    ]
                    if is_recent_release:
                        # Recent films (Thunderbolts*, Doomsday, Starfighter): only skip top 2 if large pool, keep 4K press stills!
                        if len(all_bds) > 14:
                            all_bds = all_bds[2:]
                        random.shuffle(all_bds)
                        ordered_bds = all_bds
                    else:
                        if len(all_bds) > 28:
                            all_bds = all_bds[10:]
                        elif len(all_bds) > 16:
                            all_bds = all_bds[6:]
                        elif len(all_bds) > 10:
                            all_bds = all_bds[3:]

                        hd_1080_clean = [
                            b for b in all_bds
                            if 1800 <= (b.get("width") or 0) <= 2100
                            and (b.get("height") or 0) <= 1200
                            and (b.get("vote_count") or 0) <= 3
                        ]
                        hd_1080_rest = [
                            b for b in all_bds
                            if 1800 <= (b.get("width") or 0) <= 2100
                            and (b.get("height") or 0) <= 1200
                            and b not in hd_1080_clean
                        ]
                        random.shuffle(hd_1080_clean)
                        random.shuffle(hd_1080_rest)
                        ordered_bds = hd_1080_clean + hd_1080_rest
                        if len(ordered_bds) < 8:
                            other_hd = [b for b in all_bds if b not in ordered_bds]
                            random.shuffle(other_hd)
                            ordered_bds.extend(other_hd)

                    for b in ordered_bds[:18]:
                        u = f"https://image.tmdb.org/t/p/original{b['file_path']}"
                        if u not in seen:
                            seen.add(u)
                            stills.append(u)

                # For 2025+ releases (Doomsday, Thunderbolts*, Starfighter), also pull official YouTube trailer HD frames (Vision-verified)
                if is_recent_release:
                    try:
                        vr = requests.get(
                            f"https://api.themoviedb.org/3/{mtype}/{mid}/videos",
                            params={"api_key": TMDB_API_KEY, "language": "en-US"},
                            timeout=(4, 5),
                        )
                        if vr.status_code == 200:
                            vids = [
                                v for v in vr.json().get("results", [])
                                if v.get("site") == "YouTube"
                                and v.get("type") in ("Trailer", "Teaser", "Clip")
                                and v.get("key")
                            ]
                            for v in vids[:6]:
                                vk = v["key"]
                                yt_keys.append(vk)
                                # Disabled v21.6: YT maxresdefault thumbnails contain promo/clip banner text
                                pass
                    except Exception:
                        pass

                try:
                    cr = requests.get(f"https://api.themoviedb.org/3/{mtype}/{mid}/credits", params={"api_key": TMDB_API_KEY}, timeout=(4, 6))
                    if cr.status_code == 200:
                        for actor in (cr.json().get("cast") or [])[:5]:
                            pid = actor.get("id")
                            if not pid:
                                continue
                            tr = requests.get(f"https://api.themoviedb.org/3/person/{pid}/tagged_images", params={"api_key": TMDB_API_KEY}, timeout=(4, 5))
                            if tr.status_code != 200:
                                continue
                            added_for_actor = 0
                            for tg in tr.json().get("results", []):
                                media = tg.get("media") or {}
                                if media.get("id") != mid:
                                    continue
                                if (tg.get("image_type") or "").lower() != "backdrop":
                                    continue
                                if float(tg.get("aspect_ratio") or 0) < 1.55:
                                    continue
                                fp = tg.get("file_path")
                                if not fp or tg.get("iso_639_1") is not None:
                                    continue
                                if (tg.get("width") or 0) < 1200 or (tg.get("height") or 0) < 650:
                                    continue
                                u = f"https://image.tmdb.org/t/p/original{fp}"
                                if u not in seen:
                                    seen.add(u)
                                    cast_stills.append(u)
                                    added_for_actor += 1
                                    if added_for_actor >= 2:
                                        break
                except Exception:
                    pass
                break
        except Exception as e:
            print(f"[TMDB FETCH WARN] {q_title}: {e}", flush=True)

    random.shuffle(cast_stills)
    random.shuffle(trailer_stills)
    merged = []
    max_len = max(len(stills), len(cast_stills), len(trailer_stills))
    for i in range(max_len):
        if i < len(stills):
            merged.append(stills[i])
        if i < len(cast_stills):
            merged.append(cast_stills[i])
        if i < len(trailer_stills):
            merged.append(trailer_stills[i])
    print(f"[TMDB POOL] '{entity_title}' -> queries={search_queries} backdrops={len(stills)} cast_scenes={len(cast_stills)} yt_thumbs={len(trailer_stills)}", flush=True)
    return {"stills": merged[:48], "yt_keys": yt_keys}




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


def _vision_pick_best_image(candidate_paths, expected_subject, narration, state, min_score=5, focus_out=None):
    """Score widescreen movie/TV stills: accept crisp in-movie frames while rejecting posters, BTS set photos, and wrong-character swaps."""
    valid = [(i, p) for i, p in enumerate(candidate_paths) if p and os.path.exists(p)]
    if not valid or state.get("vision_blocked"):
        return None
    parts = []
    for idx, p in valid:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        parts.append({"text": f"Image {idx}:"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
    prompt_text = (
        f"Narration: '{narration}'\n"
        f"Expected movie/TV scene: '{expected_subject}'\n"
        "Pick the single best CRISP IN-MOVIE LIVE-ACTION SCREENCAP from these candidates.\n"
        "HARD REJECT (score <= 2, return best_index=-1 ONLY if EVERY candidate fails):\n"
        "- BEHIND-THE-SCENES / SET PHOTOS: film crew, directors in folding chairs, people holding iPads/scripts, cameras, studio lights, red carpets, or interviews.\n"
        "- Theatrical posters, floating-head ensemble collages, YouTube clip/trailer thumbnails, promo banners, ANY burned-in words, letters, or cropped edge text (CLIP, TRAILER, title cards, pipe | separators), comic drawings, toys, OR mismatched cozy domestic/living-room sitcom scenes when narration describes cosmic, battle, or lab stakes.\n"
        "- WRONG HERO / IDENTITY SWAP: Match the primary character named in Narration above (if Narration names Beast, Hank McCoy, Monica Rambeau, or Maria Rambeau, match THAT character, NOT expected_subject drift). REJECT any frame dominated by a DIFFERENT unmentioned hero (e.g. do NOT pick Mystique, Ms. Marvel / Kamala Khan, Captain Marvel / Carol Danvers, Nick Fury, Yelena Belova, Red Guardian, Bucky, or U.S. Agent unless Narration explicitly names them).\n"
        "SCORING GUIDE (DO NOT OVER-REJECT REAL IN-MOVIE FRAMES):\n"
        "- Score 8-10: Exact named character or exact iconic in-movie scene in crisp theatrical lighting.\n"
        "- Score 6-7: Authentic, crisp in-movie live-action frame from the RIGHT franchise showing the named character OR matching the iconic setting/world (e.g. Avengers/Doomsday, Thunderbolts, Loki TVA, Hogwarts, Starfighter) without substituting the wrong hero in close-up.\n"
        "- Measure focus_x (0.08=left, 0.50=center, 0.92=right) and focus_y (0.20=upper, 0.38=mid) on the main subject's face or focal center.\n"
        'Return STRICT JSON ONLY: {"best_index": 0, "score": 7, "focus_x": 0.5, "focus_y": 0.34}.'
    )
    parts.append({"text": prompt_text})
    data = _gemini_vision_rest(parts, state)
    if not isinstance(data, dict):
        print(f"[VISION PICK] no-json subj='{expected_subject[:36]}'", flush=True)
        return None
    try:
        bi = int(data["best_index"]) if data.get("best_index") is not None else -1
        sc = int(data["score"]) if data.get("score") is not None else 0
    except (TypeError, ValueError, KeyError):
        return None
    print(f"[VISION PICK] best={bi} score={sc} min={min_score} cands={len(valid)} subj='{expected_subject[:36]}'", flush=True)
    if bi >= 0 and sc >= min_score and any(idx == bi for idx, _ in valid):
        if isinstance(focus_out, dict):
            try:
                fx = float(data.get("focus_x", 0.5))
                fy = float(data.get("focus_y", 0.34))
                focus_out["x"] = max(0.08, min(0.92, fx))
                focus_out["y"] = max(0.16, min(0.58, fy))
            except (TypeError, ValueError):
                pass
        return bi
    return None


def _vision_verify_cropped_still(cropped_path, expected_subject, narration, state):
    """Final 9:16 pre-publish audit: rejects promo posters, logos, bronze collages, and wrong or sliced characters."""
    if state.get("vision_blocked") or not cropped_path or not os.path.exists(cropped_path):
        return True
    from io import BytesIO
    from PIL import Image
    try:
        with Image.open(cropped_path) as im:
            im = im.convert("RGB")
            im.thumbnail((420, 740), Image.Resampling.LANCZOS)
            buf = BytesIO()
            im.save(buf, "JPEG", quality=82)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        prompt_text = (
            "You are auditing a FINAL vertical 9:16 movie frame BEFORE publishing.\n"
            f"Narration: '{narration}'\n"
            f"Expected subject: '{expected_subject}'\n"
            "Look ONLY at what is actually visible inside THIS vertical 9:16 image and return ok=false if ANY of these apply:\n"
            "1) It is a promotional poster, floating-head collage, metallic/bronze tribute poster, shattered-glass poster composite, or logo/emblem wallpaper (e.g. slashed Deadpool emblem) instead of a real candid movie scene.\n"
            "2) The narration OR expected subject names a specific character (e.g. Beast, Monica Rambeau, Maria Rambeau, Doctor Strange, Agent Paradox, Tony Stark, Logan, Loki, Clea), and THAT character is missing, sliced in half at the edge, or replaced by an unmentioned co-star (e.g. Mystique, Ms. Marvel / Kamala Khan, or Captain Marvel instead of Beast or Monica, or Wanda instead of Strange).\n"
            "3) The frame is heavily blurred, unrecognizable, shows a casual domestic living-room scene during cosmic/action narration, OR shows ANY overlaid/burned-in text, letters, sliced edge words (CLIP, TRAILER, title cards, | separators), watermarks, or studio logos.\n"
            'Return STRICT JSON: {"ok": true, "reason": "5-10 word check"}.'
        )
        parts = [
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
            {"text": prompt_text},
        ]
        data = _gemini_vision_rest(parts, state)
        if not isinstance(data, dict):
            return True
        ok = bool(data.get("ok", True))
        if not ok:
            reason = str(data.get("reason") or "poster/logo or sliced character")[:90]
            print(f"[CROP VERIFY FAIL] subject='{expected_subject[:38]}' reason='{reason}'", flush=True)
        return ok
    except Exception:
        return True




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


_NON_HUMAN_VISUAL_RE = re.compile(
    r"\b(console|cartridge|board game|map|portal|rift|vial|symbiote|ooze|mask|helmet|armor|gauntlet|claw|claws|"
    r"wand|castle|hogwarts|fortress|citadel|space|galaxy|timeline|universe|multiverse|planet|desert|jungle|"
    r"godzilla|kong|spacegodzilla|titan|kaiju|sandworm|dragon|creature|monster|crystal|meteor|artifact|relic|"
    r"logo|door|corridor|hallway|storm|sky|city|skyline|starship|spaceship|lightsaber|shield|hammer|ring|book|diary)\b",
    flags=re.IGNORECASE,
)

_HUMAN_CHARACTER_RE = re.compile(
    r"\b(dwayne|johnson|rock|kevin hart|jack black|karen gillan|bravestone|ruby|roundhouse|oberon|finbar|"
    r"player|players|avatar|avatars|cast|character|characters|actor|actors|hero|heroes|team|squad|friends|"
    r"man|woman|boy|girl|person|people|face|faces|eyes|crowd|group|students|wizard|wizards|"
    r"harry potter|hermione|ron|dumbledore|snape|voldemort|paul atreides|chani|stilgar|fremen|"
    r"doctor strange|stephen strange|clea|wanda|scarlet witch|loki|thor|tony stark|peter parker|wolverine|logan|"
    r"bruce wayne|clark kent|rhaenyra|daemon|aemond|eleven|hopper|luke|anakin|grogu|mandalorian)\b",
    flags=re.IGNORECASE,
)


_CAMEO_OR_ZERO_TMDB_RE = re.compile(
    r"\b(clea|dormammu|dark dimension|incursion|living tribunal|eternity|watcher|celestial|arishem|doctor doom|victor von doom|dr\.?\s*doom|galactus|silver surfer|shalla-bal|norrin radd|"
    r"sentry|the void|mephisto|knull|carnage|kang|beyonder|franklin richards|ghost rider|moon knight|khonshu|ultron|"
    r"spacegodzilla|space godzilla|destoroyah|mechagodzilla|king ghidorah|mothra|shimo|skar king|"
    r"darkseid|brainiac|lobo|clayface|court of owls|krypto|"
    r"sauron|balrog|nazgul|witch-king|gollum|smeagol|one ring|"
    r"vecna|mind flayer|demogorgon|dementor|night king|varang|ash people|xenomorph|predator|toothless|scrat)\b",
    flags=re.IGNORECASE,
)


def _is_human_character_beat(beat, idx=-1):
    """Return True if this beat should try REAL HD movie stills first (human leads, Beat 0, and released Godzilla/Kong scenes)."""
    vmode = (beat.get("visual_mode") or "").lower()
    blob = f"{beat.get('expected_subject', '')} {beat.get('ai_scene_prompt', '')} {beat.get('narration', '')}"
    low = blob.lower()
    if idx == 0:
        return True
    # Unfilmed cosmic/cameo entities (e.g. SpaceGodzilla, Doctor Doom, Clea, Dormammu) should use AI
    if _CAMEO_OR_ZERO_TMDB_RE.search(blob) or "spacegodzilla" in low or "space godzilla" in low:
        return False
    # Released Godzilla & Kong movie moments prefer real HD MonsterVerse stills over AI
    if re.search(r"\b(godzilla|kong|monarch|hollow earth|titan)\b", low):
        return True
    has_human = bool(_HUMAN_CHARACTER_RE.search(blob))
    is_pure_non_human = bool(_NON_HUMAN_VISUAL_RE.search(blob)) and not has_human
    if vmode == "real_scene":
        return True
    if has_human and not is_pure_non_human:
        return True
    return False



def _still_media_key(u):
    if "ytimg.com" in u:
        parts = u.rstrip("/").split("/")
        return f"tmdb:{parts[-2]}_{parts[-1]}" if len(parts) >= 2 else f"tmdb:{os.path.basename(u)}"
    return f"tmdb:{os.path.basename(u)}"


_SESSION_DEDUP_LOCK = threading.Lock()


def _compute_dhash(img_path):
    """64-bit perceptual difference hash (catches duplicate stills even under different TMDB URLs/filenames)."""
    from PIL import Image
    try:
        with Image.open(img_path) as im:
            im = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            px = list(im.getdata())
        bits = 0
        for row in range(8):
            off = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if px[off + col] > px[off + col + 1] else 0)
        return bits
    except Exception:
        return None


def _is_visual_dup_locked(img_path, state, max_dist=10):
    """Must be called under _SESSION_DEDUP_LOCK. Returns True if visually identical/near-identical to an already-used beat."""
    h = _compute_dhash(img_path)
    if h is None:
        return False, None
    for prev_h in state.setdefault("session_img_dhashes", []):
        if (h ^ prev_h).bit_count() <= max_dist:
            return True, h
    return False, h


def _vision_verify_ai_image(img_path, expected_subject, narration, state):
    """Verify FLUX AI image has rich film-accurate detail and catches empty scenes, generic fantasy tropes, or glitchy faces."""
    if state.get("vision_blocked") or not img_path or not os.path.exists(img_path):
        return True, ""
    try:
        with open(img_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        prompt_text = (
            "You are auditing an AI-generated live-action movie theory frame.\n"
            f"Narration: '{narration}'\n"
            f"Intended subject: '{expected_subject}'\n"
            "Check strictly:\n"
            "1) Does it clearly depict the intended character, weapon/action, creature, or setting with rich cinematic detail?\n"
            "2) REJECT (score <= 5): empty streets or bare portals missing the described character/action; plain empty black void backgrounds; "
            "generic medieval fantasy tropes (wooden wizard staffs, Gothic candle castles, glowing clip-art runes) when superhero/sci-fi cinema is expected.\n"
            "3) If it depicts a famous monster (Godzilla, SpaceGodzilla, Kong, Sandworm, Dragon), does it match authentic movie anatomy?\n"
            "4) STRICT REJECT (score <= 4): 2-panel split-screen collages, horizontal divider bars, creepy random masked/horned figures, "
            "deformed faces, or broken text.\n"
            'Return STRICT JSON: {"score": 1-10, "fix_hint": "concise 12-20 word specific visual correction if score < 7 else empty"}.'
        )
        parts = [
            {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
            {"text": prompt_text},
        ]
        data = _gemini_vision_rest(parts, state)
        if not isinstance(data, dict):
            return True, ""
        sc = int(data.get("score") or 8)
        hint = str(data.get("fix_hint") or "").strip()
        if sc < 7:
            print(f"[AI VISION RETRY] score={sc} subject='{expected_subject[:40]}' fix='{hint[:90]}'", flush=True)
            return False, hint
        return True, ""
    except Exception:
        return True, ""



def _make_widescreen_preview(raw_bytes, out_path, strict_hd=True):
    """Save compact uncropped widescreen preview; allow crisp 720p+ HD stills and moody dark cinema scenes."""
    from io import BytesIO
    from PIL import Image, ImageFilter, ImageStat
    try:
        im = Image.open(BytesIO(raw_bytes)).convert("RGB")
        min_w, min_h = (1100, 600) if strict_hd else (640, 360)
        if im.width < min_w or im.height < min_h:
            return False
        im.thumbnail((720, 720), Image.Resampling.LANCZOS)
        if strict_hd:
            edges = im.convert("L").filter(ImageFilter.FIND_EDGES)
            if ImageStat.Stat(edges).mean[0] < 2.2:
                return False
        im.save(out_path, "JPEG", quality=85)
        return os.path.exists(out_path) and os.path.getsize(out_path) > 6000
    except Exception:
        return False


_UNFILMED_SOLO_AI_RE = re.compile(
    r"\b(doctor doom|victor von doom|spacegodzilla|space godzilla|cosmic titan|nano gauntlet|time heist|multiverse glitch|adjacent realities|local timeline|endless black|black endless|void.{0,24}(doom|gauntlet|armor|corrupt|whisper|shatter|prisoner))\b",
    flags=re.IGNORECASE,
)
_RELEASED_CHAR_REAL_RE = re.compile(
    r"\b(tony stark|iron man|doctor strange|stephen strange|loki|sentry|bob reynolds|spider-man|peter parker|wolverine|logan|deadpool|thor|hulk|captain america|steve rogers|scarlet witch|wanda|yelena|bucky|red guardian|godzilla|kong|paul atreides|chani|jessica|harry potter|hermione|voldemort|batman|superman)\b",
    flags=re.IGNORECASE,
)


_CHARACTER_ACTOR_MAP = (
    (("loki", "god of stories"), "Tom Hiddleston", ("Loki", "Avengers: Endgame", "Avengers: Infinity War")),
    (("tony stark", "iron man"), "Robert Downey Jr.", ("Avengers: Endgame", "Avengers: Infinity War", "Iron Man 3")),
    (("doctor strange", "stephen strange", "sorcerer supreme"), "Benedict Cumberbatch", ("Doctor Strange in the Multiverse of Madness", "Avengers: Infinity War", "Doctor Strange")),
    (("sentry", "bob reynolds", "the void"), "Lewis Pullman", ("Thunderbolts*", "Thunderbolts")),
    (("spider-man", "peter parker"), "Tom Holland", ("Spider-Man: No Way Home", "Avengers: Endgame")),
    (("wolverine", "logan"), "Hugh Jackman", ("Deadpool & Wolverine", "Logan")),
    (("deadpool", "wade wilson"), "Ryan Reynolds", ("Deadpool & Wolverine", "Deadpool 2")),
    (("scarlet witch", "wanda"), "Elizabeth Olsen", ("Doctor Strange in the Multiverse of Madness", "WandaVision")),
    (("thor",), "Chris Hemsworth", ("Avengers: Infinity War", "Avengers: Endgame", "Thor: Ragnarok")),
    (("paul atreides",), "Timothée Chalamet", ("Dune: Part Two", "Dune")),
    (("batman", "bruce wayne"), "Robert Pattinson", ("The Batman",)),
    (("superman", "clark kent"), "David Corenswet", ("Superman",)),
    (("harry potter",), "Daniel Radcliffe", ("Harry Potter and the Deathly Hallows: Part 2", "Harry Potter and the Goblet of Fire")),
    (("rhaenyra", "targaryen"), "Emma D'Arcy", ("House of the Dragon",)),
)

_WIKI_DOMAIN_MAP = (
    (("marvel", "mcu", "avenger", "doom", "loki", "sentry", "thunderbolts", "strange", "spider-man", "deadpool", "wolverine", "x-men", "wanda", "thor", "stark", "iron man"), "marvelcinematicuniverse.fandom.com"),
    (("godzilla", "kong", "monsterverse", "titan", "monarch", "spacegodzilla"), "wikizilla.org"),
    (("dune", "arrakis", "atreides", "fremen", "sandworm"), "dune.fandom.com"),
    (("harry potter", "hogwarts", "voldemort", "dumbledore"), "harrypotter.fandom.com"),
    (("star wars", "jedi", "sith", "vader", "mandalorian", "starfighter"), "starwars.fandom.com"),
    (("batman", "superman", "gotham", "dcu", "metropolis"), "dc.fandom.com"),
    (("stranger things", "hawkins", "vecna", "eleven"), "strangerthings.fandom.com"),
    (("lord of the rings", "gollum", "sauron", "mordor"), "lotr.fandom.com"),
    (("house of the dragon", "targaryen", "westeros", "game of thrones"), "gameofthrones.fandom.com"),
)

_WIKI_BAD_FILE_RE = re.compile(
    r"(poster|logo|banner|icon|textless|promo|cover|comic|concept|art|figure|toy|funko|lego|merch|card|wallpaper|title|credits|cast|premiere|carpet|bts|behind|wiki|map|symbol|emblem|crest|emblem|png_logo|infobox)",
    flags=re.IGNORECASE,
)


def _fetch_actor_tmdb_stills(beat_blob, state):
    """Fetch actor-tagged TMDB backdrop stills across pages 1-2 matching the exact character named in the beat."""
    if not TMDB_API_KEY:
        return []
    low = (beat_blob or "").lower()
    broad_actor_map = (
        (("loki", "god of stories"), "Tom Hiddleston", ("loki", "avengers", "thor")),
        (("tony stark", "iron man"), "Robert Downey Jr.", ("iron man", "avengers", "civil war", "spider-man")),
        (("doctor strange", "stephen strange", "sorcerer supreme"), "Benedict Cumberbatch", ("doctor strange", "avengers", "spider-man")),
        (("sentry", "bob reynolds", "the void"), "Lewis Pullman", ("thunderbolts",)),
        (("spider-man", "peter parker"), "Tom Holland", ("spider-man", "avengers", "civil war")),
        (("wolverine", "logan"), "Hugh Jackman", ("deadpool", "logan", "x-men", "wolverine")),
        (("deadpool", "wade wilson"), "Ryan Reynolds", ("deadpool",)),
        (("scarlet witch", "wanda"), "Elizabeth Olsen", ("doctor strange", "wandavision", "avengers")),
        (("thor",), "Chris Hemsworth", ("thor", "avengers")),
        (("paul atreides",), "Timothée Chalamet", ("dune",)),
        (("batman", "bruce wayne"), "Robert Pattinson", ("the batman", "batman")),
        (("superman", "clark kent"), "David Corenswet", ("superman",)),
        (("harry potter",), "Daniel Radcliffe", ("harry potter",)),
        (("rhaenyra", "targaryen"), "Emma D'Arcy", ("house of the dragon",)),
    )
    matched = None
    for kws, actor_name, title_tokens in broad_actor_map:
        if any(re.search(rf"\b{re.escape(k)}\b", low) for k in kws):
            matched = (actor_name, title_tokens)
            break
    if not matched:
        return []
    actor_name, title_tokens = matched

    with _SESSION_DEDUP_LOCK:
        cache = state.setdefault("actor_still_cache", {})
        if actor_name in cache:
            return list(cache[actor_name])

    out_urls, seen = [], set()
    try:
        pr = requests.get(
            "https://api.themoviedb.org/3/search/person",
            params={"api_key": TMDB_API_KEY, "query": actor_name, "include_adult": "false"},
            timeout=(4, 5),
        )
        if pr.status_code == 200 and pr.json().get("results"):
            pid = pr.json()["results"][0].get("id")
            if pid:
                for pg in (1, 2):
                    tr = requests.get(
                        f"https://api.themoviedb.org/3/person/{pid}/tagged_images",
                        params={"api_key": TMDB_API_KEY, "page": pg},
                        timeout=(4, 6),
                    )
                    if tr.status_code != 200:
                        break
                    res_list = tr.json().get("results", [])
                    if not res_list:
                        break
                    for tg in res_list:
                        media = tg.get("media") or {}
                        m_title = (media.get("title") or media.get("name") or "").lower()
                        if not any(tok in m_title for tok in title_tokens):
                            continue
                        if (tg.get("image_type") or "").lower() != "backdrop":
                            continue
                        if tg.get("iso_639_1") is not None:
                            continue
                        if float(tg.get("aspect_ratio") or 0) < 1.50:
                            continue
                        w, h = (tg.get("width") or 0), (tg.get("height") or 0)
                        if w < 1000 or h < 540:
                            continue
                        fp = tg.get("file_path")
                        if fp:
                            u = f"https://image.tmdb.org/t/p/original{fp}"
                            if u not in seen:
                                seen.add(u)
                                out_urls.append((f"actor:{actor_name}", u))
                    if len(out_urls) >= 12:
                        break
    except Exception as e:
        print(f"[ACTOR TMDB WARN] {actor_name}: {e}", flush=True)

    random.shuffle(out_urls)
    with _SESSION_DEDUP_LOCK:
        state.setdefault("actor_still_cache", {})[actor_name] = list(out_urls[:12])
    if out_urls:
        print(f"[ACTOR STILLS] '{actor_name}' -> {len(out_urls[:12])} matched stills", flush=True)
    return out_urls[:12]


def _fetch_fandom_wiki_stills(expected_subject, narration, franchise_blob, state):
    """Disabled: static.wikia.nocookie.net blocks GCP datacenter IPs with HTTP 403."""
    return []


def _plan_interleaved_ai_slots(beats, fallback_entity, state):
    """Strictly non-adjacent interleaved planner: ALWAYS schedules 4 non-adjacent real slots on a 9-beat Short (Beat 0 always real, CTA always AI) so at least 3-4 real movie shots land."""
    total_beats = max(1, len(beats))
    last_idx = total_beats - 1
    full_blob = " ".join(
        [str(fallback_entity or "")]
        + [f"{b.get('beat_tmdb_title', '')} {b.get('expected_subject', '')} {b.get('narration', '')}" for b in beats]
    ).lower()
    is_monsterverse = any(k in full_blob for k in ("godzilla", "kong", "monsterverse", "spacegodzilla", "supernova"))

    # On 9 beats: max strictly non-adjacent slots in [0..7] is 4 (e.g. [0, 2, 4, 6] or [0, 2, 5, 7])
    max_non_adj = max(1, total_beats // 2)
    real_target_count = min(max_non_adj, max(4 if total_beats >= 8 else 3, int(round(total_beats * (0.55 if is_monsterverse else 0.45)))))

    chosen_real = [0]
    tier1_real, tier2_real, tier3_real = [], [], []

    for i in range(1, last_idx):
        b = beats[i]
        vmode = (b.get("visual_mode") or "real_scene").lower()
        nar = (b.get("narration") or "").strip()
        exp = (b.get("expected_subject") or "").strip()
        blob = f"{exp} {nar}"
        has_unfilmed = bool(_UNFILMED_SOLO_AI_RE.search(blob))
        has_released = bool(_RELEASED_CHAR_REAL_RE.search(blob))
        is_cta = bool(re.search(r"\b(hit like|subscribe|comment your|drop your)\b", nar, flags=re.IGNORECASE))

        if is_cta:
            continue
        if has_released and not has_unfilmed:
            tier1_real.append(i)
        elif has_released or (vmode != "ai_scene" and not has_unfilmed):
            tier2_real.append(i)
        else:
            # Also allow Doom/Avengers/franchise beats as Tier 3 so we never under-schedule real slots to only 2!
            tier3_real.append(i)

    def _pick_non_adjacent(pool):
        rem = list(pool)
        random.shuffle(rem)
        for s in rem:
            if len(chosen_real) >= real_target_count:
                break
            if s in chosen_real or s <= 0 or s >= last_idx:
                continue
            if (s - 1 in chosen_real) or (s + 1 in chosen_real):
                continue
            chosen_real.append(s)

    _pick_non_adjacent(tier1_real)
    _pick_non_adjacent(tier2_real)
    _pick_non_adjacent(tier3_real)

    # Deterministic spaced fill if random order blocked a valid non-adjacent slot (e.g. picked 3 blocking 2&4)
    if len(chosen_real) < real_target_count:
        eligible = set(tier1_real) | set(tier2_real) | set(tier3_real)
        for s in range(2, last_idx):
            if len(chosen_real) >= real_target_count:
                break
            if s in eligible and s not in chosen_real and (s - 1 not in chosen_real) and (s + 1 not in chosen_real):
                chosen_real.append(s)

    real_set = set(chosen_real)
    ai_set = {i for i in range(total_beats) if i not in real_set}

    state["is_monsterverse"] = is_monsterverse
    state["real_budget_max"] = len(real_set)
    state["real_target_indices"] = real_set
    state["ai_target_indices"] = ai_set
    state["ai_budget_max"] = total_beats
    state["ai_vfix_used"] = 0
    print(
        f"[50/50 PLAN] total={total_beats} real_slots={sorted(real_set)} ai_slots={sorted(ai_set)} (monsterverse={is_monsterverse})",
        flush=True,
    )
    return ai_set


def _resolve_beat_visual(idx, beat, dur, entity_cache, work_dir, claim_fn, state):
    vmode = (beat.get("visual_mode") or "real_scene").lower()
    entity = (beat.get("beat_tmdb_title") or "").strip()
    expected = (beat.get("expected_subject") or beat.get("narration") or "").strip()
    narration = (beat.get("narration") or "").strip()
    ai_prompt = (beat.get("ai_scene_prompt") or beat.get("image_prompt") or expected).strip()
    out_jpg = os.path.join(work_dir, f"beat_{idx:02d}.jpg")
    last_idx = state.get("last_idx", -1)

    real_target_indices = state.get("real_target_indices") or set()
    combined_blob = f"{expected} {narration}"
    franchise_blob = f"{state.get('fallback_entity', '')} {entity} {combined_blob}"
    is_cta_beat = (idx == last_idx) or bool(re.search(r"\b(hit like|subscribe|comment your|drop your)\b", narration, flags=re.IGNORECASE))
    has_unfilmed_solo = bool(_UNFILMED_SOLO_AI_RE.search(combined_blob)) and not bool(_RELEASED_CHAR_REAL_RE.search(combined_blob))
    is_human = False if (is_cta_beat or has_unfilmed_solo) else _is_human_character_beat(beat, idx=idx)

    # Beat 0 ALWAYS attempts real stills first; body beats follow the 50/50 interleaved plan
    want_real_this_beat = (idx == 0) or ((idx in real_target_indices) and (not is_cta_beat))

    cand_entities = []
    for ent_name in (entity, state.get("fallback_entity", "")):
        if ent_name and ent_name not in cand_entities:
            cand_entities.append(ent_name)

    def _gather_targeted_stills():
        """Prioritize exact scene Wiki stills + Actor-targeted TMDB stills, then general poster-free TMDB stills."""
        targeted, general, seen_u = [], [], set()
        with _SESSION_DEDUP_LOCK:
            sess_used = set(state.setdefault("session_tmdb_used", set()))

        def _add_pair(dest, src_label, u):
            if not u or u in seen_u:
                return
            mkey = _still_media_key(u)
            if mkey in sess_used:
                return
            if claim_fn(mkey, dry_run=True):
                seen_u.add(u)
                dest.append((src_label, u))

        # Layer 1: Actor-targeted TMDB stills (exact actor face for named hero)
        for src_lbl, u in _fetch_actor_tmdb_stills(combined_blob, state):
            _add_pair(targeted, src_lbl, u)

        # Layer 2: Fandom / Wikizilla scene-titled HD screencaps
        for src_lbl, u in _fetch_fandom_wiki_stills(expected, narration, franchise_blob, state):
            _add_pair(targeted, src_lbl, u)

        # Layer 3: General poster-free TMDB 1080p movie/episode stills
        for ent_name in cand_entities:
            ent_stills = list((entity_cache.get(ent_name) or {}).get("stills", []))
            random.shuffle(ent_stills)
            for u in ent_stills:
                _add_pair(general, ent_name, u)

        random.shuffle(targeted)
        random.shuffle(general)
        return targeted + general

    def _try_claim_image(chosen_cp, chosen_key, ws_preview_path=None, max_dist=14):
        with _SESSION_DEDUP_LOCK:
            sess_used = state.setdefault("session_tmdb_used", set())
            if chosen_key and chosen_key in sess_used:
                return False
            is_dup, h = _is_visual_dup_locked(chosen_cp, state, max_dist=max_dist)
            if is_dup:
                print(f"[VISUAL DEDUP SKIP] beat={idx} blocked visual duplicate still ({chosen_key})", flush=True)
                return False
            ws_h = _compute_dhash(ws_preview_path) if ws_preview_path else None
            if ws_h is not None:
                for prev_ws in state.setdefault("session_ws_dhashes", []):
                    if (ws_h ^ prev_ws).bit_count() <= max_dist:
                        print(f"[VISUAL DEDUP SKIP] beat={idx} blocked duplicate widescreen still ({chosen_key})", flush=True)
                        return False
            if chosen_key and not claim_fn(chosen_key, dry_run=False):
                return False
            if chosen_key:
                sess_used.add(chosen_key)
            if h is not None:
                state.setdefault("session_img_dhashes", []).append(h)
            if ws_h is not None:
                state.setdefault("session_ws_dhashes", []).append(ws_h)
            os.replace(chosen_cp, out_jpg)
            return True

    def _try_real_stills_verified(pool, min_vis_score=5, batch_size=6, offset=0, allow_unverified_targeted=False):
        batch = pool[offset:offset + batch_size]
        if not batch:
            return None
        cand_items = []
        for c_i, (ent_name, u) in enumerate(batch):
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 7))
                if r.status_code == 200 and len(r.content) > 16000:
                    ws_p = os.path.join(work_dir, f"tmdb_ws_{idx:02d}_{offset}_{c_i}.jpg")
                    if _make_widescreen_preview(r.content, ws_p):
                        ws_h = _compute_dhash(ws_p)
                        with _SESSION_DEDUP_LOCK:
                            is_ws_dup = ws_h is not None and any(
                                (ws_h ^ ph).bit_count() <= 14 for ph in state.setdefault("session_ws_dhashes", [])
                            )
                        if is_ws_dup:
                            continue
                        cand_items.append((ent_name, _still_media_key(u), ws_p, r.content))
            except Exception:
                continue
        if not cand_items:
            return None

        best_i = None
        focus_map = {}
        if not state.get("vision_blocked"):
            best_i = _vision_pick_best_image(
                [ws_p for _, _, ws_p, _ in cand_items],
                expected, narration, state,
                min_score=min_vis_score,
                focus_out=focus_map,
            )
        elif allow_unverified_targeted:
            # If Vision is rate-limited, ONLY allow targeted actor/wiki stills (never blind general cast stills)
            targeted_idxs = [ci for ci, (en, _, _, _) in enumerate(cand_items) if en.startswith(("actor:", "wiki:"))]
            if targeted_idxs:
                best_i = targeted_idxs[0]

        if best_i is None:
            return None

        chosen_ent, chosen_key, chosen_ws, raw_bytes = cand_items[best_i]
        cropped_p = os.path.join(work_dir, f"tmdb_crop_{idx:02d}_{offset}_{best_i}.jpg")
        fx = focus_map.get("x")
        fy = focus_map.get("y", 0.34)
        min_w_req = 960 if chosen_ent.startswith(("wiki:", "actor:")) else 1100
        min_h_req = 500 if chosen_ent.startswith(("wiki:", "actor:")) else 600
        if _frame_image_9x16(raw_bytes, cropped_p, focus_x=fx, focus_y=fy, min_w=min_w_req, min_h=min_h_req):
            need_post_check = (not state.get("vision_blocked")) and is_human and (fx is None or abs(fx - 0.5) > 0.14)
            if need_post_check and not _vision_verify_cropped_still(cropped_p, expected, narration, state):
                print(f"[CROP REJECT] beat={idx} rejected poster/logo/wrong 9:16 crop ({chosen_key})", flush=True)
                return None
            if _try_claim_image(cropped_p, chosen_key, ws_preview_path=chosen_ws, max_dist=15):
                if fx is not None:
                    print(f"[SMART CROP] beat={idx} focus=({fx:.2f},{fy:.2f}) src={chosen_ent}", flush=True)
                return idx, out_jpg, False, f"real_still:{chosen_ent}", chosen_key
        return None

    # 1. REAL STILLS FIRST for Beat 0 + interleaved 50% real beats (Vision score >= 6; Beat 0 retries at >= 5)
    if want_real_this_beat:
        if idx < last_idx and state.get("vault_clips_left", 0) > 0 and cand_entities:
            vault_mp4 = os.path.join(work_dir, f"vault_clip_{idx:02d}.mp4")
            v_path, v_key, v_blob = _extract_gcs_vault_clip(
                beat, cand_entities[0], dur, vault_mp4, work_dir, idx, claim_fn, state
            )
            if v_path:
                return idx, v_path, True, f"real_gcs_clip:{v_blob}", v_key

        pool = _gather_targeted_stills()
        hit = _try_real_stills_verified(pool, min_vis_score=5, batch_size=6, offset=0, allow_unverified_targeted=(idx == 0))
        if hit:
            return hit

        hit2 = _try_real_stills_verified(pool, min_vis_score=5, batch_size=6, offset=6, allow_unverified_targeted=(idx == 0))
        if hit2:
            return hit2
        print(f"[REAL MISS->AI] beat={idx} no still matched narration cleanly -> generating AI scene", flush=True)

    # 2. CINEMATIC FLUX AI (interleaved AI beats + clean fallback if no real still matched)
    if not state.get("cf_quota_hit"):
        if is_cta_beat and (not ai_prompt or len(ai_prompt.split()) < 6 or "subscribe" in ai_prompt.lower()):
            theme_ent = state.get("fallback_entity") or entity or "epic cinematic sci-fi multiverse"
            safe_ai_prompt = f"Epic dramatic theatrical closing shot inspired by {theme_ent}, glowing cosmic energy horizon, atmospheric fog and sparks, IMAX cinema framing"
        else:
            safe_ai_prompt = ai_prompt or expected
            if expected and expected.lower() not in safe_ai_prompt.lower() and len(safe_ai_prompt.split()) < 22:
                safe_ai_prompt = f"{expected}. {safe_ai_prompt}"

        ai_tmp = os.path.join(work_dir, f"ai_cand_{idx:02d}.jpg")
        ai_tag = _generate_ai_scene(safe_ai_prompt, ai_tmp, beat_idx=idx, state=state, is_explicit_ai=True)
        if ai_tag and os.path.exists(ai_tmp):
            can_vfix = False
            if not state.get("vision_blocked") and not state.get("cf_quota_hit"):
                with _SESSION_DEDUP_LOCK:
                    if state.get("ai_vfix_used", 0) < 1:
                        can_vfix = True
            if can_vfix:
                ok_vis, fix_hint = _vision_verify_ai_image(ai_tmp, expected, narration, state)
                if not ok_vis and not state.get("cf_quota_hit"):
                    with _SESSION_DEDUP_LOCK:
                        state["ai_vfix_used"] = state.get("ai_vfix_used", 0) + 1
                    retry_tmp = os.path.join(work_dir, f"ai_retry_{idx:02d}.jpg")
                    retry_prompt = f"{safe_ai_prompt}. CRITICAL ACCURACY FIX: {fix_hint or 'Single continuous full-bleed theatrical movie frame matching authentic film design.'}"
                    retry_tag = _generate_ai_scene(retry_prompt, retry_tmp, beat_idx=idx, state=state, is_explicit_ai=True, force_flux1=True)
                    if retry_tag and os.path.exists(retry_tmp):
                        os.replace(retry_tmp, ai_tmp)
                        ai_tag = f"{retry_tag}_vfix"

            with _SESSION_DEDUP_LOCK:
                h_ai = _compute_dhash(ai_tmp)
                if h_ai is not None:
                    state.setdefault("session_img_dhashes", []).append(h_ai)
                os.replace(ai_tmp, out_jpg)
            tag = f"{ai_tag}_narration_fallback" if (idx in real_target_indices) else ai_tag
            return idx, out_jpg, False, tag, None

    # 3. Emergency-only fallback (ONLY if Cloudflare AI quota is exhausted)
    unused_pool = _gather_targeted_stills()
    for u_i, (ent_name, u) in enumerate(unused_pool):
        ukey = _still_media_key(u)
        try:
            r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
            if r.status_code != 200 or len(r.content) <= 15000:
                continue
            ws_p = os.path.join(work_dir, f"last_ws_{idx:02d}_{u_i}.jpg")
            tmp_cp = os.path.join(work_dir, f"last_cand_{idx:02d}_{u_i}.jpg")
            if _make_widescreen_preview(r.content, ws_p) and _frame_image_9x16(r.content, tmp_cp, min_w=1000, min_h=540):
                if _try_claim_image(tmp_cp, ukey, ws_preview_path=ws_p, max_dist=15):
                    return idx, out_jpg, False, f"real_emergency:{ent_name}", ukey
        except Exception:
            continue

    from PIL import Image
    Image.new("RGB", (VIDEO_W, VIDEO_H), (12, 14, 22)).save(out_jpg, "JPEG", quality=90)
    return idx, out_jpg, False, "fallback_matte", None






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


UNIVERSE_CTA_THEMES = {
    "mcu":               {"primary": (212, 32, 46),  "accent": (255, 206, 72),  "bg": (22, 12, 18), "label": "F.A.N. • MCU"},
    "harry_potter":      {"primary": (168, 36, 42),  "accent": (240, 194, 72),  "bg": (16, 18, 32), "label": "F.A.N. • WIZARDING"},
    "pixar":             {"primary": (34, 148, 240), "accent": (255, 198, 62),  "bg": (14, 22, 36), "label": "F.A.N. • PIXAR"},
    "disney":            {"primary": (44, 102, 232), "accent": (255, 214, 96),  "bg": (12, 18, 38), "label": "F.A.N. • DISNEY"},
    "spiderverse":       {"primary": (235, 34, 126), "accent": (46, 228, 255),  "bg": (20, 10, 28), "label": "F.A.N. • SPIDER-VERSE"},
    "dreamworks":        {"primary": (48, 176, 86),  "accent": (176, 104, 255), "bg": (14, 24, 22), "label": "F.A.N. • DREAMWORKS"},
    "dcu":               {"primary": (196, 46, 38),  "accent": (245, 178, 46),  "bg": (16, 18, 24), "label": "F.A.N. • DC UNIVERSE"},
    "star_wars":         {"primary": (36, 172, 255), "accent": (255, 62, 62),   "bg": (10, 16, 28), "label": "F.A.N. • STAR WARS"},
    "avatar_pandora":    {"primary": (0, 196, 214),  "accent": (126, 255, 232), "bg": (8, 22, 30),  "label": "F.A.N. • PANDORA"},
    "lotr":              {"primary": (212, 152, 34), "accent": (255, 216, 110), "bg": (22, 18, 12), "label": "F.A.N. • MIDDLE-EARTH"},
    "minecraft":         {"primary": (62, 188, 72),  "accent": (66, 232, 245),  "bg": (16, 24, 18), "label": "F.A.N. • MINECRAFT"},
    "nintendo":          {"primary": (230, 34, 42),  "accent": (255, 214, 54),  "bg": (22, 14, 18), "label": "F.A.N. • NINTENDO"},
    "one_piece":         {"primary": (235, 156, 28), "accent": (58, 192, 255),  "bg": (14, 22, 34), "label": "F.A.N. • GRAND LINE"},
    "demon_slayer":      {"primary": (26, 178, 142), "accent": (255, 118, 42),  "bg": (14, 22, 24), "label": "F.A.N. • DEMON SLAYER"},
    "monsterverse":      {"primary": (0, 178, 255),  "accent": (118, 238, 255), "bg": (10, 18, 30), "label": "F.A.N. • MONSTERVERSE"},
    "sonic":             {"primary": (28, 118, 255), "accent": (255, 212, 46),  "bg": (10, 18, 38), "label": "F.A.N. • SONIC"},
    "atla":              {"primary": (236, 116, 28), "accent": (54, 206, 226),  "bg": (20, 16, 18), "label": "F.A.N. • AIRBENDER"},
    "stranger_things":   {"primary": (226, 26, 44),  "accent": (142, 92, 255),  "bg": (18, 10, 22), "label": "F.A.N. • HAWKINS"},
    "got_westeros":      {"primary": (218, 78, 22),  "accent": (255, 192, 68),  "bg": (22, 14, 12), "label": "F.A.N. • WESTEROS"},
    "wednesday":         {"primary": (142, 64, 232), "accent": (228, 218, 255), "bg": (16, 12, 24), "label": "F.A.N. • NEVERMORE"},
    "dune":              {"primary": (218, 138, 38), "accent": (84, 194, 255),  "bg": (24, 18, 12), "label": "F.A.N. • ARRAKIS"},
    "nostalgia_reboots": {"primary": (44, 178, 112), "accent": (255, 198, 56),  "bg": (14, 24, 20), "label": "F.A.N. • CLASSICS"},
    "default":           {"primary": (232, 34, 52),  "accent": (255, 206, 62),  "bg": (16, 20, 32), "label": "FANS ASSEMBLE NETWORK"},
}


def _fetch_tmdb_logo_png(titles_to_try, work_dir, story_mode=""):
    """Fetch official transparent English movie/series PNG logo strictly matching the primary project (never falls back to Endgame on Doomsday), with optional PART 2/PART 1 badge."""
    from PIL import ImageFilter
    api_key = os.environ.get("TMDB_API_KEY", "").strip()
    if not api_key:
        return None

    def _clean_logo_query(raw):
        t = re.sub(r"#\w+", "", (raw or "")).strip()
        t = re.sub(r"\((?:part\s*[12]|hbo[^)]*)\)", "", t, flags=re.IGNORECASE).strip()
        t = re.sub(r"[^a-zA-Z0-9:\-&'\s\*]", "", t).strip()
        return re.sub(r"\s+", " ", t)

    # Strict: NEVER expand unreleased titles via _resolve_released_tmdb_queries (prevents Endgame logo on Avengers: Doomsday!)
    queries = []
    for raw in titles_to_try:
        # Skip YouTube clickbait titles containing ? or !
        if "?" in (raw or "") or "!" in (raw or ""):
            continue
        t = _clean_logo_query(raw)
        if t and len(t) >= 3 and t not in queries:
            queries.append(t)

    # If primary title is Avengers: Doomsday / Secret Wars, do NOT let older Avengers films override its logo
    primary_low = (queries[0].lower() if queries else "")
    if "doomsday" in primary_low:
        queries = ["Avengers: Doomsday"]
    elif "secret wars" in primary_low:
        queries = ["Avengers: Secret Wars"]

    for q in queries[:3]:
        try:
            sr = requests.get(
                "https://api.themoviedb.org/3/search/multi",
                params={"api_key": api_key, "query": q, "include_adult": "false", "language": "en-US"},
                timeout=(4, 7),
            )
            if sr.status_code != 200:
                continue
            q_norm = re.sub(r"[^a-z0-9]", "", q.lower())
            results = [x for x in sr.json().get("results", []) if x.get("media_type") in ("movie", "tv")]
            results.sort(
                key=lambda x: (
                    1 if re.sub(r"[^a-z0-9]", "", (x.get("title") or x.get("name") or "").lower()) == q_norm else 0,
                    float(x.get("popularity") or 0),
                ),
                reverse=True,
            )
            for hit in results[:2]:
                mid = hit.get("id")
                mtype = hit.get("media_type")
                hit_title = (hit.get("title") or hit.get("name") or "")
                hit_norm = re.sub(r"[^a-z0-9]", "", hit_title.lower())
                if not mid:
                    continue
                # Block obscure low-popularity mismatches (e.g. fan shorts)
                if hit_norm != q_norm and float(hit.get("popularity") or 0) < 8.0:
                    continue
                ir = requests.get(
                    f"https://api.themoviedb.org/3/{mtype}/{mid}/images",
                    params={"api_key": api_key, "include_image_language": "en,null"},
                    timeout=(4, 7),
                )
                if ir.status_code != 200:
                    continue
                logos = [
                    lg for lg in ir.json().get("logos", [])
                    if (lg.get("file_path") or "").lower().endswith(".png")
                ]
                if not logos:
                    continue
                logos.sort(key=lambda x: (1 if x.get("iso_639_1") == "en" else 0, x.get("vote_average", 0), x.get("width", 0)), reverse=True)
                fp = logos[0]["file_path"]
                img_r = requests.get(f"https://image.tmdb.org/t/p/w500{fp}", timeout=(4, 8))
                if img_r.status_code != 200 or len(img_r.content) < 2500:
                    continue
                im = Image.open(io.BytesIO(img_r.content)).convert("RGBA")
                bbox = im.getbbox()
                if bbox:
                    im = im.crop(bbox)
                max_w, max_h = 560, 150
                scale = min(max_w / max(1, im.width), max_h / max(1, im.height))
                nw, nh = max(40, int(im.width * scale)), max(24, int(im.height * scale))
                im = im.resize((nw, nh), Image.Resampling.LANCZOS)

                badge_text = "PART 2" if story_mode == "PART2_RESOLUTION" else ("PART 1" if story_mode == "PART1_CLIFFHANGER" else "")
                badge_h = 58 if badge_text else 0
                pad = 26
                cw = max(nw + pad * 2, 260)
                ch = nh + pad * 2 + badge_h
                canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
                lx = (cw - nw) // 2

                alpha = im.split()[3]
                shadow = Image.new("RGBA", im.size, (0, 0, 0, 215))
                shadow.putalpha(alpha)
                sh_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                sh_layer.paste(shadow, (lx, pad + 6))
                sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=9))
                canvas = Image.alpha_composite(canvas, sh_layer)
                canvas.paste(im, (lx, pad), im)

                if badge_text:
                    d = ImageDraw.Draw(canvas)
                    bf = _load_font(28)
                    tb = d.textbbox((0, 0), badge_text, font=bf)
                    tw, th = tb[2] - tb[0], tb[3] - tb[1]
                    pw, ph = tw + 40, th + 18
                    px0 = (cw - pw) // 2
                    py0 = pad + nh + 12
                    pill_fill = (212, 32, 46, 238) if badge_text == "PART 2" else (18, 24, 38, 225)
                    d.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=18, fill=pill_fill, outline=(255, 212, 74, 245), width=3)
                    d.text((px0 + 20, py0 + 7), badge_text, font=bf, fill=(255, 255, 255, 255))

                out_png = os.path.join(work_dir, "beat0_movie_logo.png")
                canvas.save(out_png)
                print(f"[BEAT0 LOGO] Loaded official TMDB logo for '{hit_title}' ({nw}x{nh}, badge='{badge_text}')", flush=True)
                return out_png
        except Exception as e:
            print(f"[BEAT0 LOGO SKIP] {q}: {e}", flush=True)
            continue
    return None


def _render_cta_overlays(work_dir, dur, cta_fps=20, universe_slug="default"):
    theme = UNIVERSE_CTA_THEMES.get(universe_slug, UNIVERSE_CTA_THEMES["default"])
    p_col = theme["primary"]
    a_col = theme["accent"]
    bg_col = theme["bg"]
    brand_lbl = theme["label"]

    n_frames = max(1, int(math.ceil(dur * cta_fps)))
    like_dir = os.path.join(work_dir, "cta_like")
    comm_dir = os.path.join(work_dir, "cta_comment")
    sub_dir = os.path.join(work_dir, "cta_sub")
    os.makedirs(like_dir, exist_ok=True)
    os.makedirs(comm_dir, exist_ok=True)
    os.makedirs(sub_dir, exist_ok=True)

    f_pill = _load_font(32)
    f_sub = _load_font(40)
    f_tag = _load_font(22)

    lw, lh = 360, 200
    cw, ch = 430, 200
    sw, sh = 740, 235
    blank_like = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
    blank_comm = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    blank_sub = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))

    for i in range(n_frames):
        t = i / float(cta_fps)
        p = min(1.0, t / max(0.5, dur))

        # 1. UNIVERSE-THEMED LIKE POINTER (0.02..0.38)
        like_path = os.path.join(like_dir, f"f_{i:04d}.png")
        if 0.02 <= p <= 0.38:
            im = Image.new("RGBA", (lw, lh), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            in_prog = min(1.0, (p - 0.02) / 0.09)
            slide_x = int(-80 * ((1.0 - in_prog) ** 3))
            nudge = int(16 * math.sin(((p - 0.14) / 0.11) * math.pi)) if 0.14 <= p <= 0.25 else 0

            if 0.15 <= p <= 0.34:
                rip_u = (p - 0.15) / 0.19
                for ring_off in (0.0, 0.28):
                    ru = max(0.0, min(1.0, (rip_u - ring_off) / 0.72))
                    if ru > 0.0:
                        rad = int(14 + 46 * ru)
                        ra = int(240 * (1.0 - ru))
                        cx, cy = 320, 100
                        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(*a_col, ra), width=5)

            px0, py0 = 28 + slide_x + nudge, 64
            px1, py1 = 262 + slide_x + nudge, 136
            d.rounded_rectangle([px0 - 3, py0 - 3, px1 + 3, py1 + 3], radius=38, fill=(*p_col, 70))
            d.rounded_rectangle([px0, py0, px1, py1], radius=36, fill=(*bg_col, 240), outline=(*p_col, 255), width=4)
            # Glowing thumbs/heart icon circle
            d.ellipse([px0 + 16, py0 + 16, px0 + 54, py0 + 54], fill=(*p_col, 255))
            d.polygon([(px0 + 29, py0 + 25), (px0 + 46, py0 + 35), (px0 + 29, py0 + 45)], fill=(255, 255, 255, 255))
            d.text((px0 + 70, py0 + 16), "LIKE", font=f_pill, fill=(255, 255, 255, 255))
            ax = px1 + 10
            d.polygon([(ax, 76), (ax + 42, 100), (ax, 124), (ax + 10, 100)], fill=(*a_col, 250), outline=(*p_col, 255))

            fade = 1.0
            if p < 0.07:
                fade = (p - 0.02) / 0.05
            elif p > 0.31:
                fade = max(0.0, (0.38 - p) / 0.07)
            _scale_alpha(im, fade).save(like_path, compress_level=1)
        else:
            blank_like.save(like_path, compress_level=1)

        # 2. UNIVERSE-THEMED COMMENT POINTER WITH ANIMATED TYPING DOTS (0.30..0.66)
        comm_path = os.path.join(comm_dir, f"f_{i:04d}.png")
        if 0.30 <= p <= 0.66:
            im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            in_prog = min(1.0, (p - 0.30) / 0.09)
            slide_x = int(-85 * ((1.0 - in_prog) ** 3))
            nudge = int(16 * math.sin(((p - 0.42) / 0.11) * math.pi)) if 0.42 <= p <= 0.53 else 0

            if 0.43 <= p <= 0.61:
                rip_u = (p - 0.43) / 0.18
                for ring_off in (0.0, 0.28):
                    ru = max(0.0, min(1.0, (rip_u - ring_off) / 0.72))
                    if ru > 0.0:
                        rad = int(14 + 46 * ru)
                        ra = int(240 * (1.0 - ru))
                        cx, cy = 390, 100
                        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(*p_col, ra), width=5)

            px0, py0 = 24 + slide_x + nudge, 64
            px1, py1 = 334 + slide_x + nudge, 136
            d.rounded_rectangle([px0 - 3, py0 - 3, px1 + 3, py1 + 3], radius=38, fill=(*a_col, 65))
            d.rounded_rectangle([px0, py0, px1, py1], radius=36, fill=(*bg_col, 240), outline=(*a_col, 255), width=4)
            # Speech bubble icon with bouncing typing dots
            bx, by = px0 + 16, py0 + 16
            d.rounded_rectangle([bx, by, bx + 42, by + 32], radius=12, fill=(*a_col, 255))
            d.polygon([(bx + 10, by + 30), (bx + 6, by + 41), (bx + 20, by + 31)], fill=(*a_col, 255))
            for k in range(3):
                bob = int(3.0 * math.sin((p * 34.0) + k * 1.4))
                dx = bx + 11 + k * 10
                dy = by + 16 + bob
                d.ellipse([dx - 3, dy - 3, dx + 3, dy + 3], fill=(*bg_col, 255))
            d.text((px0 + 70, py0 + 16), "COMMENT", font=f_pill, fill=(255, 255, 255, 255))
            ax = px1 + 10
            d.polygon([(ax, 76), (ax + 42, 100), (ax, 124), (ax + 10, 100)], fill=(*p_col, 250), outline=(*a_col, 255))

            fade = 1.0
            if p < 0.35:
                fade = (p - 0.30) / 0.05
            elif p > 0.59:
                fade = max(0.0, (0.66 - p) / 0.07)
            _scale_alpha(im, fade).save(comm_path, compress_level=1)
        else:
            blank_comm.save(comm_path, compress_level=1)

        # 3. UNIVERSE-THEMED SUBSCRIBE (F.A.N.) -> SUBSCRIBED + RINGING BELL (0.54..1.00)
        sub_path = os.path.join(sub_dir, f"f_{i:04d}.png")
        if p >= 0.54:
            im = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)

            in_u = min(1.0, (p - 0.54) / 0.11)
            dy = int(72 * ((1.0 - in_u) ** 3))

            clicked = p >= 0.76
            pressing = 0.73 <= p <= 0.79
            shrink = 6 if pressing else 0

            # Universe mini-badge above subscribe pill
            tb_tag = d.textbbox((0, 0), brand_lbl, font=f_tag)
            ttw = tb_tag[2] - tb_tag[0]
            tx0 = (sw - ttw) // 2 - 20
            tx1 = (sw + ttw) // 2 + 20
            d.rounded_rectangle([tx0, 12 + dy, tx1, 46 + dy], radius=16, fill=(*bg_col, 232), outline=(*a_col, 230), width=2)
            d.text(((sw - ttw) // 2, 17 + dy), brand_lbl, font=f_tag, fill=(*a_col, 255))

            bx0, by0 = 110 + shrink, 58 + dy + shrink // 2
            bx1, by1 = 630 - shrink, 162 + dy - shrink // 2

            # Outer universe glow + drop shadow
            d.rounded_rectangle([bx0 - 6, by0 - 6, bx1 + 6, by1 + 6], radius=54, fill=(*p_col, 72))
            d.rounded_rectangle([bx0 + 4, by0 + 8, bx1 + 4, by1 + 8], radius=50, fill=(0, 0, 0, 145))

            if not clicked:
                d.rounded_rectangle([bx0, by0, bx1, by1], radius=50, fill=(*p_col, 252), outline=(*a_col, 240), width=4)
                txt = "SUBSCRIBE TO F.A.N."
                tb = d.textbbox((0, 0), txt, font=f_sub)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                d.text(((bx0 + bx1 - tw) // 2, (by0 + by1 - th) // 2 - 5), txt, font=f_sub, fill=(255, 255, 255, 255))
            else:
                d.rounded_rectangle([bx0, by0, bx1, by1], radius=50, fill=(*bg_col, 250), outline=(*a_col, 245), width=4)
                txt = "SUBSCRIBED"
                tb = d.textbbox((0, 0), txt, font=f_sub)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                d.text((bx0 + 68, (by0 + by1 - th) // 2 - 5), txt, font=f_sub, fill=(255, 255, 255, 255))

                bell_cx = bx1 - 74
                bell_cy = (by0 + by1) // 2
                wiggle = int(5 * math.sin((p - 0.76) * 58.0)) if p < 0.96 else 0
                bell_col = (*a_col, 255)
                d.ellipse([bell_cx - 16 + wiggle, bell_cy - 22, bell_cx + 16 + wiggle, bell_cy + 10], fill=bell_col)
                d.rectangle([bell_cx - 18 + wiggle, bell_cy - 4, bell_cx + 18 + wiggle, bell_cy + 13], fill=bell_col)
                d.rounded_rectangle([bell_cx - 24 + wiggle, bell_cy + 10, bell_cx + 24 + wiggle, bell_cy + 18], radius=4, fill=bell_col)
                d.ellipse([bell_cx - 6, bell_cy + 17, bell_cx + 6, bell_cy + 27], fill=bell_col)
                if 0.77 <= p <= 0.98:
                    arc_a = int(245 * (1.0 - max(0.0, (p - 0.85) / 0.13)))
                    d.arc([bell_cx - 34, bell_cy - 26, bell_cx + 34, bell_cy + 26], start=145, end=215, fill=(*a_col, arc_a), width=4)
                    d.arc([bell_cx - 34, bell_cy - 26, bell_cx + 34, bell_cy + 26], start=325, end=35, fill=(*a_col, arc_a), width=4)

            if 0.74 <= p <= 0.90:
                ru = (p - 0.74) / 0.16
                rad = int(14 + 54 * ru)
                ra = int(240 * (1.0 - ru))
                cx, cy = 370, 110 + dy
                d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=(*a_col, ra), width=5)

            if 0.60 <= p <= 0.90:
                move_u = min(1.0, (p - 0.60) / 0.13)
                ease = 1.0 - ((1.0 - move_u) ** 3)
                cur_x = int(595 - 225 * ease)
                cur_y = int(195 - 85 * ease) + dy + (4 if pressing else 0)
                c_alpha = 255 if p < 0.82 else int(255 * max(0.0, (0.90 - p) / 0.08))
                _draw_cursor(d, cur_x, cur_y, alpha=c_alpha)

            fade = min(1.0, (p - 0.54) / 0.06)
            _scale_alpha(im, fade).save(sub_path, compress_level=1)
        else:
            blank_sub.save(sub_path, compress_level=1)

    return os.path.join(like_dir, "f_%04d.png"), os.path.join(comm_dir, "f_%04d.png"), os.path.join(sub_dir, "f_%04d.png"), cta_fps


def _write_cta_sfx_wavs(work_dir):
    sr = 44100
    like_wav = os.path.join(work_dir, "sfx_like.wav")
    comm_wav = os.path.join(work_dir, "sfx_comment.wav")
    sub_wav = os.path.join(work_dir, "sfx_sub.wav")

    # 1. Crisp LIKE pop
    n1 = int(sr * 0.12)
    frames1 = bytearray()
    for i in range(n1):
        t = i / float(sr)
        env = math.exp(-t * 34.0) * min(1.0, t / 0.004)
        freq = 520.0 + 420.0 * math.exp(-t * 45.0)
        val = int(max(-32767, min(32767, 15000 * env * math.sin(2.0 * math.pi * freq * t))))
        frames1.extend(struct.pack("<h", val))
    with wave.open(like_wav, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(bytes(frames1))

    # 2. Double-bubble COMMENT chime
    nc = int(sr * 0.24)
    framesc = bytearray()
    for i in range(nc):
        t = i / float(sr)
        sig = 0.0
        if t < 0.09:
            sig += 0.55 * math.exp(-t * 32.0) * math.sin(2.0 * math.pi * (640.0 + 220.0 * t * 10.0) * t)
        if t >= 0.07:
            dt = t - 0.07
            sig += 0.65 * math.exp(-dt * 24.0) * math.sin(2.0 * math.pi * (880.0 + 260.0 * dt * 8.0) * dt)
        val = int(max(-32767, min(32767, 14500 * sig)))
        framesc.extend(struct.pack("<h", val))
    with wave.open(comm_wav, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(bytes(framesc))

    # 3. SUBSCRIBE click + ringing bell chime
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
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr); wf.writeframes(bytes(frames2))

    return like_wav, comm_wav, sub_wav


def _render_marvel_stinger_segment(work_dir, dur, split_s, state, out_mp4):
    """Render the Endgame Steve Rogers 'Fans... Assemble...' stinger right after the CTA beat on Marvel shorts."""
    from PIL import ImageFilter
    bucket_name = os.environ.get("GCS_CLIP_BUCKET", "versewatch-clips-yt-shorts-auto-hub").strip()
    bg_path, is_vid = None, False

    # Tier 1: Custom GCS Endgame 'Avengers Assemble' video clip or still
    if bucket_name:
        try:
            from google.cloud import storage
            bucket = storage.Client().bucket(bucket_name)
            for cand in (
                "stingers/steve_rogers_outro_with_audio.mp4",
                "stingers/steve_rogers_outro.mp4",
                "stingers/steve_rogers_outro.mov",
                "stingers/steve_rogers_outro.jpg",
                "stingers/steve_rogers_outro.png",
            ):
                blob = bucket.blob(cand)
                if blob.exists():
                    ext = os.path.splitext(cand)[1].lower()
                    bg_path = os.path.join(work_dir, f"steve_custom{ext}")
                    blob.download_to_filename(bg_path)
                    is_vid = ext in (".mp4", ".mov")
                    print(f"[MARVEL STINGER VISUAL] Loaded gs://{bucket_name}/{cand}", flush=True)
                    break
        except Exception as e:
            print(f"[MARVEL STINGER GCS VISUAL SKIP] {e}", flush=True)

    # Tier 2: Vision-verified real TMDB still of Steve Rogers (Endgame first, then Winter Soldier)
    if not bg_path:
        for ent in ("Captain America: The First Avenger", "Captain America: The Winter Soldier"):
            try:
                assets = _fetch_tmdb_assets_for_entity(ent)
                stills = assets.get("stills", [])[:6]
                cands = []
                for k, u in enumerate(stills):
                    try:
                        rr = requests.get(u, timeout=(4, 7))
                        if rr.status_code == 200 and len(rr.content) > 15000:
                            cp = os.path.join(work_dir, f"steve_{ent[:3].lower()}_{k}.jpg")
                            _frame_image_9x16(rr.content, cp)
                            cands.append(cp)
                    except Exception:
                        continue
                if cands:
                    picked = _vision_pick_best_image(
                        cands, "Steve Rogers Captain America",
                        "Steve Rogers Captain America in Avengers Endgame ready for battle saying Avengers Assemble", state, min_score=6
                    )
                    if isinstance(picked, (tuple, list)) and picked:
                        picked = picked[0]
                    if isinstance(picked, int) and not isinstance(picked, bool) and 0 <= picked < len(cands):
                        bg_path = cands[picked]
                    elif isinstance(picked, str) and os.path.exists(picked):
                        bg_path = picked
                    if bg_path:
                        print(f"[MARVEL STINGER VISUAL] Loaded Vision-verified TMDB frame ({ent}): {os.path.basename(bg_path)}", flush=True)
                        break
            except Exception as e:
                print(f"[MARVEL STINGER TMDB SKIP] {ent}: {e}", flush=True)

    # Tier 3: Dramatic battle-scarred Captain America vibranium shield fallback (guaranteed file on disk)
    if not bg_path or not os.path.exists(bg_path):
        bg_path = os.path.join(work_dir, "steve_shield_fallback.jpg")
        flux_ok = None
        try:
            flux_ok = _call_cf_flux_v18_1(
                "epic live-action Avengers Endgame close-up of Captain America's battle-scarred cracked vibranium star shield resting on stormy dark battlefield ground with glowing golden dimensional portal sparks drifting through rain and smoke, IMAX anamorphic lens, dramatic crimson and gold rim lighting, no text",
                bg_path, state=state
            )
        except Exception as e:
            print(f"[MARVEL STINGER FLUX SKIP] {e}", flush=True)
        if flux_ok and os.path.exists(bg_path) and os.path.getsize(bg_path) > 5000:
            print("[MARVEL STINGER VISUAL] Generated Endgame vibranium shield fallback frame", flush=True)
        else:
            tmdb_backup = next(
                (os.path.join(work_dir, fn) for fn in sorted(os.listdir(work_dir)) if fn.startswith("steve_") and fn.endswith(".jpg")),
                None,
            )
            if tmdb_backup and os.path.exists(tmdb_backup) and os.path.getsize(tmdb_backup) > 5000:
                bg_path = tmdb_backup
                print(f"[MARVEL STINGER VISUAL] Used TMDB backup frame: {os.path.basename(bg_path)}", flush=True)
            else:
                im_fb = Image.new("RGB", (VIDEO_W, VIDEO_H), (14, 16, 28))
                im_fb.save(bg_path, quality=92)
                print("[MARVEL STINGER VISUAL] Used dark canvas fallback frame", flush=True)

    p1_png = os.path.join(work_dir, "stinger_p1.png")
    p2_png = os.path.join(work_dir, "stinger_p2.png")
    f_big = _load_font(104)
    f_sub_brand = _load_font(30)

    def _draw_glow_text(base_im, text, y_pos, font, fill_col, glow_col):
        d_tmp = ImageDraw.Draw(base_im)
        tb = d_tmp.textbbox((0, 0), text, font=font)
        tw = tb[2] - tb[0]
        tx = (VIDEO_W - tw) // 2
        glow = Image.new("RGBA", base_im.size, (0, 0, 0, 0))
        dg = ImageDraw.Draw(glow)
        dg.text((tx, y_pos), text, font=font, fill=(*glow_col, 225))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=14))
        base_im = Image.alpha_composite(base_im, glow)
        d_fin = ImageDraw.Draw(base_im)
        d_fin.text((tx + 4, y_pos + 5), text, font=font, fill=(0, 0, 0, 235))
        d_fin.text((tx, y_pos), text, font=font, fill=(*fill_col, 255))
        return base_im

    ov1 = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    d1 = ImageDraw.Draw(ov1)
    for y in range(1180, VIDEO_H, 4):
        u = (y - 1180) / float(VIDEO_H - 1180)
        d1.rectangle([0, y, VIDEO_W, min(VIDEO_H, y + 4)], fill=(6, 8, 16, int(210 * (u ** 1.2))))
    ov1 = _draw_glow_text(ov1, "FANS...", 1290, f_big, (255, 255, 255), (212, 32, 46))
    ov1.save(p1_png)

    ov2 = Image.new("RGBA", (VIDEO_W, VIDEO_H), (0, 0, 0, 0))
    ov2 = _draw_glow_text(ov2, "ASSEMBLE.", 1410, f_big, (255, 212, 74), (225, 42, 48))
    ov2 = _draw_glow_text(ov2, "FANS ASSEMBLE NETWORK  •  F.A.N.", 1555, f_sub_brand, (235, 240, 252), (0, 0, 0))
    ov2.save(p2_png)

    nf_s = max(1, int(round(dur * FPS)))
    inputs = ["-i", bg_path, "-loop", "1", "-t", f"{dur:.3f}", "-i", p1_png, "-loop", "1", "-t", f"{dur:.3f}", "-i", p2_png]
    if is_vid:
        base_f = (
            f"[0:v]setpts=PTS-STARTPTS,fps={FPS},"
            f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=increase,crop={VIDEO_W}:{VIDEO_H},"
            f"tpad=stop_mode=clone:stop_duration=4,fade=t=in:st=0:d=0.18,setsar=1,format=rgba[base]"
        )
    else:
        base_f = f"[0:v]{_motion_expr('zoom_in', nf_s)},fade=t=in:st=0:d=0.18,format=rgba[base]"

    sp = max(0.30, min(dur - 0.35, float(split_s or dur * 0.45)))
    fc = [
        base_f,
        "[base][1:v]overlay=0:0[s1]",
        f"[s1][2:v]overlay=0:0:enable='gte(t,{sp:.3f})'[s2]",
        "[s2]format=yuv420p[vout]",
    ]
    subprocess.run([
        "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[vout]",
        "-r", str(FPS), "-video_track_timescale", "90000",
        "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-crf", "18",
        "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", out_mp4
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_mp4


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
        beats[0]["visual_mode"] = "real_scene"  # Beat 0 hook ALWAYS locked to real TMDB/Wiki still first

    min_ai = min(3, max(2, math.ceil(len(beats) * 0.25)))
    ai_indices = [i for i, b in enumerate(beats) if i > 0 and (b.get("visual_mode") or "").lower() == "ai_scene" and not _is_human_character_beat(b, idx=i)]
    if len(ai_indices) < min_ai:
        for i in reversed(range(1, len(beats))):
            if i not in ai_indices and len(ai_indices) < min_ai and not _is_human_character_beat(beats[i], idx=i):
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
        "hook_ai_left": 0,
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

    _plan_interleaved_ai_slots(beats, fallback_entity, state)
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

    universe_slug = script.get("_universe_slug", "default")
    logo_titles = [
        script.get("_upcoming_title", ""),
        script.get("tmdb_search_title", ""),
        beats[0].get("beat_tmdb_title", "") if beats else "",
    ]
    beat0_logo_png = _fetch_tmdb_logo_png(logo_titles, work_dir, story_mode=script.get("story_mode", ""))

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

        # Frame 0 official movie/series logo overlay (top-center scroll-stopper)
        if idx == 0 and beat0_logo_png:
            inputs.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", beat0_logo_png])
            logo_dur = min(dur, 3.2)
            fade_st = max(0.35, logo_dur - 0.35)
            fc.append(f"[{next_in}:v]format=rgba,fade=t=out:st={fade_st:.3f}:d=0.35:alpha=1[b0logo]")
            fc.append(f"[{curr}][b0logo]overlay=(W-w)/2:1330:enable='lte(t,{logo_dur:.3f})'[clogo]")
            curr = "clogo"
            next_in += 1

        # Universe-themed Like + Comment + Subscribe animations (disabled by default for clean looping)
        _cta_mode = os.getenv("ENABLE_CTA_OVERLAY", "PILLS").strip().upper()
        if idx == last_idx and _cta_mode in ("ON", "PILLS"):
            like_pat, comm_pat, sub_pat, cta_fps = _render_cta_overlays(
                work_dir, dur, cta_fps=20, universe_slug=universe_slug
            )
            if _cta_mode == "ON":
                scrim_png = os.path.join(work_dir, "cta_scrim.png")
                _render_cta_bottom_scrim(scrim_png)
                inputs.extend([
                    "-loop", "1", "-t", f"{dur:.3f}", "-i", scrim_png,
                    "-framerate", str(cta_fps), "-i", like_pat,
                    "-framerate", str(cta_fps), "-i", comm_pat,
                    "-framerate", str(cta_fps), "-i", sub_pat,
                ])
                fc.append(f"[{curr}][{next_in}:v]overlay=0:0[cs]")
                fc.append(f"[cs][{next_in + 1}:v]overlay=575:875:eof_action=pass[ct1]")
                fc.append(f"[ct1][{next_in + 2}:v]overlay=505:1055:eof_action=pass[ct2]")
                fc.append(f"[ct2][{next_in + 3}:v]overlay=170:1295:eof_action=pass[ct3]")
                curr = "ct3"
            else:
                # Silent LIKE + COMMENT pills only (no scrim, no Subscribe banner, clean loop)
                inputs.extend([
                    "-framerate", str(cta_fps), "-i", like_pat,
                    "-framerate", str(cta_fps), "-i", comm_pat,
                ])
                fc.append(f"[{curr}][{next_in}:v]overlay=575:875:eof_action=pass[ct1]")
                fc.append(f"[ct1][{next_in + 1}:v]overlay=505:1055:eof_action=pass[ct2]")
                curr = "ct2"

        fc.append(f"[{curr}]format=yuv420p[vout]")
        subprocess.run([
            "ffmpeg", "-y", *inputs, "-filter_complex", ";".join(fc), "-map", "[vout]",
            "-r", str(FPS), "-video_track_timescale", "90000",
            "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-t", f"{dur:.3f}", seg_mp4
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seg_paths.append(seg_mp4)

    # Marvel-exclusive Steve Rogers "Fans... Assemble..." stinger right after the CTA beat
    stinger_info = script.get("_marvel_stinger") or {}
    if os.getenv("ENABLE_MARVEL_STINGER", "OFF").strip().upper() == "ON" and script.get("_is_marvel") and float(stinger_info.get("dur") or 0.0) > 0.4:
        stinger_mp4 = os.path.join(work_dir, "seg_marvel_stinger.mp4")
        _render_marvel_stinger_segment(
            work_dir, float(stinger_info["dur"]), float(stinger_info.get("split_s") or 1.0), state, stinger_mp4
        )
        seg_paths.append(stinger_mp4)

    concat_txt = os.path.join(work_dir, "vid_concat.txt")
    with open(concat_txt, "w", encoding="utf-8") as vf:
        for sp in seg_paths:
            vf.write(f"file '{sp}'\n")

    sfx_ok = False
    if os.getenv("ENABLE_CTA_OVERLAY", "OFF").strip().upper() == "ON":
        try:
            like_wav, comm_wav, sub_wav = _write_cta_sfx_wavs(work_dir)
            cta_start = sum(beat_durs[:-1]) if len(beat_durs) > 1 else 0.0
            last_dur = beat_durs[-1] if beat_durs else 3.0
            like_ms = max(0, int(round((cta_start + last_dur * 0.17) * 1000)))
            comm_ms = max(0, int(round((cta_start + last_dur * 0.45) * 1000)))
            sub_ms = max(0, int(round((cta_start + last_dur * 0.76) * 1000)))
            afc = (
                f"[2:a]aformat=channel_layouts=stereo,volume=0.28,adelay={like_ms}|{like_ms}[s1];"
                f"[3:a]aformat=channel_layouts=stereo,volume=0.28,adelay={comm_ms}|{comm_ms}[s2];"
                f"[4:a]aformat=channel_layouts=stereo,volume=0.26,adelay={sub_ms}|{sub_ms}[s3];"
                f"[1:a][s1][s2][s3]amix=inputs=4:duration=first:dropout_transition=0:normalize=0[aout]"
            )
            subprocess.run([
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_txt,
                "-i", mixed_m4a, "-i", like_wav, "-i", comm_wav, "-i", sub_wav,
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

    print(f"[TIMING] total_video_compose={time.time() - t0:.1f}s | cta_sfx={sfx_ok} | logo={bool(beat0_logo_png)} | universe={universe_slug}", flush=True)
    return visual_report, real_pct, ai_pct, newly_used_media
