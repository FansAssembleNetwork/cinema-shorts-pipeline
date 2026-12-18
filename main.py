import os
import re
import time
import shutil
import tempfile
from flask import Flask, jsonify, request

from topic_selector import (
    get_sheets_service, update_enhanced_config, read_control_panel, select_topic_packet,
    enqueue_part1_cliffhanger, mark_part2_completed, log_published_short,
)
from script_engine import generate_validated_script
from audio_mixer import build_audio_track, detect_universe_slug, is_marvel_universe
from visual_composer import compose_final_video
from youtube_uploader import detect_slot_and_publish_time, upload_scheduled_short
from instagram_publisher import publish_reel, check_ig_health

app = Flask(__name__)


def _normalize_tts_narration(text):
    """Fix TTS pronunciation of multiverse numbers & slot times without altering on-screen captions."""
    t = str(text or "")
    t = re.sub(r"\bEarth[-\s]?616\b", "Earth six one six", t, flags=re.IGNORECASE)
    t = re.sub(r"(?<![:\$#\d])\b616\b", "six one six", t)
    t = re.sub(r"\bEarth[-\s]?828\b", "Earth eight two eight", t, flags=re.IGNORECASE)
    t = re.sub(r"\bEarth[-\s]?10,?005\b", "Earth ten zero zero five", t, flags=re.IGNORECASE)
    t = re.sub(r"\b6:16\b", "six sixteen", t)
    t = re.sub(r"\b1:13\b", "one thirteen", t)
    return t


@app.route("/admin/update-config", methods=["POST"])
def admin_update_config():
    try:
        sheets_svc = get_sheets_service()
        update_enhanced_config(sheets_svc)
        return jsonify({"status": "ok", "message": "Config updated (50% Marvel — 6:16 PM Earth-616 slot only)"}), 200
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@app.route("/run", methods=["POST", "GET"])
def run_pipeline():
    t_start = time.time()
    work_dir = tempfile.mkdtemp(prefix="cinema_short_")
    mode = request.args.get("mode", "scheduled").strip().lower()
    is_preview = mode in ("preview", "unlisted", "test")
    skip_log = request.args.get("nolog", "").strip().lower() in ("1", "true", "yes")
    ig_flag = request.args.get("ig", "").strip().lower()
    explicit_slot = request.args.get("slot", "").strip().upper()
    if explicit_slot in ("113", "NON_MARVEL", "NONMARVEL"):
        explicit_slot = "A113"
    franchise_filter = request.args.get("franchise", "").strip()

    try:
        print(f"[STAGE 1] Reading Sheets (mode={mode}, slot={explicit_slot or 'auto'})", flush=True)
        sheets_svc = get_sheets_service()
        cfg, past_entries, past_urls, past_media_keys = read_control_panel(sheets_svc)
        if not is_preview and cfg.get("STATUS", "ACTIVE").upper() != "ACTIVE":
            return jsonify({"status": "paused"}), 200

        slot_tag, publish_at_iso = detect_slot_and_publish_time(explicit_slot=explicit_slot, is_preview=is_preview)
        print(f"[STAGE 2] Selecting topic for slot={slot_tag} (+{time.time()-t_start:.1f}s)", flush=True)
        topic = select_topic_packet(sheets_svc, slot_tag, cfg, past_entries, past_urls, franchise_filter=franchise_filter)

        print(f"[STAGE 3] Generating script for {topic['upcoming_title']} (+{time.time()-t_start:.1f}s)", flush=True)
        script = generate_validated_script(topic, cfg, past_entries)
        if script.get("title"):
            script["title"] = re.sub(r"\bDoctor\s+Doomsday\b", "Doctor Doom", str(script["title"]), flags=re.IGNORECASE)
        if script.get("description"):
            script["description"] = re.sub(
                r"\bVerseWatch\b", "Fans Assemble Network (F.A.N.)", str(script["description"]), flags=re.IGNORECASE
            )
        beats = script.get("beats", [])
        if not beats:
            raise RuntimeError("Script engine returned zero beats.")
        for b in beats:
            if b.get("narration"):
                txt = str(b["narration"]).strip()
                txt = re.sub(r"\bEarth[-\s]+six(?:[-\s]+hundred)?(?:[-\s]+and)?[-\s]+sixteen\b", "Earth-616", txt, flags=re.IGNORECASE)
                txt = re.sub(r"\bEarth[-\s]+six[-\s]+one[-\s]+six\b", "Earth-616", txt, flags=re.IGNORECASE)
                txt = re.sub(r"\bPart\s+two\b", "Part 2", txt, flags=re.IGNORECASE)
                txt = re.sub(r"\bPart\s+one\b", "Part 1", txt, flags=re.IGNORECASE)
                txt = re.sub(r"\bVerseWatch\b", "Fans Assemble Network", txt, flags=re.IGNORECASE)
                txt = re.sub(r"\?{2,}", "?", re.sub(r"!{2,}", "!", txt))
                b["narration"] = txt

        # Guarantee closing CTA invites viewers to subscribe to Fans Assemble Network
        last_nar = beats[-1].get("narration", "")
        if "fans assemble" not in last_nar.lower():
            if re.search(r"\bsubscribe\b", last_nar, flags=re.IGNORECASE):
                beats[-1]["narration"] = re.sub(
                    r"\bsubscribe\b(?!\s+to\s+fans\s+assemble)",
                    "subscribe to Fans Assemble Network",
                    last_nar, count=1, flags=re.IGNORECASE,
                )
            else:
                beats[-1]["narration"] = f"{last_nar.rstrip('.!?')}! Hit like, comment your guess, and subscribe to Fans Assemble Network!"

        universe_slug = detect_universe_slug(
            topic.get("franchise", ""),
            topic.get("upcoming_title", ""),
            script.get("franchise", ""),
            script.get("tmdb_search_title", ""),
            script.get("music_search_query", ""),
            topic.get("music_theme", ""),
        )
        is_marvel = is_marvel_universe(
            universe_slug, topic.get("franchise", ""), topic.get("upcoming_title", ""), script.get("franchise", "")
        )
        script["_universe_slug"] = universe_slug
        script["_is_marvel"] = is_marvel
        script["_upcoming_title"] = topic.get("upcoming_title", "")

        print(f"[STAGE 4] Building audio & universe music (universe={universe_slug}, marvel_stinger={is_marvel}) (+{time.time()-t_start:.1f}s)", flush=True)
        music_query = script.get("music_search_query") or f"{topic['upcoming_title']} theme"
        tts_beats = [
            {
                **b,
                "narration": _normalize_tts_narration(b.get("narration", "")),
                "pause_after_ms": max(150, int(b.get("pause_after_ms") or 150)),
            }
            for b in beats
        ]
        stinger_info = {}
        beat_durs, total_dur, mixed_m4a, bgm_source = build_audio_track(
            tts_beats, cfg, topic.get("music_theme", "mystery_dark"), music_query, work_dir,
            universe_slug=universe_slug, is_marvel=is_marvel, stinger_out=stinger_info,
        )
        script["_marvel_stinger"] = stinger_info

        print(f"[STAGE 5] Composing visuals & video (+{time.time()-t_start:.1f}s)", flush=True)
        final_mp4 = os.path.join(work_dir, "final_short.mp4")
        visual_sources, real_pct, ai_pct, newly_used_media = compose_final_video(
            script, beat_durs, mixed_m4a, work_dir, final_mp4, past_media_keys=past_media_keys
        )

        print(f"[STAGE 6] Uploading to YouTube (+{time.time()-t_start:.1f}s)", flush=True)
        video_id = upload_scheduled_short(final_mp4, script, publish_at_iso, is_preview=is_preview)

        queue_action = "preview_queue_preserved" if is_preview else "none"
        logged_to_sheet = False
        if not skip_log:
            if not is_preview:
                if topic["story_mode"] == "PART1_CLIFFHANGER":
                    sid = enqueue_part1_cliffhanger(
                        sheets_svc, script["franchise"], script["title"],
                        script.get("cliffhanger_hook", script["title"]), script.get("part2_resolution_notes", ""),
                    )
                    queue_action = f"enqueued_{sid}"
                elif topic["story_mode"] == "PART2_RESOLUTION" and topic.get("queue_row_number"):
                    mark_part2_completed(sheets_svc, topic["queue_row_number"])
                    queue_action = f"completed_row_{topic['queue_row_number']}"

            raw_sources = " | ".join(f"{c.get('title', '')} | {c.get('link', '')}" for c in topic.get("live_clues", []))
            if newly_used_media:
                media_tag = f"[MEDIA:{','.join(newly_used_media)}]"
                raw_sources = f"{raw_sources} | {media_tag}" if raw_sources else media_tag

            log_published_short(
                sheets_svc, script["title"],
                f"[{topic['story_mode']}|{topic.get('content_pillar','')}] {topic['franchise']}: {topic['upcoming_title']}",
                video_id, raw_sources, publish_at_iso, slot_tag, is_preview=is_preview,
            )
            logged_to_sheet = True

        # STAGE 7: Cross-post to Instagram Reels (@fansassemblenetwork)
        ig_auto_cfg = str(cfg.get("IG_AUTO_POST", "ON")).strip().upper() != "OFF"
        if ig_flag in ("0", "false", "no", "off"):
            should_post_ig = False
        elif ig_flag in ("1", "true", "yes", "on"):
            should_post_ig = True
        else:
            should_post_ig = (not is_preview) and ig_auto_cfg

        ig_result = {"status": "skipped", "reason": "preview_mode" if is_preview else "disabled"}
        if should_post_ig:
            print(f"[STAGE 7] Publishing Reel to Instagram (+{time.time()-t_start:.1f}s)", flush=True)
            try:
                ig_result = publish_reel(final_mp4, script, topic=topic)
            except Exception as ig_err:
                print(f"[STAGE 7][IG WARN] Instagram publish failed (YouTube unaffected): {ig_err}", flush=True)
                ig_result = {"status": "error", "error": str(ig_err)[:400]}
        else:
            print(f"[STAGE 7] Skipping Instagram ({ig_result['reason']})", flush=True)

        elapsed = round(time.time() - t_start, 1)
        print(f"[DONE] Completed in {elapsed}s -> https://youtube.com/shorts/{video_id} (logged={logged_to_sheet})", flush=True)
        return jsonify({
            "status": "success", "version": "v21.4", "brand": "Fans Assemble Network (F.A.N.)",
            "elapsed_sec": elapsed, "slot_tag": slot_tag, "publish_at_ist": publish_at_iso,
            "story_mode": topic["story_mode"], "universe_slug": universe_slug,
            "marvel_stinger": bool(stinger_info.get("dur")), "music_query": music_query,
            "bgm_source": bgm_source, "real_pct": real_pct, "ai_pct": ai_pct,
            "visual_sources": visual_sources, "franchise": script["franchise"],
            "title": script["title"], "duration_sec": round(total_dur, 2),
            "queue_action": queue_action, "logged_to_sheet": logged_to_sheet,
            "video_id": video_id, "url": f"https://youtube.com/shorts/{video_id}",
            "instagram": ig_result,
        }), 200
    except Exception as e:
        import traceback
        print(f"[PIPELINE ERROR] {e}\n{traceback.format_exc()}", flush=True)
        return jsonify({"status": "error", "error": str(e)}), 500
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


@app.route("/health", methods=["GET"])
def health():
    from visual_composer import _load_gcs_vault, GCS_CLIP_BUCKET
    vault = _load_gcs_vault()
    return jsonify({
        "status": "ok",
        "version": "v21.4",
        "brand": "Fans Assemble Network (F.A.N.)",
        "giphy_api": "disabled_v18",
        "ai_flux": "char_dedup_strict_vision_v18_9",
        "bgm_engine": "gcs_22_universe_vault_plus_ost",
        "features": ["beat0_tmdb_logo", "22_universe_cta_like_comment_sub", "marvel_steve_rogers_stinger"],
        "apple_previews": "enabled",
        "instagram_reels": "enabled" if (os.environ.get("IG_ACCESS_TOKEN") and os.environ.get("IG_USER_ID")) else "unconfigured",
        "gcs_vault_bucket": GCS_CLIP_BUCKET or "unset",
        "gcs_vault_clips": len(vault.get("blobs") or []),
        "stinger_assets": [b.name for b in __import__("google.cloud.storage", fromlist=["Client"]).Client().bucket(GCS_CLIP_BUCKET).list_blobs(prefix="stingers/")] if GCS_CLIP_BUCKET else [],
    }), 200


@app.route("/admin/test-clips", methods=["POST", "GET"])
def admin_test_clips():
    from visual_composer import test_auto_clips_live
    res = test_auto_clips_live()
    return jsonify(res), (200 if res.get("ok") else 502)


@app.route("/admin/test-flux", methods=["POST", "GET"])
def admin_test_flux():
    import requests as _req
    cf_acc = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or os.environ.get("CF_ACCOUNT_ID") or "").strip()
    cf_tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CF_API_TOKEN") or "").strip()
    if not cf_acc or not cf_tok:
        return jsonify({"ok": False, "error": "Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN"}), 500
    headers = {"Authorization": f"Bearer {cf_tok}"}
    out = {}
    r2 = _req.post(
        f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-2-klein-4b",
        headers=headers,
        files={"prompt": (None, "cinematic dark emerald cloak and steel mask in mist"), "width": (None, "512"), "height": (None, "512")},
        timeout=(6, 25),
    )
    out["flux2_status"] = r2.status_code
    out["flux2_info"] = f"ok ({len(r2.content)} bytes)" if r2.status_code == 200 else (r2.text or "")[:240]
    r1 = _req.post(
        f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/@cf/black-forest-labs/flux-1-schnell",
        headers={**headers, "Content-Type": "application/json"},
        json={"prompt": "cinematic dark emerald cloak and steel mask in mist", "steps": 4},
        timeout=(6, 25),
    )
    out["flux1_status"] = r1.status_code
    out["flux1_info"] = f"ok ({len(r1.content)} bytes)" if r1.status_code == 200 else (r1.text or "")[:240]
    return jsonify(out), 200


@app.route("/admin/test-ig", methods=["POST", "GET"])
def admin_test_ig():
    res = check_ig_health()
    return jsonify(res), (200 if res.get("ok") else 502)
