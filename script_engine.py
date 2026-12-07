import os
import re
import json
import time
import requests
from topic_selector import is_duplicate_topic

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
FAST_GEMINI_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")


def _parse_json_safe(raw_text):
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt).strip()
    s, e = txt.find("{"), txt.rfind("}")
    if s != -1 and e > s:
        txt = txt[s:e + 1]
    txt = re.sub(r",\s*([}\]])", r"\1", txt)
    return json.loads(txt, strict=False)


def _call_gemini_rest_json(model_id, prompt, temperature=0.68):
    """Direct REST call with strict 15s read timeout — impossible to hang for 9 minutes."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
    r = requests.post(
        url,
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_API_KEY},
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": temperature,
                "maxOutputTokens": 4096,
            },
        },
        timeout=(5, 15),
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:160]}")
    data = r.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return _parse_json_safe(text)


def _call_cloudflare_llm_json(prompt, temperature=0.65):
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        raise RuntimeError("Cloudflare LLM fallback unavailable (missing credentials)")
    last_err = None
    for cf_model in ("@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/meta/llama-3.1-8b-instruct-fast"):
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{cf_model}"
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
                json={
                    "messages": [
                        {"role": "system", "content": "Return ONLY a valid raw JSON object matching the exact schema requested. No markdown fences or commentary."},
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": 3600,
                    "temperature": temperature,
                },
                timeout=(5, 30),
            )
            if r.status_code != 200:
                last_err = f"{cf_model}: HTTP {r.status_code} {r.text[:140]}"
                continue
            res_val = (r.json().get("result") or {}).get("response")
            parsed = res_val if isinstance(res_val, dict) else _parse_json_safe(str(res_val or ""))
            if isinstance(parsed, dict) and parsed.get("beats"):
                print(f"[SCRIPT FALLBACK] Generated via Cloudflare {cf_model}", flush=True)
                return parsed
            last_err = f"{cf_model}: missing beats"
        except Exception as e:
            last_err = f"{cf_model}: {str(e)[:140]}"
    raise RuntimeError(f"Cloudflare LLM failed -> {last_err}")


def _call_llm_json(prompt, temperature=0.68):
    tried_errors = []
    for model_id in FAST_GEMINI_MODELS:
        try:
            parsed = _call_gemini_rest_json(model_id, prompt, temperature=temperature)
            if isinstance(parsed, dict) and parsed.get("beats"):
                print(f"[SCRIPT] Generated via Gemini {model_id}", flush=True)
                return parsed
        except Exception as e:
            err_msg = f"{model_id}: {str(e)[:120]}"
            print(f"[SCRIPT GEMINI SKIP] {err_msg}", flush=True)
            tried_errors.append(err_msg)

    try:
        return _call_cloudflare_llm_json(prompt, temperature=temperature)
    except Exception as cf_err:
        tried_errors.append(str(cf_err))

    raise RuntimeError("All LLM providers failed -> " + " | ".join(tried_errors))


def generate_validated_script(topic_packet, cfg, past_entries):
    mode = topic_packet["story_mode"]
    pillar = topic_packet.get("content_pillar", "SCENE_DECODE_TO_THEORY")
    channel_brief = cfg.get("CONTENT_PROMPT", "")
    avoid_titles = "\n".join(f"- {t}" for t in past_entries[-45:]) or "None"

    clues_text = "\n\n".join(
        f"- [{c.get('source', 'Source')}] {c.get('title', '')}\n  {c.get('summary', '')}"
        for c in topic_packet.get("live_clues", [])
    ) or "Use real, verifiable canon movie/series scenes, official trailers, and confirmed cast/release facts."

    if mode == "PART1_CLIFFHANGER":
        ending_rule = (
            "PART 1 CLIFFHANGER ARC:\n"
            "- Beats 9-10 MUST deliver ONE real, mind-blowing payoff from the decoded clues.\n"
            "- Beat 11 MUST freeze on ONE specific unanswered mystery question.\n"
            "- `cliffhanger_hook` MUST summarize that EXACT Beat 11 question verbatim so Part 2 resolves it.\n"
            "- Beat 12 (Final CTA) MUST say: \"Hit like, drop your guess below, and subscribe now—Part 2 drops next with the shocking answer!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'):\n"
            f"- Beat 1 MUST open directly with: \"Remember that wild cliffhanger about {topic_packet.get('cliffhanger_hook')}?\"\n"
            f"- Deliver the full payoff using: {topic_packet.get('resolution_notes', '')}\n"
            "- Final beat MUST say: \"Genius breakdown or total stretch? Comment below, hit like, and subscribe for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE CURIOSITY ARC:\n"
            "- Decode 2 real, verifiable details from iconic canon scenes/trailers/post-credits moments, then escalate into a gripping theory.\n"
            "- Final beat MUST say: \"Genius theory or total stretch? Comment your guess, hit like, and subscribe for the next breakdown!\""
        )

    base_prompt = f"""
You are the lead writer & visual director for a viral movie & series breakdown YouTube Shorts channel (style: New Rockstars meets Easter Eggs Vault).

CHANNEL MISSION:
{channel_brief}

FRANCHISE: {topic_packet['franchise']}
PROJECT: {topic_packet['upcoming_title']} ({topic_packet.get('release_date', '2026-2027')})
FORMAT: {pillar}
STORY MODE: {mode}
KEY ANGLE: {topic_packet['theory_angle']}

VERIFIED NEWS & RESEARCH:
{clues_text}

ANTI-REPEAT BAN LIST (DO NOT REPEAT THESE PAST SHORTS):
{avoid_titles}

RULES (VARIABLE HYBRID: >=40% AI MINIMUM, UP TO 60% REAL CUTS):
1. EXACTLY 12 BEATS (105 to 130 words = 38 to 46 seconds). Each beat is 7 to 11 crisp, visual words. NEVER invent fake trailer frame numbers or runes.
2. Keep `speaker: "NARRATOR"` for most beats; use `speaker: "ALT"` for at most 1-2 short reaction/question lines ONLY when it sharpens pacing.
3. Tag AT LEAST 5 BEATS as `visual_mode: "ai_scene"` (unfilmed twists, close-up props, Doomsday reveals) and UP TO 7 BEATS as `visual_mode: "real_scene"` (from ALREADY RELEASED movies/series). Every beat must have a completely distinct visual subject and `ai_scene_prompt`.
4. For `"real_scene"` beats, set `beat_tmdb_title` to an ALREADY RELEASED movie or TV show (e.g., `"Avengers: Endgame"`, `"Loki"`, `"Spider-Man: No Way Home"`, `"Dune: Part Two"`).
5. `callout_type`: `"red_arrow"` or `"red_circle"` on AT MOST 2 beats with one clear physical object; `"none"` otherwise.
6. Output a 3-6 word `music_search_query` matching this franchise's iconic sound.
7. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity, unique title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence curiosity summary + 'New breakdowns & theories drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "{topic_packet.get('tmdb_fallback', topic_packet['upcoming_title'])}",
  "music_search_query": "Exact 3-6 word soundtrack/theme query",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, exact 6-12 word summary matching Beat 11; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff answering Beat 11; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR | ALT",
      "narration": "7 to 11 crisp, visual words",
      "visual_mode": "real_scene | ai_scene",
      "beat_tmdb_title": "Already-released movie or TV show title",
      "expected_subject": "3 to 6 word visual subject that must appear on screen",
      "scene_clip_query": "Exact YouTube scene or official trailer clip query",
      "ai_scene_prompt": "Unique vivid 35mm cinematic movie still prompt describing exact scene, lighting, colors, no text, no poster",
      "callout_type": "none | red_arrow | red_circle",
      "callout_target": "",
      "motion": "zoom_in | zoom_out | pan_left | pan_right | shake_hit",
      "pause_after_ms": 90
    }}
  ]
}}
"""
    script = _call_llm_json(base_prompt, temperature=0.70)

    if mode != "PART2_RESOLUTION" and is_duplicate_topic(script.get("title", ""), "", past_entries, set()):
        print(f"[DEDUP RETRY] Title '{script.get('title')}' overlapped past Shorts; regenerating...", flush=True)
        retry_prompt = (
            base_prompt
            + f"\n\nCRITICAL: Previous title '{script.get('title')}' overlapped a published Short. Pick a completely different scene, clue, and title!"
        )
        script = _call_llm_json(retry_prompt, temperature=0.82)

    return script
