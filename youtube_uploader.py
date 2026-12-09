import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

IST = ZoneInfo("Asia/Kolkata")
YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]


def detect_slot_and_publish_time(explicit_slot="", is_preview=False, now_ist=None):
    now_ist = now_ist or datetime.now(IST)
    forced = (explicit_slot or "").strip().upper()
    slot = forced if forced in ("616", "A113") else ("616" if 15 <= now_ist.hour < 22 else "A113")

    # In preview/unlisted mode, honor explicit slot (so testing slot=616 at 10 PM IST tests Part 1 + Story_Queue!)
    if is_preview:
        return slot, "UNLISTED_PREVIEW"

    if slot == "616":
        target = now_ist.replace(hour=18, minute=16, second=0, microsecond=0)
    else:
        base_day = now_ist + timedelta(days=1) if now_ist.hour >= 22 else now_ist
        target = base_day.replace(hour=1, minute=13, second=0, microsecond=0)

    min_allowed = now_ist + timedelta(minutes=16)
    if target < min_allowed:
        t616 = now_ist.replace(hour=18, minute=16, second=0, microsecond=0)
        ta113 = (now_ist + timedelta(days=1)).replace(hour=1, minute=13, second=0, microsecond=0)
        n616 = (now_ist + timedelta(days=1)).replace(hour=18, minute=16, second=0, microsecond=0)
        slot, target = ("616", t616) if t616 >= min_allowed else (("A113", ta113) if ta113 >= min_allowed else ("616", n616))
    return slot, target.isoformat()


def upload_scheduled_short(video_path, script, publish_at_iso, is_preview=False):
    creds = Credentials(
        token=None, refresh_token=YT_REFRESH_TOKEN, token_uri="https://oauth2.googleapis.com/token",
        client_id=YT_CLIENT_ID, client_secret=YT_CLIENT_SECRET,
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    creds.refresh(Request())
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)

    fran_raw = script.get("franchise", "")
    ftag = "".join(ch for ch in fran_raw if ch.isalnum()) or "Cinema"
    is_marvel = any(k in fran_raw.lower() for k in ("marvel", "mcu", "avengers", "spider", "x-men", "deadpool", "loki"))
    tags = (
        ["Shorts", "Marvel", "MCU", "AvengersDoomsday", "MovieTheories", "EasterEggs", ftag]
        if is_marvel
        else ["Shorts", "MovieTheories", "EasterEggs", "SceneBreakdown", "Cinema", ftag]
    )
    status_obj = {"privacyStatus": "unlisted" if is_preview else "private", "selfDeclaredMadeForKids": False}
    if not is_preview and publish_at_iso:
        status_obj["publishAt"] = publish_at_iso

    body = {
        "snippet": {
            "title": str(script["title"])[:100],
            "description": str(script["description"])[:4500],
            "tags": tags[:15],
            "categoryId": "24",
            "defaultLanguage": "en",
        },
        "status": status_obj,
    }
    media = MediaFileUpload(video_path, mimetype="video/mp4", resumable=True)
    return youtube.videos().insert(part="snippet,status", body=body, media_body=media).execute()["id"]
