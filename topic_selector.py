import os
import re
import html
import random
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
import google.auth
from googleapiclient.discovery import build

IST = ZoneInfo("Asia/Kolkata")
CONTROL_SHEET_ID = os.environ["SPREADSHEET_ID"]
UNIVERSES_SHEET_ID = os.environ.get("UNIVERSES_SHEET_ID", CONTROL_SHEET_ID)

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Frame616Bot/3.3)",
    "Accept": "application/json, text/xml, application/rss+xml, */*",
}

TRADE_RSS_FEEDS = [
    ("Variety", "https://variety.com/v/film/feed/"),
    ("IGN", "https://feeds.feedburner.com/ign/movies-articles"),
    ("Deadline", "https://deadline.com/feed/"),
    ("Hollywood Reporter", "https://www.hollywoodreporter.com/c/movies/movie-news/feed/"),
]

REDDIT_SUBS = ["MarvelStudiosSpoilers", "FanTheories", "MovieDetails"]

MARVEL_KEYWORDS = (
    "marvel", "mcu", "avengers", "spider-man", "spider-verse", "x-men",
    "deadpool", "venom", "fantastic four", "daredevil", "loki", "doomsday",
    "secret wars", "thunderbolts", "sentry", "shang-chi", "doctor strange",
)

# Strictly for Slot 616 (6:16 PM IST — Earth-616 Marvel slot)
MARVEL_PRIORITY_POOL = [
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Avengers: Endgame",
     "Why Robert Downey Jr.'s Doctor Doom wears Tony Stark's face and how Endgame's time heist created his variant"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Loki",
     "How Doctor Doom plans to hijack Loki's Yggdrasil timeline tree to forge Battleworld"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Doctor Strange in the Multiverse of Madness",
     "Clea's incursion warning to Doctor Strange and how it triggers the opening battle of Doomsday"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Shang-Chi and the Legend of the Ten Rings",
     "The hidden beacon inside Shang-Chi's Ten Rings and Ms. Marvel's bangles signaling Doom's arrival"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "The Marvels",
     "Monica Rambeau trapped in the X-Men universe with Beast and Binary setting up the Earth-616 collision"),
    ("Marvel Cinematic Universe (MCU)", "Spider-Man: Brand New Day", "Jul 2026", "Spider-Man: No Way Home",
     "The forgotten Venom symbiote drop from No Way Home bonding to Peter Parker right before Doomsday"),
    ("Marvel Cinematic Universe (MCU)", "Spider-Man: Brand New Day", "Jul 2026", "Spider-Man: No Way Home",
     "The hidden loophole in Doctor Strange's memory spell that lets MJ or the Avengers remember Peter"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Deadpool & Wolverine",
     "The Anchor Being rule from Deadpool & Wolverine and who Earth-616's true Anchor Being really is"),
    ("Marvel Cinematic Universe (MCU)", "Fantastic Four: First Steps", "2025-2026", "Avengers: Infinity War",
     "How the Fantastic Four escape Galactus on Earth-828 and cross straight into Earth-616"),
    ("Marvel Cinematic Universe (MCU)", "Thunderbolts* / New Avengers", "2025-2026", "Avengers: Endgame",
     "Why Sentry's Void shadow powers could be the only weapon capable of stopping Doctor Doom"),
]

# Strictly for Slot A113 (1:13 AM IST — 100% Non-Marvel global franchises)
NON_MARVEL_FALLBACK_POOL = [
    ("Dune Universe", "Dune: Part Three (Messiah)", "Dec 2026", "Dune: Part Two",
     "Why Paul Atreides rejects the true Golden Path in Dune Messiah and the terrifying cost his son must pay"),
    ("Wizarding World", "Harry Potter (HBO Series)", "2027", "Harry Potter and the Philosopher's Stone",
     "Book-accurate lore details cut from the original Harry Potter films that the HBO reboot can finally reveal"),
    ("DC Universe (DCU)", "The Batman Part II", "2027", "The Batman",
     "How the flood in Gotham from The Batman sets up the Court of Owls hiding behind Wayne family history"),
    ("Star Wars", "The Mandalorian & Grogu", "2026", "The Mandalorian",
     "How the Mythosaur beneath Mandalore connects Grogu's training to the future of the Jedi Order"),
    ("Stranger Things", "Stranger Things Universe", "2026", "Stranger Things",
     "Why the Upside Down stayed frozen on November 6, 1983 and what Vecna was actually hiding in Hawkins"),
    ("Game of Thrones / Westeros", "House of the Dragon Season 3", "2026", "House of the Dragon",
     "The hidden Targaryen prophecy carved into the Valyrian dagger and why Aegon's Dream doomed their dynasty"),
    ("Avatar", "Avatar: Fire and Ash", "Dec 2025", "Avatar: The Way of Water",
     "Why the Ash People reject Eywa on Pandora and how their rebellion changes Kiri's true origin"),
    ("Middle-earth", "The Lord of the Rings: The Hunt for Gollum", "2027", "The Lord of the Rings: The Fellowship of the Ring",
     "The missing seventeen years between Bilbo's party and Frodo leaving the Shire when Aragorn tracked Gollum"),
]

ENHANCED_CONTENT_PROMPT = (
    "Decode real, verifiable hidden details, post-credits clues, and canon movie/series scenes, "
    "then escalate them into gripping, high-curiosity theories. Split content 50/50: 100% Marvel in the 6:16 PM IST "
    "(Earth-616) slot anchored on Avengers: Doomsday and upcoming MCU phases, and 100% non-Marvel global franchises "
    "(Dune, Harry Potter, DCU, Star Wars, Stranger Things, Westeros, Avatar, Anime) in the 1:13 AM IST (A113) slot. "
    "NEVER invent fake scenes, fake Episode 1 moments, fake runes, or fake post-credit scenes for unreleased titles—"
    "anchor every claim in verifiable released canon and label theories clearly as speculation."
)

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "says", "said", "will", "just", "more", "than", "new", "movie", "series",
    "theory", "secret", "hidden", "leak", "rumor", "part", "shorts", "what", "why",
    "how", "could", "would", "about", "first", "official", "trailer", "season",
    "marvel", "avengers", "doomsday", "mcu", "cinematic", "universe", "actually",
}

STORY_QUEUE_HEADERS = [
    "Series_ID", "Franchise", "Part1_Title", "Part1_Cliffhanger_Hook",
    "Part2_Resolution_Notes", "Status", "Created_Timestamp"
]


def is_marvel_franchise(text):
    blob = (text or "").lower()
    return any(k in blob for k in MARVEL_KEYWORDS)


def get_sheets_service():
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def update_enhanced_config(sheets_svc):
    config_rows = [
        ["Setting", "Value"],
        ["CONTENT_PROMPT", ENHANCED_CONTENT_PROMPT],
        ["LANGUAGE_CODE", "en-US"],
        ["VOICE_NARRATOR", "en-US-Chirp3-HD-Charon"],
        ["VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Puck"],
        ["MARVEL_WEIGHT_PCT", "50"],
        ["CLIFFHANGER_MODE", "AUTO"],
        ["MUSIC_MODE", "ROYALTY_FREE"],
        ["STATUS", "ACTIVE"],
    ]
    sheets_svc.spreadsheets().values().update(
        spreadsheetId=CONTROL_SHEET_ID, range="Config!A1:B9",
        valueInputOption="RAW", body={"values": config_rows}
    ).execute()


def detect_music_theme(franchise, title):
    blob = f"{franchise} {title}".lower()
    if any(k in blob for k in ("marvel", "mcu", "avengers", "doom", "spider", "loki", "dc", "batman", "superman")):
        return "marvel_epic"
    if any(k in blob for k in ("dragon", "westeros", "throne", "lord of the rings", "rings of power", "gollum")):
        return "dragon_fantasy"
    if any(k in blob for k in ("harry potter", "wizarding", "hogwarts", "pixar", "disney", "frozen", "shrek")):
        return "wizarding_magic"
    if any(k in blob for k in ("dune", "star wars", "avatar", "mandalorian")):
        return "dune_scifi"
    return "mystery_dark"


def _find_header_row(rows, target_col="universe / franchise"):
    for idx, row in enumerate(rows[:18]):
        normalized = [str(c).strip().lower() for c in row]
        if target_col in normalized:
            return idx, {str(c).strip(): ci for ci, c in enumerate(row) if str(c).strip()}
    return None, {}


def _get_cell(row, col_map, *names):
    for name in names:
        for k, idx in col_map.items():
            if k.lower() == name.lower() and idx < len(row):
                return str(row[idx]).strip()
    return ""


def load_universe_strategy_tables(sheets_svc):
    val_ranges = []
    for sid in (CONTROL_SHEET_ID, UNIVERSES_SHEET_ID):
        if not sid:
            continue
        try:
            resp = sheets_svc.spreadsheets().values().batchGet(
                spreadsheetId=sid,
                ranges=["'Active Universes'!A1:K60", "'2026-2031 Hype Calendar'!A1:F80"],
            ).execute()
            vr = resp.get("valueRanges", [])
            if vr and len(vr[0].get("values", [])) > 1:
                val_ranges = vr
                break
        except Exception:
            continue

    univ_rows = val_ranges[0].get("values", []) if len(val_ranges) > 0 else []
    cal_rows = val_ranges[1].get("values", []) if len(val_ranges) > 1 else []

    universes, calendar_items = [], []
    u_idx, u_map = _find_header_row(univ_rows)
    if u_idx is not None:
        for r in univ_rows[u_idx + 1:]:
            name = _get_cell(r, u_map, "Universe / Franchise")
            if name:
                universes.append({
                    "franchise": name,
                    "next_release": _get_cell(r, u_map, "Next Confirmed Release"),
                    "theory_angle": _get_cell(r, u_map, "Theory & Shorts Angle", "Toy-Host Theory Angle"),
                })

    c_idx, c_map = _find_header_row(cal_rows)
    if c_idx is not None:
        for r in cal_rows[c_idx + 1:]:
            title = _get_cell(r, c_map, "Upcoming Title")
            fran = _get_cell(r, c_map, "Universe / Franchise")
            if title and fran:
                calendar_items.append({
                    "release_date": _get_cell(r, c_map, "Release Date"),
                    "title": title,
                    "franchise": fran,
                    "launch_window": _get_cell(r, c_map, "Ideal YouTube Shorts Launch Window"),
                })
    return universes, calendar_items


def ensure_story_queue_tab(sheets_svc):
    meta = sheets_svc.spreadsheets().get(spreadsheetId=CONTROL_SHEET_ID).execute()
    titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    if "Story_Queue" not in titles:
        sheets_svc.spreadsheets().batchUpdate(
            spreadsheetId=CONTROL_SHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": "Story_Queue"}}}]},
        ).execute()
        sheets_svc.spreadsheets().values().update(
            spreadsheetId=CONTROL_SHEET_ID, range="Story_Queue!A1:G1",
            valueInputOption="RAW", body={"values": [STORY_QUEUE_HEADERS]},
        ).execute()


def get_pending_part2(sheets_svc, want_marvel=None):
    ensure_story_queue_tab(sheets_svc)
    resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Story_Queue!A2:G200",
    ).execute()
    for idx, r in enumerate(resp.get("values", []), start=2):
        if (r[5].strip().upper() if len(r) > 5 else "") == "PENDING_PART2":
            fran = r[1] if len(r) > 1 else ""
            p1_title = r[2] if len(r) > 2 else ""
            if want_marvel is not None and is_marvel_franchise(f"{fran} {p1_title}") != want_marvel:
                continue
            return {
                "row_number": idx,
                "series_id": r[0] if len(r) > 0 else "",
                "franchise": fran,
                "part1_title": p1_title,
                "cliffhanger_hook": r[3] if len(r) > 3 else "",
                "resolution_notes": r[4] if len(r) > 4 else "",
            }
    return None


def enqueue_part1_cliffhanger(sheets_svc, franchise, part1_title, cliffhanger_hook, resolution_notes):
    ensure_story_queue_tab(sheets_svc)
    series_id = f"SER-{datetime.now(IST).strftime('%Y%m%d-%H%M')}"
    created_ts = datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")
    row = [[series_id, franchise, part1_title, cliffhanger_hook, resolution_notes, "PENDING_PART2", created_ts]]
    sheets_svc.spreadsheets().values().append(
        spreadsheetId=CONTROL_SHEET_ID, range="Story_Queue!A1",
        valueInputOption="RAW", insertDataOption="INSERT_ROWS", body={"values": row},
    ).execute()
    return series_id


def mark_part2_completed(sheets_svc, row_number):
    sheets_svc.spreadsheets().values().update(
        spreadsheetId=CONTROL_SHEET_ID, range=f"Story_Queue!F{row_number}",
        valueInputOption="RAW", body={"values": [["COMPLETED"]]},
    ).execute()


def read_control_panel(sheets_svc):
    """Read Config + ALL past Shorts (for zero topic repeats) + recent used media keys (for zero image repeats)."""
    cfg_resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Config!A2:B15",
    ).execute()
    cfg = {r[0].strip(): r[1].strip() for r in cfg_resp.get("values", []) if len(r) >= 2}

    log_resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Published_Log!A2:H1000",
    ).execute()
    rows = log_resp.get("values", [])
    past_entries, past_urls, past_media_keys = [], set(), set()

    for idx, r in enumerate(rows):
        title = r[1].strip() if len(r) > 1 and r[1] else ""
        summary = r[2].strip() if len(r) > 2 and r[2] else ""
        raw_src = r[5].strip() if len(r) > 5 and r[5] else ""
        if title:
            past_entries.append(title)
        if summary:
            past_entries.append(summary)
        for tok in raw_src.split("|"):
            tok = tok.strip()
            if tok.startswith("http"):
                past_urls.add(tok.split("?")[0].lower().rstrip("/"))
        if idx >= max(0, len(rows) - 40) and "[MEDIA:" in raw_src:
            m = re.search(r"\[MEDIA:([^\]]+)\]", raw_src)
            if m:
                for mk in m.group(1).split(","):
                    mk = mk.strip()
                    if mk:
                        past_media_keys.add(mk)

    return cfg, past_entries, past_urls, past_media_keys


def log_published_short(sheets_svc, title, summary, video_id, raw_sources, publish_time_ist, slot_tag, is_preview=False):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if is_preview:
        now_str += " [PREVIEW]"
    row = [[now_str, title, summary[:450], video_id, f"https://youtube.com/shorts/{video_id}", raw_sources[:1800], publish_time_ist, slot_tag]]
    sheets_svc.spreadsheets().values().append(
        spreadsheetId=CONTROL_SHEET_ID, range="Published_Log!A1",
        valueInputOption="RAW", insertDataOption="INSERT_ROWS", body={"values": row},
    ).execute()


def _extract_keywords(text):
    return {w for w in re.findall(r"[a-z0-9]{3,}", (text or "").lower()) if w not in STOPWORDS}


def is_duplicate_topic(candidate_text, link, past_entries, past_urls):
    clean_u = (link or "").split("?")[0].lower().rstrip("/")
    if clean_u and clean_u in past_urls:
        return True
    cand_kw = _extract_keywords(candidate_text)
    if len(cand_kw) < 2:
        return False
    for past in past_entries:
        p_kw = _extract_keywords(past)
        if len(p_kw) >= 2:
            shared = cand_kw & p_kw
            if len(shared) >= 3 or (len(shared) / float(min(len(cand_kw), len(p_kw)))) >= 0.38:
                return True
    return False


def _fetch_rss_items(feed_name, url, limit=8):
    items = []
    try:
        r = requests.get(url, headers=HTTP_HEADERS, timeout=6)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        for node in root.iter():
            if node.tag.split("}")[-1].lower() in ("item", "entry"):
                title, link, desc = "", "", ""
                for ch in node:
                    t = ch.tag.split("}")[-1].lower()
                    txt = (ch.text or "").strip()
                    if t == "title" and not title:
                        title = html.unescape(txt)
                    elif t == "link" and not link:
                        link = ch.attrib.get("href", txt).strip()
                    elif t in ("description", "summary") and not desc:
                        desc = re.sub(r"<[^>]+>", " ", html.unescape(txt)).strip()[:280]
                if title:
                    items.append({"source": feed_name, "title": title, "summary": desc, "link": link})
                if len(items) >= limit:
                    break
    except Exception:
        pass
    return items


def _fetch_reddit_theories(query):
    results = []
    q = urllib.parse.quote(query)
    for sub in REDDIT_SUBS:
        url = f"https://www.reddit.com/r/{sub}/search.json?q={q}&restrict_sr=1&sort=top&t=month&limit=4"
        try:
            r = requests.get(url, headers={"User-Agent": "python:frame616-bot:v3.3"}, timeout=5)
            if r.status_code != 200:
                continue
            for ch in r.json().get("data", {}).get("children", []):
                post = ch.get("data", {})
                if int(post.get("score", 0)) < 250:
                    continue
                results.append({
                    "source": f"r/{sub} ({post.get('score')} upvotes)",
                    "title": post.get("title", ""),
                    "summary": (post.get("selftext") or "")[:320],
                    "link": f"https://www.reddit.com{post.get('permalink', '')}",
                })
        except Exception:
            continue
    return results[:5]


def select_topic_packet(sheets_svc, slot_tag, cfg, past_entries, past_urls):
    """Strict 50/50 Earth-616 split: Slot 616 = 100% Marvel, Slot A113 = 0% Marvel."""
    universes, calendar_items = load_universe_strategy_tables(sheets_svc)
    is_marvel_slot = (slot_tag == "616")

    # 1. Resolve a matching PENDING_PART2 cliffhanger in its own slot (Marvel -> 616, Non-Marvel -> A113)
    pending = get_pending_part2(sheets_svc, want_marvel=is_marvel_slot)
    if pending:
        return {
            "slot_tag": slot_tag,
            "story_mode": "PART2_RESOLUTION",
            "content_pillar": "SCENE_DECODE_TO_THEORY",
            "franchise": pending["franchise"],
            "upcoming_title": pending["part1_title"],
            "tmdb_fallback": "Avengers: Endgame" if is_marvel_slot else pending["franchise"].split("(")[0].strip(),
            "theory_angle": pending["resolution_notes"],
            "part1_title": pending["part1_title"],
            "cliffhanger_hook": pending["cliffhanger_hook"],
            "queue_row_number": pending["row_number"],
            "music_theme": detect_music_theme(pending["franchise"], pending["part1_title"]),
            "live_clues": [],
            "is_rumor": False,
        }

    recent_20 = past_entries[-40:]

    if is_marvel_slot:
        # Slot 616 (6:16 PM IST): 100% Marvel only
        fresh_marvel = [m for m in MARVEL_PRIORITY_POOL if not is_duplicate_topic(m[4], "", recent_20, past_urls)]
        fran, up_title, rel_date, tmdb_fb, angle = random.choice(fresh_marvel or MARVEL_PRIORITY_POOL)
    else:
        # Slot A113 (1:13 AM IST): Strictly 0% Marvel
        non_marvel_cal = [
            c for c in calendar_items
            if not is_marvel_franchise(f"{c.get('franchise', '')} {c.get('title', '')}")
        ]
        now_wave = [c for c in non_marvel_cal if "now" in c.get("launch_window", "").lower()]
        pool = now_wave if now_wave else non_marvel_cal
        recent_titles_blob = " ".join(past_entries[-6:]).lower()
        unrepeated = [c for c in pool if c["title"].split(":")[0].strip().lower() not in recent_titles_blob]
        chosen_pool = unrepeated if unrepeated else pool

        if chosen_pool:
            chosen = random.choice(chosen_pool[:8])
            fran, up_title, rel_date = chosen["franchise"], chosen["title"], chosen.get("release_date", "2026-2027")
            if "dune" in up_title.lower():
                tmdb_fb = "Dune: Part Two"
            elif "harry potter" in up_title.lower():
                tmdb_fb = "Harry Potter and the Philosopher's Stone"
            elif "batman" in up_title.lower():
                tmdb_fb = "The Batman"
            else:
                tmdb_fb = up_title.split("(")[0].strip()
            u_match = next((u for u in universes if u["franchise"].lower() in fran.lower()), None)
            angle = (u_match or {}).get("theory_angle", "Hidden scene clues, canon lore details, and grounded theories")
        else:
            fresh_non_marvel = [
                nm for nm in NON_MARVEL_FALLBACK_POOL
                if not is_duplicate_topic(nm[4], "", recent_20, past_urls)
            ]
            fran, up_title, rel_date, tmdb_fb, angle = random.choice(fresh_non_marvel or NON_MARVEL_FALLBACK_POOL)

    gnews_q = urllib.parse.quote(f"{up_title} OR {fran} easter egg OR scene breakdown OR theory OR trailer")
    gnews_items = _fetch_rss_items("Google News", f"https://news.google.com/rss/search?q={gnews_q}&hl=en-US&gl=US&ceid=US:en", limit=8)
    reddit_items = _fetch_reddit_theories(up_title.split("(")[0].strip())
    trade_items = []
    for name, feed_url in TRADE_RSS_FEEDS:
        trade_items.extend(_fetch_rss_items(name, feed_url, limit=6))

    fresh_clues = []
    for cand in (gnews_items + reddit_items + trade_items):
        if is_duplicate_topic(f"{cand['title']} {cand.get('summary', '')}", cand.get("link", ""), past_entries, past_urls):
            continue
        if any(tok in f"{cand['title']} {cand.get('summary', '')}".lower() for tok in _extract_keywords(f"{fran} {up_title}")):
            fresh_clues.append(cand)
        if len(fresh_clues) >= 5:
            break

    is_rumor = any(w in " ".join(c["title"].lower() for c in fresh_clues) for w in ("leak", "rumor", "insider", "reportedly"))

    cliffhanger_cfg = cfg.get("CLIFFHANGER_MODE", "AUTO").upper()
    pending_exists = get_pending_part2(sheets_svc, want_marvel=is_marvel_slot) is not None
    trigger_part1 = (slot_tag == "616" and not pending_exists and cliffhanger_cfg != "OFF")

    return {
        "slot_tag": slot_tag,
        "story_mode": "PART1_CLIFFHANGER" if trigger_part1 else "STANDALONE",
        "content_pillar": random.choice(["SCENE_DECODE_TO_THEORY", "POST_CREDITS_BREAKDOWN", "EASTER_EGG_DEEP_DIVE"]),
        "franchise": fran,
        "upcoming_title": up_title,
        "release_date": rel_date,
        "tmdb_fallback": tmdb_fb,
        "theory_angle": angle,
        "music_theme": detect_music_theme(fran, up_title),
        "live_clues": fresh_clues,
        "is_rumor": is_rumor,
    }
