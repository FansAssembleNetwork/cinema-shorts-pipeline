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
    "User-Agent": "Mozilla/5.0 (compatible; CinemaDecodeBot/2.0)",
    "Accept": "application/json, text/xml, application/rss+xml, */*",
}

TRADE_RSS_FEEDS = [
    ("Variety", "https://variety.com/v/film/feed/"),
    ("IGN", "https://feeds.feedburner.com/ign/movies-articles"),
    ("Deadline", "https://deadline.com/feed/"),
    ("Hollywood Reporter", "https://www.hollywoodreporter.com/c/movies/movie-news/feed/"),
]

REDDIT_SUBS = ["MarvelStudiosSpoilers", "FanTheories", "MovieDetails"]

MARVEL_HIGH_PRIORITY = [
    ("Marvel Cinematic Universe (MCU)", "Avengers: Doomsday", "Dec 2026", "Doctor Doom's real origin, Robert Downey Jr.'s variant twist, Fantastic Four post-credits clues, and Battleworld setup"),
    ("Marvel Cinematic Universe (MCU)", "Spider-Man: Brand New Day", "Jul 2026", "Street-level reset, symbiote residue from No Way Home, and Daredevil/Punisher tie-ins"),
    ("Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 2027", "Multiverse collapse, Loki's timeline tree, and X-Men incursion clues"),
    ("Marvel Cinematic Universe (MCU)", "Fantastic Four: First Steps", "2025-2026", "Retro-futuristic Earth-828 clues, Galactus herald Easter eggs, and Doom's hidden escape"),
    ("Marvel Cinematic Universe (MCU)", "Thunderbolts* / New Avengers", "2025-2026", "Sentry's Void shadow clues, Avengers Tower buyer secrets, and post-credits Doomsday tease"),
]

SLOT_616_KEYWORDS = (
    "marvel", "mcu", "avengers", "spider", "dune", "dc", "batman", "star wars",
    "stranger things", "one piece", "demon slayer", "monsterverse", "avatar", "westeros",
)

SLOT_A113_KEYWORDS = (
    "pixar", "disney", "dreamworks", "shrek", "harry potter", "spider-verse",
    "nintendo", "minecraft", "sonic", "jumanji", "marvel", "mcu",
)

DEBUNK_WORDS = ("debunk", "debunked", "false", "denies", "denied", "fake", "hoax", "not true")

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
    """Read merged tabs from CONTROL_SHEET_ID first, falling back to UNIVERSES_SHEET_ID."""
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
                    "potential": _get_cell(r, u_map, "Future Potential"),
                    "theory_angle": _get_cell(r, u_map, "Toy-Host Theory Angle", "Theory & Shorts Angle"),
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
        status = (r[5].strip().upper() if len(r) > 5 else "")
        if status == "PENDING_PART2":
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
    past_entries, past_urls, recent_rumors = [], set(), []
    now_utc = datetime.now(timezone.utc)

    for r in rows:
        ts_str = r[0] if len(r) > 0 else ""
        title = r[1] if len(r) > 1 else ""
        summary = r[2] if len(r) > 2 else ""
        sources = r[5] if len(r) > 5 else ""
        if title:
            past_entries.append(title)
        if summary:
            past_entries.append(summary)
        for tok in sources.split("|"):
            tok = tok.strip()
            if tok.startswith("http"):
                past_urls.add(tok.split("?")[0].lower().rstrip("/"))
            elif tok:
                past_entries.append(tok)
        if any(k in f"{title} {summary}".lower() for k in ("rumor", "leak", "claims", "fake")):
            try:
                dt = datetime.strptime(ts_str[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                if (now_utc - dt) <= timedelta(days=7):
                    recent_rumors.append({"title": title, "summary": summary})
            except Exception:
                recent_rumors.append({"title": title, "summary": summary})

    return cfg, past_entries, past_urls, recent_rumors


def log_published_short(sheets_svc, title, summary, video_id, raw_sources, publish_time_ist, slot_tag, is_preview=False):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if is_preview:
        now_str += " [PREVIEW]"
    url = f"https://youtube.com/shorts/{video_id}"
    row = [[now_str, title, summary[:450], video_id, url, raw_sources[:1400], publish_time_ist, slot_tag]]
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


def _fetch_rss_items(feed_name, url, limit=10):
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
                        desc = re.sub(r"<[^>]+>", " ", html.unescape(txt)).strip()[:300]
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
            r = requests.get(url, headers={"User-Agent": "python:cinema-decode-bot:v2.0"}, timeout=5)
            if r.status_code != 200:
                continue
            for ch in r.json().get("data", {}).get("children", []):
                post = ch.get("data", {})
                if int(post.get("score", 0)) < 300:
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


def select_topic_packet(sheets_svc, slot_tag, cfg, past_entries, past_urls, recent_rumors):
    now_ist = datetime.now(IST)
    universes, calendar_items = load_universe_strategy_tables(sheets_svc)

    # 1. SLOT 2 (A113): Resolve any PENDING_PART2 cliffhanger first
    if slot_tag == "A113":
        pending = get_pending_part2(sheets_svc)
        if pending:
            return {
                "slot_tag": "A113",
                "story_mode": "PART2_RESOLUTION",
                "content_pillar": "SCENE_DECODE_TO_THEORY",
                "franchise": pending["franchise"],
                "upcoming_title": pending["part1_title"],
                "theory_angle": pending["resolution_notes"],
                "part1_title": pending["part1_title"],
                "cliffhanger_hook": pending["cliffhanger_hook"],
                "queue_row_number": pending["row_number"],
                "live_clues": [],
                "is_rumor": False,
            }

    trade_items = []
    for name, feed_url in TRADE_RSS_FEEDS:
        trade_items.extend(_fetch_rss_items(name, feed_url, limit=8))

    # 2. SLOT 1 (616): Auto-Debunk check on recent rumors
    if slot_tag == "616" and recent_rumors:
        for rumor in recent_rumors:
            r_kw = _extract_keywords(rumor["title"])
            for item in trade_items:
                blob = f"{item['title']} {item['summary']}".lower()
                if any(dw in blob for dw in DEBUNK_WORDS):
                    if len(r_kw & _extract_keywords(blob)) >= 2 and not is_duplicate_topic(item["title"], item["link"], past_entries, past_urls):
                        return {
                            "slot_tag": "616",
                            "story_mode": "AUTO_DEBUNK",
                            "content_pillar": "RUMOR_TRIAL",
                            "franchise": "Trending Movie Rumor Debunk",
                            "upcoming_title": item["title"],
                            "theory_angle": f"Debunking earlier rumor: {rumor['title']}",
                            "live_clues": [item],
                            "is_rumor": True,
                        }

    # 3. Marvel >50% Priority Weighting (75% in Slot 616, 45% in Slot A113 => ~60%+ overall Marvel)
    marvel_weight = int(cfg.get("MARVEL_WEIGHT_PCT", "60"))
    slot_marvel_prob = min(0.85, (marvel_weight / 100.0) + (0.15 if slot_tag == "616" else -0.15))
    pick_marvel = (random.random() < slot_marvel_prob)

    if pick_marvel:
        fran, up_title, rel_date, angle = random.choice(MARVEL_HIGH_PRIORITY)
    else:
        slot_keys = SLOT_616_KEYWORDS if slot_tag == "616" else SLOT_A113_KEYWORDS
        pool = [c for c in calendar_items if any(k in f"{c['franchise']} {c['title']}".lower() for k in slot_keys)]
        if pool:
            chosen = random.choice(pool[:8])
            fran, up_title, rel_date = chosen["franchise"], chosen["title"], chosen.get("release_date", "2026-2027")
            u_match = next((u for u in universes if u["franchise"].lower() in fran.lower()), None)
            angle = (u_match or {}).get("theory_angle", "Hidden scene details, post-credits clues, and fan theories")
        else:
            fran, up_title, rel_date, angle = random.choice(MARVEL_HIGH_PRIORITY)

    gnews_q = urllib.parse.quote(f"{up_title} OR {fran} easter egg OR scene breakdown OR theory OR leak")
    gnews_items = _fetch_rss_items("Google News", f"https://news.google.com/rss/search?q={gnews_q}&hl=en-US&gl=US&ceid=US:en", limit=8)
    reddit_items = _fetch_reddit_theories(up_title.split("(")[0].strip())

    fresh_clues = []
    for cand in (gnews_items + reddit_items + trade_items):
        if is_duplicate_topic(f"{cand['title']} {cand.get('summary', '')}", cand.get("link", ""), past_entries, past_urls):
            continue
        if any(tok in f"{cand['title']} {cand.get('summary', '')}".lower() for tok in _extract_keywords(f"{fran} {up_title}")):
            fresh_clues.append(cand)
        if len(fresh_clues) >= 5:
            break

    is_rumor = any(w in " ".join(c["title"].lower() for c in fresh_clues) for w in ("leak", "rumor", "insider", "reportedly"))

    # Guarantee Story_Queue populates reliably: trigger Part 1 on Slot 616 whenever no Part 2 is pending
    cliffhanger_cfg = cfg.get("CLIFFHANGER_MODE", "AUTO").upper()
    pending_exists = get_pending_part2(sheets_svc) is not None
    trigger_part1 = (slot_tag == "616" and not pending_exists and cliffhanger_cfg != "OFF")

    content_pillar = random.choice(["SCENE_DECODE_TO_THEORY", "EASTER_EGG_DEEP_DIVE", "POST_CREDITS_BREAKDOWN"])

    return {
        "slot_tag": slot_tag,
        "story_mode": "PART1_CLIFFHANGER" if trigger_part1 else "STANDALONE",
        "content_pillar": content_pillar,
        "franchise": fran,
        "upcoming_title": up_title,
        "release_date": rel_date,
        "theory_angle": angle,
        "live_clues": fresh_clues,
        "is_rumor": is_rumor,
    }
