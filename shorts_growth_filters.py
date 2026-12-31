import json
import re
from pathlib import Path

# Strict 5 Core + 2 Event-Only franchise keyword whitelist for RSS ingestion
ACTIVE_FRANCHISE_KEYWORDS = {
    "mcu": [
        "marvel", "mcu", "avengers", "doomsday", "secret wars", "doctor doom",
        "spider-man", "spiderman", "brand new day", "x-men", "xmen", "wolverine",
        "deadpool", "fantastic four", "mister sinister", "sentry", "thunderbolts",
        "loki", "scarlet witch", "daredevil", "friendly neighborhood spider-man",
    ],
    "monsterverse": [
        "godzilla", "kong", "monsterverse", "spacegodzilla", "supernova",
        "hollow earth", "monarch", "ghidorah", "destoroyah", "titan",
    ],
    "dune": [
        "dune", "arrakis", "paul atreides", "fremen", "sandworm", "messiah",
        "golden path", "leto ii", "bene gesserit", "villeneuve",
    ],
    "harry_potter": [
        "harry potter", "hogwarts", "wizarding world", "voldemort",
        "dumbledore", "slytherin", "chamber of secrets", "hbo harry potter",
    ],
    "spider_verse": [
        "spider-verse", "spiderverse", "miles morales", "prowler miles",
        "miguel o'hara", "beyond the spider-verse", "earth 42", "earth-42",
    ],
    "star_wars": [
        "star wars", "starfighter", "mandalorian", "grogu", "ahsoka",
        "jedi", "sith", "darth vader", "skywalker", "thrawn",
    ],
    "dcu": [
        "dcu", "dc studios", "james gunn", "superman", "man of tomorrow",
        "the batman", "supergirl", "green lantern", "lanterns", "brainiac",
    ],
    "sonic": [
        "sonic", "sonic 4", "metal sonic", "amy rose", "robotnik", "shadow the hedgehog", "chaos emerald",
    ],
    "one_piece": [
        "one piece", "the one piece", "luffy", "void century", "poneglyph", "joy boy", "imu", "straw hat",
    ],
    "got": [
        "game of thrones", "westeros", "knight of the seven kingdoms", "targaryen", "blackfyre", "dunk and egg",
    ],
}


def match_active_franchise(title: str, summary: str = "") -> str | None:
    """Return matched active franchise key if RSS article is on-topic, else None."""
    blob = f"{title} {summary}".lower()
    for franchise, keywords in ACTIVE_FRANCHISE_KEYWORDS.items():
        if any(re.search(r"\b" + re.escape(kw) + r"\b", blob) for kw in keywords):
            return franchise
    return None


def clean_short_title(title: str, max_len: int = 58) -> str:
    """Strip #Shorts and (Part 1)/(Part 2) tags and keep hook-first under 58 chars."""
    t = re.sub(r"\s*\(\s*part\s*\d+\s*\)", "", title or "", flags=re.IGNORECASE)
    t = re.sub(r"\s*#shorts?\b", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s{2,}", " ", t).strip(" -|:")
    if len(t) > max_len:
        t = t[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,:-")
    return t


def build_bible_flux_prompt(
    scene_prompt: str,
    franchise_hint: str = "",
    bible_path: str = "character_bible.json",
) -> str:
    """Apply positive-only 18-universe style lock + character visuals to a Shorts Flux prompt."""
    p = Path(bible_path)
    if not p.exists():
        return scene_prompt
    bible = json.loads(p.read_text(encoding="utf-8"))
    low_ctx = f"{franchise_hint} {scene_prompt}".lower().replace("_", " ").replace("-", " ")
    scan_order = ["spider_verse", "harry_potter", "monsterverse", "dune", "dcu", "star_wars", "mcu", "sonic", "one_piece", "got"] + [k for k in bible if k not in ("spider_verse", "harry_potter", "monsterverse", "dune", "dcu", "star_wars", "mcu", "sonic", "one_piece", "got")]
    ukey = None
    for k in scan_order:
        if k in bible and any(
            re.search(r"\b" + re.escape(a.lower().replace("_", " ").replace("-", " ")) + r"\b", low_ctx)
            for a in bible[k].get("aliases", [])
        ):
            ukey = k
            break

    udata = bible.get(ukey, {}) if ukey else {}
    style_lock = udata.get(
        "style_lock",
        "IMAX vertical 9:16 theatrical cinema still, dramatic volumetric lighting, 35mm film grain",
    )
    guardrails = udata.get("guardrails", "")
    matched, used = [], set()
    low_scene = scene_prompt.lower()
    if udata:
        items = sorted(
            [(tr, ck, cd["visual"]) for ck, cd in udata.get("characters", {}).items() for tr in cd.get("triggers", [])],
            key=lambda x: len(x[0]),
            reverse=True,
        )
        for tr, ck, vis in items:
            if ck in used or len(matched) >= 2:
                continue
            if re.search(r"\b" + re.escape(tr.lower()) + r"\b", low_scene):
                used.add(ck)
                matched.append(f"{ck.title()} ({vis})")

    parts = [style_lock, scene_prompt.strip().rstrip(".")]
    if matched:
        parts.append("Accurate character appearances: " + "; ".join(matched))
    if guardrails:
        parts.append(guardrails)
    parts.append("vertical 9:16 composition, pure wordless visual frame, blank unlabelled surfaces, zero typography, zero watermarks")
    return ". ".join(parts)
