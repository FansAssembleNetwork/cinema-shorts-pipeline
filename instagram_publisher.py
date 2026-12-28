import datetime
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import requests

GRAPH_API_VERSION = os.environ.get("IG_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"
GCS_STAGE_BUCKET = (
    os.environ.get("IG_GCS_BUCKET")
    or os.environ.get("GCS_CLIP_BUCKET")
    or "versewatch-clips-yt-shorts-auto-hub"
).strip()


def _get_ig_config():
    token = (os.environ.get("IG_ACCESS_TOKEN") or "").strip()
    ig_user_id = (os.environ.get("IG_USER_ID") or "").strip()
    return token, ig_user_id


def _clean_hashtag(text):
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", str(text or ""))
    return f"#{cleaned}" if len(cleaned) >= 3 else ""


def build_reel_caption(script, topic=None):
    """Build an Instagram Reels-optimized caption from the YouTube Short script."""
    topic = topic or {}
    raw_title = str(
        script.get("title") or topic.get("upcoming_title") or "Movie Theory"
    ).strip()
    title = re.sub(r"\s*#shorts\b", "", raw_title, flags=re.IGNORECASE).strip()

    raw_desc = str(script.get("description") or "").strip()
    desc_lines = []
    for line in raw_desc.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "youtube.com" in s.lower():
            continue
        s = re.sub(r"#shorts\b", "", s, flags=re.IGNORECASE).strip()
        if s:
            desc_lines.append(s)
    summary = " ".join(desc_lines[:2]).strip()
    if len(summary) > 320:
        summary = summary[:317].rstrip() + "..."

    tags = []
    seen = set()

    def _add_tag(t):
        if not t:
            return
        k = t.lower()
        if k not in seen:
            seen.add(k)
            tags.append(t)

    up_title = str(topic.get("upcoming_title") or "").split("(")[0].strip()
    franchise = str(
        script.get("franchise") or topic.get("franchise") or ""
    ).split("(")[0].strip()
    _add_tag(_clean_hashtag(up_title))
    _add_tag(_clean_hashtag(franchise))
    if script.get("_is_marvel"):
        _add_tag("#Marvel")
        _add_tag("#MCU")
    _add_tag("#MovieTheories")
    _add_tag("#Reels")
    _add_tag("#FansAssembleNetwork")

    parts = [f"🎬 {title}"]
    if summary and summary.lower() != title.lower():
        parts.append(summary)
    parts.append(
        "👇 Drop your theory below & follow @fans.assemble.network "
        "for daily movie breakdowns!"
    )
    parts.append(" ".join(tags[:8]))
    return "\n\n".join(parts)[:2150]


def check_ig_health():
    """Read-only check of @fans.assemble.network identity and Reels quota."""
    token, ig_user_id = _get_ig_config()
    if not token or not ig_user_id:
        return {
            "ok": False,
            "configured": False,
            "error": "IG_ACCESS_TOKEN or IG_USER_ID not set",
        }
    headers = {"Authorization": f"Bearer {token}"}
    try:
        r_acc = requests.get(
            f"{GRAPH_BASE}/{ig_user_id}",
            params={"fields": "id,username,followers_count,media_count"},
            headers=headers,
            timeout=15,
        )
        r_q = requests.get(
            f"{GRAPH_BASE}/{ig_user_id}/content_publishing_limit",
            params={"fields": "config,quota_usage"},
            headers=headers,
            timeout=15,
        )
        acc_json = r_acc.json() if r_acc.content else {}
        q_json = r_q.json() if r_q.content else {}
        ok = (r_acc.status_code == 200) and (r_q.status_code == 200)
        return {
            "ok": ok,
            "configured": True,
            "graph_version": GRAPH_API_VERSION,
            "account": acc_json,
            "quota": q_json.get("data", q_json),
        }
    except Exception as e:
        return {"ok": False, "configured": True, "error": str(e)}


def _transcode_ig_safe_mp4(src_mp4, dst_mp4):
    """Transcode to strict Meta Reels spec with matched audio/video lengths (-shortest)."""
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    vf = (
        "scale=1080:1920:force_original_aspect_ratio=decrease,"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    cmd = [
        ffmpeg, "-y", "-i", src_mp4,
        "-vf", vf,
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
        "-preset", "veryfast", "-crf", "23",
        "-maxrate", "3500k", "-bufsize", "7000k",
        "-r", "30", "-g", "60",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-shortest",
        "-movflags", "+faststart",
        dst_mp4,
    ]
    res = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120
    )
    if (
        res.returncode != 0
        or not os.path.isfile(dst_mp4)
        or os.path.getsize(dst_mp4) < 10000
    ):
        err_tail = (res.stderr or b"").decode("utf-8", errors="ignore")[-300:]
        raise RuntimeError(f"ffmpeg IG transcode failed: {err_tail}")
    return dst_mp4


def _stage_mp4_to_gcs_signed_url(mp4_path, ttl_minutes=60):
    """Upload MP4 to temporary GCS blob & return (signed_https_url, blob)."""
    import google.auth
    from google.auth.transport.requests import Request as GoogleAuthRequest
    from google.cloud import storage

    if not GCS_STAGE_BUCKET:
        raise RuntimeError("GCS_STAGE_BUCKET not configured")

    creds, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    creds.refresh(GoogleAuthRequest())

    sa_email = getattr(creds, "service_account_email", None)
    if not sa_email or sa_email == "default":
        r_meta = requests.get(
            "http://metadata.google.internal/computeMetadata/v1/"
            "instance/service-accounts/default/email",
            headers={"Metadata-Flavor": "Google"},
            timeout=5,
        )
        if r_meta.status_code == 200 and r_meta.text.strip():
            sa_email = r_meta.text.strip()

    client = storage.Client(credentials=creds)
    bucket = client.bucket(GCS_STAGE_BUCKET)
    blob_name = f"tmp_ig_reels/reel_{int(time.time())}_{uuid.uuid4().hex[:8]}.mp4"
    blob = bucket.blob(blob_name)
    blob.upload_from_filename(mp4_path, content_type="video/mp4")

    sign_kwargs = {
        "version": "v4",
        "expiration": datetime.timedelta(minutes=ttl_minutes),
        "method": "GET",
    }
    if not hasattr(creds, "sign_bytes"):
        if not sa_email or not creds.token:
            raise RuntimeError("Missing service_account_email/token for V4 signing")
        sign_kwargs["service_account_email"] = sa_email
        sign_kwargs["access_token"] = creds.token

    signed_url = blob.generate_signed_url(**sign_kwargs)
    print(
        f"[STAGE 7][IG] Staged to GCS signed URL: gs://{GCS_STAGE_BUCKET}/{blob_name}",
        flush=True,
    )
    return signed_url, blob


def _poll_and_publish_container(container_id, token, ig_user_id):
    """Poll container asynchronously until FINISHED, publish, and fetch permalink."""
    auth_bearer = {"Authorization": f"Bearer {token}"}
    deadline = time.time() + 240
    last_status = "UNKNOWN"
    while time.time() < deadline:
        time.sleep(6)
        try:
            r_st = requests.get(
                f"{GRAPH_BASE}/{container_id}",
                params={"fields": "status_code,status"},
                headers=auth_bearer,
                timeout=20,
            )
            if r_st.status_code >= 500:
                continue
            st_data = r_st.json() if r_st.content else {}
        except Exception:
            continue
        last_status = str(st_data.get("status_code") or "").upper()
        print(
            f"[STAGE 7][IG] Container {container_id} status={last_status}",
            flush=True,
        )
        if last_status == "FINISHED":
            break
        if last_status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"IG container processing failed: {st_data}")
    else:
        raise TimeoutError(
            f"IG container {container_id} timed out (last status={last_status})"
        )

    pub_data = None
    for pub_try in range(3):
        r_pub = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media_publish",
            headers={**auth_bearer, "Content-Type": "application/json"},
            json={"creation_id": container_id},
            timeout=30,
        )
        if r_pub.status_code < 400:
            pub_data = r_pub.json()
            break
        if pub_try < 2 and ("9007" in r_pub.text or r_pub.status_code >= 500):
            time.sleep(6)
            continue
        raise RuntimeError(
            f"IG media_publish failed ({r_pub.status_code}): {r_pub.text[:400]}"
        )

    media_id = (pub_data or {}).get("id")
    permalink = ""
    if media_id:
        try:
            r_link = requests.get(
                f"{GRAPH_BASE}/{media_id}",
                params={"fields": "permalink,shortcode"},
                headers=auth_bearer,
                timeout=15,
            )
            if r_link.status_code == 200:
                permalink = r_link.json().get("permalink", "")
        except Exception:
            pass

    print(
        f"[STAGE 7][IG] Published Reel! media_id={media_id} url={permalink}",
        flush=True,
    )
    return {
        "status": "published",
        "container_id": container_id,
        "media_id": media_id,
        "permalink": permalink,
    }


def _publish_via_video_url(mp4_path, caption, token, ig_user_id, thumb_offset_ms):
    """Primary path: async GCS signed video_url (bypasses rupload 32s cutoff)."""
    auth_bearer = {"Authorization": f"Bearer {token}"}
    blob = None
    try:
        signed_url, blob = _stage_mp4_to_gcs_signed_url(mp4_path, ttl_minutes=60)
        init_payload = {
            "media_type": "REELS",
            "video_url": signed_url,
            "caption": caption,
            "share_to_feed": True,
            "thumb_offset": int(thumb_offset_ms),
        }
        if (os.environ.get("IG_LABEL_AI") or "").strip().lower() in (
            "1", "true", "yes"
        ):
            init_payload["is_ai_generated"] = True

        r_init = requests.post(
            f"{GRAPH_BASE}/{ig_user_id}/media",
            headers={**auth_bearer, "Content-Type": "application/json"},
            json=init_payload,
            timeout=30,
        )
        if r_init.status_code >= 400:
            raise RuntimeError(
                f"IG video_url init failed ({r_init.status_code}): {r_init.text[:400]}"
            )
        container_id = (r_init.json() or {}).get("id")
        if not container_id:
            raise RuntimeError(f"IG video_url init missing id: {r_init.text[:300]}")
        print(
            f"[STAGE 7][IG] Async video_url container created: {container_id}",
            flush=True,
        )
        return _poll_and_publish_container(container_id, token, ig_user_id)
    finally:
        if blob is not None:
            try:
                blob.delete()
                print("[STAGE 7][IG] Cleaned up temp GCS Reel blob", flush=True)
            except Exception as ce:
                print(f"[STAGE 7][IG WARN] Temp GCS cleanup skipped: {ce}", flush=True)


def _publish_via_rupload(mp4_path, caption, token, ig_user_id, thumb_offset_ms):
    """Fallback path: direct resumable upload to rupload.facebook.com."""
    file_size = os.path.getsize(mp4_path)
    auth_bearer = {"Authorization": f"Bearer {token}"}
    init_payload = {
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption,
        "share_to_feed": True,
        "thumb_offset": int(thumb_offset_ms),
    }
    if (os.environ.get("IG_LABEL_AI") or "").strip().lower() in (
        "1", "true", "yes"
    ):
        init_payload["is_ai_generated"] = True

    r_init = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        headers={**auth_bearer, "Content-Type": "application/json"},
        json=init_payload,
        timeout=30,
    )
    if r_init.status_code >= 400:
        raise RuntimeError(
            f"IG rupload init failed ({r_init.status_code}): {r_init.text[:400]}"
        )
    init_data = r_init.json()
    container_id = init_data.get("id")
    upload_uri = init_data.get("uri") or (
        f"https://rupload.facebook.com/ig-api-upload/"
        f"{GRAPH_API_VERSION}/{container_id}"
    )
    if not container_id:
        raise RuntimeError(f"IG rupload init missing id: {init_data}")
    mb = file_size / (1024 * 1024)
    print(
        f"[STAGE 7][IG] Fallback rupload container: {container_id} ({mb:.2f} MB)",
        flush=True,
    )

    upload_headers = {
        "Authorization": f"OAuth {token}",
        "offset": "0",
        "file_size": str(file_size),
    }
    with open(mp4_path, "rb") as f_mp4:
        mp4_bytes = f_mp4.read()
    r_up = requests.post(
        upload_uri, headers=upload_headers, data=mp4_bytes, timeout=(15, 180)
    )
    if r_up.status_code >= 400:
        raise RuntimeError(
            f"IG binary upload failed ({r_up.status_code}): {r_up.text[:400]}"
        )
    return _poll_and_publish_container(container_id, token, ig_user_id)


def publish_reel(mp4_path, script, topic=None, thumb_offset_ms=2000):
    """Publish 9:16 MP4 to Instagram Reels via async GCS signed video_url."""
    token, ig_user_id = _get_ig_config()
    if not token or not ig_user_id:
        return {"status": "skipped", "reason": "missing_ig_credentials"}
    if not os.path.isfile(mp4_path):
        raise FileNotFoundError(f"MP4 not found for Instagram upload: {mp4_path}")

    caption = build_reel_caption(script, topic=topic)
    orig_mb = os.path.getsize(mp4_path) / (1024 * 1024)
    tmp_ig_mp4 = None

    try:
        try:
            fd, p = tempfile.mkstemp(prefix="ig_reel_", suffix=".mp4")
            os.close(fd)
            tmp_ig_mp4 = _transcode_ig_safe_mp4(mp4_path, p)
            lt_mb = os.path.getsize(tmp_ig_mp4) / (1024 * 1024)
            print(
                f"[STAGE 7][IG] Prepared IG-spec MP4: {orig_mb:.2f} MB -> {lt_mb:.2f} MB",
                flush=True,
            )
            target_mp4 = tmp_ig_mp4
        except Exception as te:
            print(f"[STAGE 7][IG WARN] Transcode skipped, using original: {te}", flush=True)
            target_mp4 = mp4_path

        url_err = None
        for attempt in range(1, 3):
            try:
                return _publish_via_video_url(
                    target_mp4, caption, token, ig_user_id, thumb_offset_ms
                )
            except Exception as e:
                url_err = e
                print(
                    f"[STAGE 7][IG WARN] Async video_url attempt {attempt}/2 failed: {e}",
                    flush=True,
                )
                msg_low = str(e).lower()
                if any(
                    k in msg_low
                    for k in (
                        "error validating access token",
                        "session has expired",
                        "permission",
                        '"code":190',
                        '"code":10',
                        '"code":200',
                        "5258005",
                        "api access blocked",
                    )
                ):
                    raise
                if "sign" in msg_low or "403" in msg_low or "iam" in msg_low:
                    break
                if attempt == 1:
                    time.sleep(5)

        print("[STAGE 7][IG] Falling back to rupload.facebook.com...", flush=True)
        try:
            return _publish_via_rupload(
                target_mp4, caption, token, ig_user_id, thumb_offset_ms
            )
        except Exception as ru_err:
            raise RuntimeError(
                f"video_url failed ({url_err}) AND rupload failed ({ru_err})"
            )
    finally:
        if tmp_ig_mp4 and os.path.isfile(tmp_ig_mp4):
            try:
                os.remove(tmp_ig_mp4)
            except OSError:
                pass
