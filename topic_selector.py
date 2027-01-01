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
    "User-Agent": "Mozilla/5.0 (compatible; FansAssembleNetworkBot/19.0)",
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
# Tuple: (franchise, upcoming_title, release_date, tmdb_fallback, theory_angle, canon_facts)
MARVEL_PRIORITY_POOL = [
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Avengers: Endgame",
        "Why Steve Rogers and the Stark Solutions Tony Stark variant are the only heroes who remember before Battleworld",
        "Verified canon: Avengers: Doomsday (Dec 2026) ended with Robert Downey Jr.'s Doctor Doom forging Battleworld from multiverse fragments as God Emperor Doom, while a Tony Stark variant escaped an Incursion in a Stark Solutions ship and Steve Rogers fights as a gladiator remembering the old multiverse. Treat how they lead the rebellion in Avengers: Secret Wars (Dec 17, 2027) as a theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Captain America: Brave New World",
        "What the Red Hulks riding dinosaurs in Battleworld's savage domain reveal about Doom's ruthless Might-is-Right rule",
        "Verified canon: Avengers: Doomsday's post-credits scene reveals Red Hulks riding red dinosaurs resembling Devil Dinosaur across a savage Battleworld domain, and Joe Russo confirmed Battleworld runs on a brutal Might-is-Right hierarchy. Frame which heroes get exiled there in Avengers: Secret Wars as speculation."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Spider-Man: No Way Home",
        "Why Doctor Doom captured Tom Holland's Spider-Man before Battleworld and how Peter escapes to unlock Secret Wars",
        "Verified canon: Near the end of Avengers: Doomsday, Doctor Doom captured Tom Holland's Spider-Man before creating Battleworld, sidelining him from the final battle. Frame Spider-Man's escape or alliance with the Tony Stark variant in Avengers: Secret Wars as a theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Fantastic Four: First Steps",
        "Why Reed Richards preaches God Emperor Doom's gospel on Battleworld and whether he is secretly sabotaging Doom",
        "Verified canon: At the end of Avengers: Doomsday, the MCU's Reed Richards preaches God Emperor Doom's new Battleworld order, inverting Hickman's comics where Reed leads the resistance. Frame Reed's hidden counter-plan in Avengers: Secret Wars as speculation."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "X-Men '97",
        "How Adam Driver's Mister Sinister as one of Doom's Battleworld Barons could hijack the post-Secret Wars X-Men reboot",
        "Verified canon: Mister Sinister (Nathaniel Essex) is an immortal mutant geneticist obsessed with the Summers and Grey bloodlines, and reports link Adam Driver to Mister Sinister as one of Doom's Barons in Avengers: Secret Wars. Frame his post-Secret Wars mutant takeover as a theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Loki",
        "How God Emperor Doom stole power from Loki's Yggdrasil multiverse tree and whether Loki still holds the reset switch",
        "Verified canon: In the Loki Season 2 finale (2023), Loki ascended to the End of Time holding the green glowing multiverse branches. In Avengers: Doomsday (2026), Doctor Doom shattered the multiverse to build Battleworld. Treat Loki's counter-move in Avengers: Secret Wars as a theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Deadpool & Wolverine",
        "The Anchor Being rule from Deadpool & Wolverine and whether Earth 616's true Anchor Being can shatter Battleworld",
        "Verified canon: In Deadpool & Wolverine (2024), TVA agent Paradox explains every timeline has an Anchor Being whose death causes slow universal decay—Logan was Earth 10005's Anchor Being, while Earth 616's Anchor Being remains unconfirmed. Frame how that rule breaks Battleworld in Avengers: Secret Wars as a theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Avengers: Secret Wars", "Dec 17, 2027", "Doctor Strange in the Multiverse of Madness",
        "Could Scarlet Witch and Sheriff Strange be the only duo powerful enough to break God Emperor Doom's spell over Battleworld",
        "Verified canon: In Hickman's 2015 Secret Wars comics, Doctor Strange serves as Battleworld's Sheriff alongside God Emperor Doom before helping surviving heroes rebel. Frame Scarlet Witch's return alongside Strange in Avengers: Secret Wars as speculation."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Your Friendly Neighborhood Spider-Man", "Jan 13, 2027", "Your Friendly Neighborhood Spider-Man",
        "How the alien Venom symbiote in Your Friendly Neighborhood Spider-Man Season 2 corrupts Peter Parker's sophomore year",
        "Verified canon: Your Friendly Neighborhood Spider-Man Season 2 premieres January 13, 2027 on Disney+, following Peter Parker's sophomore year in an alternate MCU timeline with Norman Osborn, Daredevil, and an alien symbiote teased in the trailer. Frame specific Season 2 twists as theory."
    ),
    (
        "Marvel Cinematic Universe (MCU)", "Your Friendly Neighborhood Spider-Man", "Jan 13, 2027", "Your Friendly Neighborhood Spider-Man",
        "Why Norman Osborn's secret mentorship in Your Friendly Neighborhood Spider-Man Season 2 leads straight to Green Goblin",
        "Verified canon: In Your Friendly Neighborhood Spider-Man Season 1 (2025), Colman Domingo's Norman Osborn mentored Peter Parker at Oscorp while hiding darker ambitions; Season 2 debuts January 13, 2027 on Disney+. Frame Osborn's full Season 2 betrayal as speculation."
    ),
]

# Strictly for Slot A113 (1:13 AM IST — 100% Non-Marvel global franchises)
NON_MARVEL_FALLBACK_POOL = [
    (
        "Dune Universe", "Dune: Part Three (Messiah)", "Dec 2026", "Dune: Part Two",
        "Why Paul Atreides rejects the final step of the Golden Path and the terrifying burden left to his children",
        "Verified canon: In Dune: Part Two (2024), Paul drinks the Water of Life, unlocks prescient visions of a galaxy-wide holy war, and claims the Imperial throne. In Frank Herbert's Dune lore, Paul glimpses the Golden Path to save humanity from extinction, but his son Leto II—not Paul—ultimately completes the full transformation."
    ),
    (
        "Wizarding World", "Harry Potter (HBO Series)", "2027", "Harry Potter and the Philosopher's Stone",
        "Book-accurate Hogwarts secrets cut from the original films that the upcoming HBO series can finally reveal",
        "Verified canon: The HBO Harry Potter TV series has NOT aired yet—NEVER invent fake Episode 1 scenes or fake post-credit scenes. Reference only real canon from J.K. Rowling's books and the 2001–2011 films (like Peeves the Poltergeist, Dumbledore's full backstory, or the Marauders' true map origins) and frame HBO choices as speculation."
    ),
    (
        "DC Universe (DCU)", "The Batman Part II", "2027", "The Batman",
        "How the Riddler's Gotham flood in The Batman sets up the Court of Owls hiding behind Wayne family secrets",
        "Verified canon: In The Batman (2022), the Riddler exposes Thomas Wayne's ties to Carmine Falcone and blows Gotham's seawalls to flood the city. The Batman Part II is unreleased—frame any Court of Owls or Mr. Freeze involvement clearly as a fan theory."
    ),
    (
        "Star Wars", "The Mandalorian & Grogu", "2026", "The Mandalorian",
        "How the ancient Mythosaur beneath Mandalore connects Grogu's path to the future of the Jedi and Mandalorians",
        "Verified canon: In The Mandalorian Season 3 (2023), Bo-Katan Kryze witnesses a living Mythosaur beneath the Living Waters of Mandalore, and Din Djarin formally adopts Grogu as his apprentice. Frame future Galactic conflicts as theory."
    ),
    (
        "Stranger Things", "Stranger Things Universe", "2026", "Stranger Things",
        "Why the Upside Down stayed frozen on November 6, 1983 and what Vecna was really building beneath Hawkins",
        "Verified canon: In Stranger Things Season 4 (2022), Nancy discovers the Upside Down is frozen on November 6, 1983—the exact day Will Byers vanished and Eleven opened the Mothergate, after earlier banishing Henry Creel (One/Vecna) into Dimension X."
    ),
    (
        "Game of Thrones / Westeros", "House of the Dragon Season 3", "2026", "House of the Dragon",
        "The hidden Targaryen prophecy carved into the Valyrian dagger and how Aegon's Dream doomed their dynasty",
        "Verified canon: In House of the Dragon, King Viserys passes down Aegon the Conqueror's Song of Ice and Fire prophecy etched in fire-revealed Valyrian steel on the catspaw dagger. Never invent unaired Season 3 episodes."
    ),
    (
        "Avatar", "Avatar: Fire and Ash", "Dec 2025", "Avatar: The Way of Water",
        "Why the Ash People reject Eywa on Pandora and how their rebellion changes Kiri's mysterious origin",
        "Verified canon: In Avatar: The Way of Water (2022), Kiri—born mysteriously from Grace Augustine's Avatar body—shows an unexplained deep connection to Eywa, commanding Pandoran sea life and hearing Eywa's heartbeat."
    ),
    (
        "Middle-earth", "The Lord of the Rings: The Hunt for Gollum", "2027", "The Lord of the Rings: The Fellowship of the Ring",
        "The missing seventeen years between Bilbo's birthday party and Frodo leaving the Shire when Aragorn hunted Gollum",
        "Verified canon: In Tolkien's Fellowship of the Ring canon, 17 years pass between Bilbo leaving the One Ring and Frodo departing the Shire; during that gap Gandalf asks Aragorn to track Gollum across Middle-earth. The Hunt for Gollum film is unreleased—frame its scenes as speculation."
    ),
]

ENHANCED_CONTENT_PROMPT = (
    "You write for Fans Assemble Network (F.A.N.): decode real, verifiable hidden details, post-credits clues, and canon movie/series scenes, "
    "then escalate them into gripping, high-curiosity theories. Split content 50/50: 100% Marvel in the 6:16 PM IST "
    "(Earth-616) slot anchored on Avengers: Doomsday and the MCU, and 100% non-Marvel global franchises "
    "(Dune, Harry Potter, DCU, Star Wars, Stranger Things, Westeros, Avatar, Middle-earth) in the 1:13 AM IST (A113) slot. "
    "NEVER invent fake scenes, fake Episode 1 moments, fake Latin phrases, or fake post-credit scenes for unreleased titles—"
    "anchor every claim in verified released canon and label theories clearly as speculation."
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


def _match_pool_entry(franchise, title, extra_text=""):
    query_kw = _extract_keywords(f"{title} {extra_text}")
    best_entry, best_hits = None, 0
    for entry in MARVEL_PRIORITY_POOL + NON_MARVEL_FALLBACK_POOL:
        entry_kw = _extract_keywords(f"{entry[1]} {entry[3]} {entry[4]} {entry[5]}")
        hits = len(query_kw & entry_kw)
        if hits > best_hits:
            best_hits = hits
            best_entry = entry
    return best_entry if best_hits >= 2 else None


def _lookup_canon_facts(franchise, title, extra_text=""):
    blob = f"{franchise} {title} {extra_text}".lower()
    if "starfighter" in blob or ("star wars" in blob and "ryan gosling" in blob):
        return (
            "VERIFIED DEC 2026 CANON (Star Wars: Starfighter): Directed by Shawn Levy, opens May 28, 2027. "
            "Teaser trailer dropped Nov 30, 2026. Set 5 years after The Rise of Skywalker with ALL-NEW characters "
            "(STRICTLY NO Rey, NO Boba Fett, NO Din Djarin, NO Grogu). "
            "Stars Ryan Gosling as rogue pilot Kade Auberon protecting a mysterious Force-sensitive teenager Rone Acroline (Flynn Gray); "
            "Amy Adams plays Rone's mother; Matt Smith and Mia Goth play unsettling new villains (with a mysterious red lightsaber teased in the trailer)."
        )
    if "doomsday" in blob or "doctor doom" in blob or "sentry" in blob:
        return (
            "VERIFIED DEC 2026 CANON (Avengers: Doomsday): Directed by Anthony and Joe Russo; released Dec 2026 (sequel Avengers: Secret Wars opens Dec 17, 2027). "
            "Robert Downey Jr. plays Victor von Doom / Doctor Doom, the masked Latverian ruler and sorcerer from Earth-828 (NOT an alternate Tony Stark variant, per Kevin Feige), driven by grief over losing a child. "
            "Confirmed cast spans the Avengers (Chris Evans as Steve Rogers, Chris Hemsworth as Thor, Anthony Mackie as Sam Wilson, Paul Rudd), "
            "The New Avengers from Thunderbolts* (Lewis Pullman as Bob Reynolds / Sentry & The Void, Florence Pugh as Yelena, Bucky, U.S. Agent, Red Guardian, Ghost), "
            "Fantastic Four (Pedro Pascal as Reed Richards, Vanessa Kirby, Joseph Quinn, Ebon Moss-Bachrach), X-Men (Professor X, Magneto, Cyclops, Beast, Gambit), and Tom Hiddleston as Loki."
        )
    entry = _match_pool_entry(franchise, title, extra_text)
    if entry and len(entry) >= 6:
        return entry[5]
    return ""


def get_sheets_service():
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


def update_enhanced_config(sheets_svc):
    config_rows = [
        ["Setting", "Value"],
        ["CONTENT_PROMPT", ENHANCED_CONTENT_PROMPT],
        ["LANGUAGE_CODE", "en-US"],
        ["VOICE_NARRATOR", "en-US-Chirp3-HD-Charon"],
        ["VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Charon"],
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



def _prioritize_calendar_by_hype(cal_rows):
    """Filter out RELEASED (Archive) rows and float NOW HYPE / JUST RELEASED rows to the top using Sheet Col I."""
    if not cal_rows:
        return cal_rows
    header_idx = -1
    for i, row in enumerate(cal_rows[:12]):
        joined = " ".join(str(c).lower() for c in row)
        if "upcoming title" in joined or "auto hype meter" in joined:
            header_idx = i
            break
    if header_idx < 0:
        return cal_rows

    preamble = cal_rows[:header_idx + 1]
    data_rows = cal_rows[header_idx + 1:]
    ranked = []
    now_hype_titles = []

    for orig_pos, raw_row in enumerate(data_rows):
        row = list(raw_row)
        if len(row) < 3 or not str(row[2]).strip():
            continue
        title = str(row[2]).strip()
        hype = str(row[8]).strip() if len(row) > 8 else ""
        hype_up = hype.upper()

        # Skip archived titles that released >45 days ago
        if "ARCHIVE" in hype_up:
            continue

        if "NOW HYPE" in hype_up:
            prio = 0
            now_hype_titles.append(title)
        elif "JUST RELEASED" in hype_up:
            prio = 1
            now_hype_titles.append(title)
        elif "RISING HYPE" in hype_up:
            prio = 2
        elif "TBA" in hype_up or not hype_up:
            prio = 3
        else:
            prio = 4  # FUTURE PIPELINE

        # Append active hype badge to Col F (launch window) so script context knows why it is trending
        if hype and len(row) >= 6 and f"[{hype}]" not in str(row[5]):
            row[5] = f"[{hype}] {str(row[5]).strip()}"
        ranked.append((prio, orig_pos, row))

    ranked.sort(key=lambda x: (x[0], x[1]))
    print(f"[HYPE CALENDAR] active={len(ranked)} top_hype={now_hype_titles[:6]}", flush=True)
    return preamble + [r for _, _, r in ranked]


def load_universe_strategy_tables(sheets_svc):
    val_ranges = []
    for sid in (CONTROL_SHEET_ID, UNIVERSES_SHEET_ID):
        if not sid:
            continue
        try:
            resp = sheets_svc.spreadsheets().values().batchGet(
                spreadsheetId=sid,
                ranges=["'Active Universes'!A1:K60", "'2026-2031 Hype Calendar'!A1:I80"],
            ).execute()
            vr = resp.get("valueRanges", [])
            if vr and len(vr[0].get("values", [])) > 1:
                val_ranges = vr
                break
        except Exception:
            continue

    univ_rows = val_ranges[0].get("values", []) if len(val_ranges) > 0 else []
    cal_rows = _prioritize_calendar_by_hype(val_ranges[1].get("values", []) if len(val_ranges) > 1 else [])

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


_COOLDOWN_ENTITIES = (
    "sentry", "void", "loki", "tony", "stark", "strange", "clea", "wanda", "scarlet",
    "wolverine", "deadpool", "spider", "venom", "thor", "hulk", "bucky", "yelena",
    "godzilla", "kong", "spacegodzilla", "paul", "atreides", "batman", "superman",
    "voldemort", "harry", "vader", "thrawn", "vecna",
)

def is_duplicate_topic(candidate_text, link, past_entries, past_urls):
    clean_u = (link or "").split("?")[0].lower().rstrip("/")
    if clean_u and clean_u in past_urls:
        return True
    def _norm(s):
        return re.sub(r"[\u2010-\u2015\u2212]+", "-", (s or "").lower())
    cand_low = _norm(candidate_text)
    cand_kw = _extract_keywords(cand_low)
    if len(cand_kw) < 2:
        return False
    extra_ents = {
        "shang-chi", "ten rings", "quantum bands", "kamala", "kade", "red lightsaber", "red saber",
        "paul atreides", "golden path", "water of life", "sandworm", "loki", "multiverse tree",
        "sentry", "void", "monica", "reed", "fantastic four", "logan", "anchor being",
        "void century", "poneglyph", "chaos emerald", "metal sonic", "amy rose", "robotnik",
        "horcrux", "flamel", "peeves", "mortis", "ahsoka", "baylan", "destoroyah", "spacegodzilla",
        "ghidorah", "nomad", "red hulk", "savage land", "symbiote", "venom", "clea", "sinister",
        "apocalypse", "blackfyre", "brainiac", "prowler", "miles morales", "earth 616", "doom",
    }
    all_ents = set(_COOLDOWN_ENTITIES) | extra_ents
    cand_chars = {e for e in all_ents if re.search(rf"\b{re.escape(e)}\b", cand_low)}
    recent_7d = past_entries[-14:]   # 7 days at 2 Shorts/day
    recent_14d = past_entries[-28:]  # 14 days at 2 Shorts/day
    for past in past_entries:
        p_low = _norm(past)
        p_kw = _extract_keywords(p_low)
        if len(p_kw) >= 2:
            shared = cand_kw & p_kw
            if len(shared) >= 3 or (len(shared) / float(min(len(cand_kw), len(p_kw)))) >= 0.34:
                return True
        if cand_chars and past in recent_14d:
            p_chars = {e for e in all_ents if re.search(rf"\b{re.escape(e)}\b", p_low)}
            overlap = cand_chars & p_chars
            specific_overlap = overlap - {"doom", "earth 616"}
            if past in recent_7d and len(specific_overlap) >= 1:
                return True
            if len(overlap) >= 2:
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
            r = requests.get(url, headers={"User-Agent": "python:fans-assemble-network:v19.0"}, timeout=5)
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


def select_topic_packet(sheets_svc, slot_tag, cfg, past_entries, past_urls, franchise_filter=""):
    """Strict 50/50 Earth-616 split: Slot 616 = 100% Marvel, Slot A113 = 0% Marvel (with optional test franchise_filter)."""
    universes, calendar_items = load_universe_strategy_tables(sheets_svc)
    is_marvel_slot = (slot_tag == "616")
    ff = (franchise_filter or "").strip().lower()

    # 1. Resolve a matching PENDING_PART2 cliffhanger in its own slot (skip when explicit franchise_filter is requested)
    if not ff:
        pending = get_pending_part2(sheets_svc, want_marvel=is_marvel_slot)
        if pending:
            p2_extra = f"{pending['cliffhanger_hook']} {pending['resolution_notes']}"
            matched_entry = _match_pool_entry(pending["franchise"], pending["part1_title"], p2_extra)
            # CRITICAL FIX (v20.7): Use the real movie/project title for upcoming_title (never Part 1's clickbait YouTube title!)
            if matched_entry:
                p2_upcoming = matched_entry[1]
                p2_tmdb = matched_entry[3]
            elif is_marvel_slot:
                p2_upcoming = "Avengers: Secret Wars"
                p2_tmdb = "Thunderbolts*" if ("sentry" in p2_extra.lower() or "void" in p2_extra.lower()) else "Avengers: Endgame"
            else:
                p2_upcoming = pending["franchise"].split("(")[0].strip()
                p2_tmdb = p2_upcoming
            return {
                "slot_tag": slot_tag,
                "story_mode": "PART2_RESOLUTION",
                "content_pillar": "SCENE_DECODE_TO_THEORY",
                "franchise": pending["franchise"],
                "upcoming_title": p2_upcoming,
                "tmdb_fallback": p2_tmdb,
                "theory_angle": pending["resolution_notes"],
                "canon_facts": _lookup_canon_facts(pending["franchise"], pending["part1_title"], p2_extra),
                "part1_title": pending["part1_title"],
                "cliffhanger_hook": pending["cliffhanger_hook"],
                "queue_row_number": pending["row_number"],
                "music_theme": detect_music_theme(pending["franchise"], p2_upcoming),
                "live_clues": [],
                "is_rumor": False,
            }

    recent_20 = past_entries[-40:]

    def _resolve_tmdb_fb(title_str):
        low = (title_str or "").lower()
        if "dune" in low:
            return "Dune: Part Two"
        if "harry potter" in low:
            return "Harry Potter and the Deathly Hallows: Part 2"
        if "batman" in low:
            return "The Batman"
        if "godzilla" in low or "kong" in low or "monsterverse" in low:
            return "Godzilla x Kong: The New Empire"
        if "starfighter" in low:
            return "Star Wars: Starfighter"
        if "star wars" in low:
            return "Star Wars: The Rise of Skywalker"
        return (title_str or "").split("(")[0].strip()

    def _is_archived_cal(c):
        blob = " ".join(str(v) for v in (c or {}).values()).lower()
        return any(tok in blob for tok in ("archive", "archived", "paused", "retired", "skip"))

    archived_titles = {
        (c.get("title") or "").strip().lower()
        for c in calendar_items if _is_archived_cal(c) and (c.get("title") or "").strip()
    }
    active_cal = [c for c in calendar_items if not _is_archived_cal(c)]

    if ff:
        cal_hits = [
            c for c in calendar_items
            if ff in f"{c.get('franchise', '')} {c.get('title', '')}".lower()
        ]
        pool_hits = [
            m for m in (list(MARVEL_PRIORITY_POOL) + list(NON_MARVEL_FALLBACK_POOL))
            if ff in f"{m[0]} {m[1]} {m[4]}".lower()
        ]
        if cal_hits:
            chosen = random.choice(cal_hits)
            fran, up_title, rel_date = chosen["franchise"], chosen["title"], chosen.get("release_date", "2026-2027")
            tmdb_fb = _resolve_tmdb_fb(up_title)
            u_match = next((u for u in universes if u["franchise"].lower() in fran.lower()), None)
            angle = (u_match or {}).get("theory_angle", "Hidden scene clues, canon lore details, and grounded theories")
            canon_facts = _lookup_canon_facts(fran, up_title)
        elif pool_hits:
            fran, up_title, rel_date, tmdb_fb, angle, canon_facts = random.choice(pool_hits)
        else:
            fran = franchise_filter.strip()
            up_title = "Godzilla x Kong: Supernova" if ("godzilla" in ff or "kong" in ff) else fran
            rel_date = "2026-2027"
            tmdb_fb = _resolve_tmdb_fb(up_title)
            angle = "Hidden scene clues, canon lore details, and grounded theories"
            canon_facts = _lookup_canon_facts(fran, up_title)
    elif is_marvel_slot:
        marvel_cal = [
            c for c in active_cal
            if is_marvel_franchise(f"{c.get('franchise', '')} {c.get('title', '')}")
        ]
        hype_marvel_cal = [
            c for c in marvel_cal
            if any(w in " ".join(str(v) for v in c.values()).lower() for w in ("now", "hype", "tier 1", "airing"))
        ] or marvel_cal
        hype_titles = [(c.get("title") or "").strip().lower() for c in hype_marvel_cal if (c.get("title") or "").strip()]
        allowed_pool = [
            m for m in MARVEL_PRIORITY_POOL
            if m[1].strip().lower() not in archived_titles
            and not any(at in m[1].strip().lower() or m[1].strip().lower() in at for at in archived_titles)
        ] or MARVEL_PRIORITY_POOL
        hype_pool = [
            m for m in allowed_pool
            if any(ht in m[1].strip().lower() or m[1].strip().lower() in ht for ht in hype_titles)
        ] if hype_titles else allowed_pool
        target_pool = hype_pool or allowed_pool
        fresh_marvel = [m for m in target_pool if not is_duplicate_topic(f"{m[1]} {m[4]}", "", recent_20, past_urls)]
        fran, up_title, rel_date, tmdb_fb, angle, canon_facts = random.choice(fresh_marvel or target_pool)
    else:
        from shorts_growth_filters import match_active_franchise
        non_marvel_cal = [
            c for c in active_cal
            if not is_marvel_franchise(f"{c.get('franchise', '')} {c.get('title', '')}")
            and match_active_franchise(f"{c.get('franchise', '')} {c.get('title', '')}") is not None
        ]
        now_wave = [
            c for c in non_marvel_cal
            if any(w in " ".join(str(v) for v in c.values()).lower() for w in ("now", "hype", "airing"))
        ]
        pool = now_wave if now_wave else non_marvel_cal
        recent_titles_blob = " ".join(past_entries[-6:]).lower()
        unrepeated = [c for c in pool if c["title"].split(":")[0].strip().lower() not in recent_titles_blob]
        chosen_pool = unrepeated if unrepeated else pool

        if chosen_pool:
            chosen = random.choice(chosen_pool[:8])
            fran, up_title, rel_date = chosen["franchise"], chosen["title"], chosen.get("release_date", "2026-2027")
            tmdb_fb = _resolve_tmdb_fb(up_title)
            u_match = next((u for u in universes if u["franchise"].lower() in fran.lower()), None)
            angle = (u_match or {}).get("theory_angle", "Hidden scene clues, canon lore details, and grounded theories")
            canon_facts = _lookup_canon_facts(fran, up_title)
        else:
            active_fb_pool = [
                nm for nm in NON_MARVEL_FALLBACK_POOL
                if match_active_franchise(f"{nm[0]} {nm[1]}") is not None
            ] or NON_MARVEL_FALLBACK_POOL
            fresh_non_marvel = [
                nm for nm in active_fb_pool
                if not is_duplicate_topic(nm[4], "", recent_20, past_urls)
            ]
            fran, up_title, rel_date, tmdb_fb, angle, canon_facts = random.choice(fresh_non_marvel or NON_MARVEL_FALLBACK_POOL)

    gnews_q = urllib.parse.quote(f"{up_title} OR {fran} easter egg OR scene breakdown OR theory OR trailer")
    gnews_items = _fetch_rss_items("Google News", f"https://news.google.com/rss/search?q={gnews_q}&hl=en-US&gl=US&ceid=US:en", limit=8)
    reddit_items = _fetch_reddit_theories(up_title.split("(")[0].strip())
    trade_items = []
    for name, feed_url in TRADE_RSS_FEEDS:
        trade_items.extend(_fetch_rss_items(name, feed_url, limit=6))

    from shorts_growth_filters import match_active_franchise as _match_active_rss
    fresh_clues = []
    for cand in (gnews_items + reddit_items + trade_items):
        if not _match_active_rss(cand.get('title', '')):
            continue
        if is_duplicate_topic(f"{cand['title']} {cand.get('summary', '')}", cand.get("link", ""), past_entries, past_urls):
            continue
        if any(tok in f"{cand['title']} {cand.get('summary', '')}".lower() for tok in _extract_keywords(f"{fran} {up_title}")):
            fresh_clues.append(cand)
        if len(fresh_clues) >= 5:
            break

    is_rumor = any(w in " ".join(c["title"].lower() for c in fresh_clues) for w in ("leak", "rumor", "insider", "reportedly"))

    cliffhanger_cfg = cfg.get("CLIFFHANGER_MODE", "AUTO").upper()
    pending_exists = get_pending_part2(sheets_svc, want_marvel=is_marvel_slot) is not None
    trigger_part1 = (slot_tag == "616" and not ff and not pending_exists and cliffhanger_cfg != "OFF")

    return {
        "slot_tag": slot_tag,
        "story_mode": "PART1_CLIFFHANGER" if trigger_part1 else "STANDALONE",
        "content_pillar": random.choice(["SCENE_DECODE_TO_THEORY", "POST_CREDITS_BREAKDOWN", "EASTER_EGG_DEEP_DIVE"]),
        "franchise": fran,
        "upcoming_title": up_title,
        "release_date": rel_date,
        "tmdb_fallback": tmdb_fb,
        "theory_angle": angle,
        "canon_facts": canon_facts,
        "music_theme": detect_music_theme(fran, up_title),
        "live_clues": fresh_clues,
        "is_rumor": is_rumor,
    }
