import os
import re
import html
import random
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
import google.auth
from googleapiclient.discovery import build

IST = ZoneInfo("Asia/Kolkata")
CONTROL_SHEET_ID = os.environ["SPREADSHEET_ID"]
UNIVERSES_SHEET_ID = os.environ.get("UNIVERSES_SHEET_ID", CONTROL_SHEET_ID)

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Frame616Bot/3.0)",
    "Accept": "application/json, text/xml, application/rss+xml, */*",
}

TRADE_RSS_FEEDS = [
    ("Variety", "https://variety.com/v/film/feed/"),
    ("IGN", "https://feeds.feedburner.com/ign/movies-articles"),
    ("Deadline", "https://deadline.com/feed/"),
    ("Hollywood Reporter", "https://www.hollywoodreporter.com/c/movies/movie-news/feed/"),
]

REDDIT_SUBS = ["MarvelStudiosSpoilers", "FanTheories", "MovieDetails"]

# Heavy Marvel weighting with Avengers: Doomsday prioritized 3x
MARVEL_PRIORITY_POOL = [
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Avengers Endgame",
     "Doctor Doom's real motive, Robert Downey Jr.'s Tony Stark variant paradox, Loki's timeline tree, and Fantastic Four post-credits clues"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Avengers Infinity War",
     "How Steve Rogers' Endgame time travel broke the multiverse and triggered Doctor Doom's incursion"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 18, 2026", "Loki",
     "Hidden TVA & Fantastic Four Earth-828 clues revealing how Doctor Doom escapes into Battleworld"),
    ("Marvel Cinematic Universe (MCU)", "Spider-Man: Brand New Day", "Jul 2026", "Spider-Man No Way Home",
     "Venom symbiote drop left behind in No Way Home, Doctor Strange memory spell loophole, and Kingpin street-level war"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Deadpool & Wolverine",
     "Anchor Being rule, Void clues from Deadpool & Wolverine, and who survives into Phase 7"),
]

ENHANCED_CONTENT_PROMPT = (
    "Decode real, verifiable hidden details, post-credits clues, and trailer frames from blockbuster movies & series, "
    "then escalate them into gripping, high-curiosity theories or rumor trials. Prioritize Marvel (65%+ of all Shorts, "
    "heavily anchored on Avengers: Doomsday, Doctor Doom's true plan, and upcoming MCU phases) alongside immediate global "
    "hype waves (Dune: Part Three, Harry Potter HBO, House of the Dragon, Spider-Verse, Stranger Things). Never invent fake "
    "runes or unverified lore as fact—anchor every beat in concrete canon scenes or clearly labeled fan theories. Open in "
    "0-3s with a paradox that stops the scroll, keep narration crisp and visual, use optional 1-2 line dialogue only when "
    "it sharpens a twist, and build toward either a jaw-dropping reveal or a Part 1 cliffhanger resolved in the next upload."
)

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "says", "said", "will", "just", "more", "than", "new", "movie", "series",
    "theory", "secret", "hidden", "leak", "rumor", "part", "shorts", "what", "why",
    "how", "could", "would", "about", "first", "official", "trailer", "season",
}

STORY_QUEUE_HEADERS = [
    "Series_ID", "Franchise", "Part1_Title", "Part1_Cliffhanger_Hook",
    "Part2_Resolution_Notes", "Status", "Created_Timestamp"
]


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
        ["MARVEL_WEIGHT_PCT", "65"],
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
    if any(k in blob for k in ("dragon", "westeros", "throne", "lord of the rings", "rings of power")):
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


def get_pending_part2(sheets_svc):
    ensure_story_queue_tab(sheets_svc)
    resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Story_Queue!A2:G200",
    ).execute()
    for idx, r in enumerate(resp.get("values", []), start=2):
        if (r[5].strip().upper() if len(r) > 5 else "") == "PENDING_PART2":
            return {
                "row_number": idx,
                "series_id": r[0] if len(r) > 0 else "",
                "franchise": r[1] if len(r) > 1 else "",
                "part1_title": r[2] if len(r) > 2 else "",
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
    cfg_resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Config!A2:B15",
    ).execute()
    cfg = {r[0].strip(): r[1].strip() for r in cfg_resp.get("values", []) if len(r) >= 2}

    log_resp = sheets_svc.spreadsheets().values().get(
        spreadsheetId=CONTROL_SHEET_ID, range="Published_Log!A2:H300",
    ).execute()
    rows = log_resp.get("values", [])[-60:]
    past_entries, past_urls = [], set()
    for r in rows:
        if len(r) > 1 and r[1]:
            past_entries.append(r[1])
        if len(r) > 2 and r[2]:
            past_entries.append(r[2])
        if len(r) > 5 and r[5]:
            for tok in r[5].split("|"):
                tok = tok.strip()
                if tok.startswith("http"):
                    past_urls.add(tok.split("?")[0].lower().rstrip("/"))
    return cfg, past_entries, past_urls


def log_published_short(sheets_svc, title, summary, video_id, raw_sources, publish_time_ist, slot_tag, is_preview=False):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if is_preview:
        now_str += " [PREVIEW]"
    row = [[now_str, title, summary[:450], video_id, f"https://youtube.com/shorts/{video_id}", raw_sources[:1400], publish_time_ist, slot_tag]]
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
            if len(shared) >= 3 or (len(shared) / float(min(len(cand_kw), len(p_kw)))) >= 0.35:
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
            r = requests.get(url, headers={"User-Agent": "python:frame616-bot:v3.0"}, timeout=5)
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
    universes, calendar_items = load_universe_strategy_tables(sheets_svc)

    # 1. SLOT A113: Resolve any PENDING_PART2 cliffhanger immediately
    if slot_tag == "A113":
        pending = get_pending_part2(sheets_svc)
        if pending:
            return {
                "slot_tag": "A113",
                "story_mode": "PART2_RESOLUTION",
                "content_pillar": "SCENE_DECODE_TO_THEORY",
                "franchise": pending["franchise"],
                "upcoming_title": pending["part1_title"],
                "tmdb_fallback": pending["franchise"].split("(")[0].strip(),
                "theory_angle": pending["resolution_notes"],
                "part1_title": pending["part1_title"],
                "cliffhanger_hook": pending["cliffhanger_hook"],
                "queue_row_number": pending["row_number"],
                "music_theme": detect_music_theme(pending["franchise"], pending["part1_title"]),
                "live_clues": [],
                "is_rumor": False,
            }

    # 2. Marvel >50% Weighting (65% default => 75% in Slot 616, 55% in Slot A113)
    base_pct = int(cfg.get("MARVEL_WEIGHT_PCT", "65"))
    marvel_prob = min(0.85, max(0.55, (base_pct / 100.0) + (0.10 if slot_tag == "616" else -0.10)))
    pick_marvel = (random.random() < marvel_prob)

    if pick_marvel:
        fran, up_title, rel_date, tmdb_fb, angle = random.choice(MARVEL_PRIORITY_POOL)
    else:
        # Prioritize IMMEDIATE HYPE WAVE (Dune: Part Three, Harry Potter HBO, etc.) from Hype Calendar
        now_wave = [
            c for c in calendar_items
            if "now" in c.get("launch_window", "").lower() and "marvel" not in c.get("franchise", "").lower()
        ]
        pool = now_wave if now_wave else [c for c in calendar_items if "marvel" not in c.get("franchise", "").lower()]
        if pool:
            chosen = random.choice(pool[:6])
            fran, up_title, rel_date = chosen["franchise"], chosen["title"], chosen.get("release_date", "2026-2027")
            tmdb_fb = "Dune Part Two" if "dune" in up_title.lower() else up_title.split("(")[0].strip()
            u_match = next((u for u in universes if u["franchise"].lower() in fran.lower()), None)
            angle = (u_match or {}).get("theory_angle", "Hidden scene clues, post-credits details, and theories")
        else:
            fran, up_title, rel_date, tmdb_fb, angle = random.choice(MARVEL_PRIORITY_POOL)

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

    # Guarantee Story_Queue populates reliably on Slot 616 whenever no Part 2 is waiting
    cliffhanger_cfg = cfg.get("CLIFFHANGER_MODE", "AUTO").upper()
    pending_exists = get_pending_part2(sheets_svc) is not None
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
