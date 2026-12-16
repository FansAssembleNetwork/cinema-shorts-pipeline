import os
import re
import time
import requests

GRAPH_API_VERSION = os.environ.get("IG_GRAPH_VERSION", "v27.0").strip() or "v27.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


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
    raw_title = str(script.get("title") or topic.get("upcoming_title") or "Movie Theory").strip()
    title = re.sub(r"\s*#shorts\b", "", raw_title, flags=re.IGNORECASE).strip()

    raw_desc = str(script.get("description") or "").strip()
    desc_lines = []
    for line in raw_desc.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#") or "youtube.com" in s.lower():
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
    franchise = str(script.get("franchise") or topic.get("franchise") or "").split("(")[0].strip()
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
    parts.append("👇 Drop your theory below & follow @fansassemblenetwork for daily movie breakdowns!")
    parts.append(" ".join(tags[:8]))
    return "\n\n".join(parts)[:2150]


def check_ig_health():
    """Read-only check of @fansassemblenetwork identity and daily Reels publishing quota."""
    token, ig_user_id = _get_ig_config()
    if not token or not ig_user_id:
        return {"ok": False, "configured": False, "error": "IG_ACCESS_TOKEN or IG_USER_ID not set"}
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


def publish_reel(mp4_path, script, topic=None, thumb_offset_ms=2000):
    """
    Publish a local 9:16 MP4 directly to Instagram Reels via Meta's Resumable Upload API
    (graph.facebook.com + rupload.facebook.com). Requires no public GCS staging bucket.
    """
    token, ig_user_id = _get_ig_config()
    if not token or not ig_user_id:
        return {"status": "skipped", "reason": "missing_ig_credentials"}
    if not os.path.isfile(mp4_path):
        raise FileNotFoundError(f"MP4 not found for Instagram upload: {mp4_path}")

    file_size = os.path.getsize(mp4_path)
    caption = build_reel_caption(script, topic=topic)
    auth_bearer = {"Authorization": f"Bearer {token}"}

    # 1. Initialize resumable REELS container
    init_payload = {
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption,
        "share_to_feed": True,
        "thumb_offset": int(thumb_offset_ms),
    }
    if (os.environ.get("IG_LABEL_AI") or "").strip().lower() in ("1", "true", "yes"):
        init_payload["is_ai_generated"] = True

    r_init = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        headers={**auth_bearer, "Content-Type": "application/json"},
        json=init_payload,
        timeout=30,
    )
    if r_init.status_code >= 400:
        raise RuntimeError(f"IG container init failed ({r_init.status_code}): {r_init.text[:400]}")
    init_data = r_init.json()
    container_id = init_data.get("id")
    upload_uri = init_data.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{GRAPH_API_VERSION}/{container_id}"
    if not container_id:
        raise RuntimeError(f"IG container init missing id: {init_data}")
    print(f"[STAGE 7][IG] Container initialized: {container_id} ({file_size / (1024*1024):.2f} MB)", flush=True)

    # 2. Stream raw MP4 binary directly to rupload.facebook.com
    upload_headers = {
        "Authorization": f"OAuth {token}",
        "offset": "0",
        "file_size": str(file_size),
        "Content-Type": "application/octet-stream",
    }
    with open(mp4_path, "rb") as f_mp4:
        r_up = requests.post(upload_uri, headers=upload_headers, data=f_mp4, timeout=(15, 180))
    if r_up.status_code >= 400:
        raise RuntimeError(f"IG binary upload failed ({r_up.status_code}): {r_up.text[:400]}")
    print(f"[STAGE 7][IG] Binary upload ok: {r_up.text[:160]}", flush=True)

    # 3. Poll container processing status until FINISHED (max 120s)
    deadline = time.time() + 120
    last_status = "UNKNOWN"
    while time.time() < deadline:
        time.sleep(5)
        r_st = requests.get(
            f"{GRAPH_BASE}/{container_id}",
            params={"fields": "status_code,status"},
            headers=auth_bearer,
            timeout=20,
        )
        st_data = r_st.json() if r_st.content else {}
        last_status = str(st_data.get("status_code") or "").upper()
        print(f"[STAGE 7][IG] Container {container_id} status={last_status}", flush=True)
        if last_status == "FINISHED":
            break
        if last_status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"IG container processing failed: {st_data}")
    else:
        raise TimeoutError(f"IG container {container_id} timed out (last status={last_status})")

    # 4. Publish container to Reels + Feed
    r_pub = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        headers={**auth_bearer, "Content-Type": "application/json"},
        json={"creation_id": container_id},
        timeout=30,
    )
    if r_pub.status_code >= 400:
        raise RuntimeError(f"IG media_publish failed ({r_pub.status_code}): {r_pub.text[:400]}")
    pub_data = r_pub.json()
    media_id = pub_data.get("id")

    # 5. Best-effort fetch of clickable Reel permalink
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

    print(f"[STAGE 7][IG] Published Reel! media_id={media_id} url={permalink}", flush=True)
    return {
        "status": "published",
        "container_id": container_id,
        "media_id": media_id,
        "permalink": permalink,
    }
