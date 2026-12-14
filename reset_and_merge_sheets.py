import os
import google.auth
from googleapiclient.discovery import build

CONTROL_ID = os.environ["SPREADSHEET_ID"]
UNIVERSES_ID = os.environ.get("UNIVERSES_SHEET_ID", "")

creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/spreadsheets"])
svc = build("sheets", "v4", credentials=creds, cache_discovery=False)

meta = svc.spreadsheets().get(spreadsheetId=CONTROL_ID).execute()
existing_tabs = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta.get("sheets", [])}

def ensure_tab(title):
    if title not in existing_tabs:
        res = svc.spreadsheets().batchUpdate(
            spreadsheetId=CONTROL_ID,
            body={"requests": [{"addSheet": {"properties": {"title": title}}}]},
        ).execute()
        existing_tabs[title] = res["replies"][0]["addSheet"]["properties"]["sheetId"]

for tab in ("Config", "Published_Log", "Story_Queue", "Active Universes", "2026-2031 Hype Calendar"):
    ensure_tab(tab)

# 1. Reset Config tab
svc.spreadsheets().values().clear(spreadsheetId=CONTROL_ID, range="Config!A1:D30").execute()
config_rows = [
    ["Setting", "Value"],
    ["CONTENT_PROMPT", "Decode hidden movie/series scenes, post-credits details, Easter eggs, and build high-curiosity fan theories & rumor trials. Prioritize Marvel (>50%, especially Avengers: Doomsday & upcoming MCU) plus top global franchises (DCU, Pixar, Spider-Verse, Harry Potter HBO, Dune, Star Wars, Stranger Things, Anime) for all-age USA & India audiences."],
    ["LANGUAGE_CODE", "en-US"],
    ["VOICE_NARRATOR", "en-US-Chirp3-HD-Charon"],
    ["VOICE_DIALOGUE_ALT", "en-US-Chirp3-HD-Charon"],
    ["MARVEL_WEIGHT_PCT", "60"],
    ["CLIFFHANGER_MODE", "AUTO"],
    ["STATUS", "ACTIVE"],
]
svc.spreadsheets().values().update(
    spreadsheetId=CONTROL_ID, range="Config!A1:B8",
    valueInputOption="RAW", body={"values": config_rows}
).execute()

# 2. Wipe old tech-roast rows from Published_Log and set clean 8-column schema
svc.spreadsheets().values().clear(spreadsheetId=CONTROL_ID, range="Published_Log!A1:Z1000").execute()
pub_headers = [["Timestamp", "Title", "Summary", "Video_ID", "URL", "Raw_Sources", "Publish_Time_IST", "Slot_Tag"]]
svc.spreadsheets().values().update(
    spreadsheetId=CONTROL_ID, range="Published_Log!A1:H1",
    valueInputOption="RAW", body={"values": pub_headers}
).execute()

# 3. Reset Story_Queue headers
svc.spreadsheets().values().clear(spreadsheetId=CONTROL_ID, range="Story_Queue!A1:Z500").execute()
queue_headers = [["Series_ID", "Franchise", "Part1_Title", "Part1_Cliffhanger_Hook", "Part2_Resolution_Notes", "Status", "Created_Timestamp"]]
svc.spreadsheets().values().update(
    spreadsheetId=CONTROL_ID, range="Story_Queue!A1:G1",
    valueInputOption="RAW", body={"values": queue_headers}
).execute()

# 4. Merge Active Universes & 2026-2031 Hype Calendar from secondary sheet into YT_Shorts_Control_Panel
if UNIVERSES_ID and UNIVERSES_ID != CONTROL_ID:
    for tab_name, rng in (("Active Universes", "A1:K60"), ("2026-2031 Hype Calendar", "A1:F80")):
        try:
            src_vals = svc.spreadsheets().values().get(
                spreadsheetId=UNIVERSES_ID, range=f"'{tab_name}'!{rng}"
            ).execute().get("values", [])
            if src_vals:
                svc.spreadsheets().values().clear(spreadsheetId=CONTROL_ID, range=f"'{tab_name}'!A1:Z200").execute()
                svc.spreadsheets().values().update(
                    spreadsheetId=CONTROL_ID, range=f"'{tab_name}'!A1",
                    valueInputOption="RAW", body={"values": src_vals}
                ).execute()
                print(f"MERGED tab '{tab_name}' ({len(src_vals)} rows) into main sheet.")
        except Exception as e:
            print(f"SKIPPED merge for '{tab_name}': {e}")

print("OK: Main automation sheet reset & merged cleanly!")
