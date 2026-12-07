import os
import re
import json
import time
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
PREFERRED_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash")


def _parse_json_safe(raw_text):
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt).strip()
    s, e = txt.find("{"), txt.rfind("}")
    if s != -1 and e > s:
        txt = txt[s:e + 1]
    txt = re.sub(r",\s*([}\]])", r"\1", txt)
    return json.loads(txt, strict=False)


def _discover_active_flash_models(client):
    found = []
    try:
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            methods = getattr(m, "supported_generation_methods", None) or []
            if "flash" in name.lower() and "image" not in name.lower() and "audio" not in name.lower():
                if not methods or "generateContent" in methods:
                    found.append(name)
    except Exception:
        pass
    found.sort(reverse=True)
    return found[:4]


def _call_gemini_json(client, prompt, temperature=0.68):
    tried_errors = []
    candidates = list(PREFERRED_MODELS) + ["gemini-3.5-flash-lite"]

    for idx, model_id in enumerate(candidates):
        try:
            resp = client.models.generate_content(
                model=model_id,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=temperature,
                    max_output_tokens=4096,
                ),
            )
            return _parse_json_safe(resp.text)
        except Exception as e:
            tried_errors.append(f"{model_id}: {str(e)[:140]}")
            if "404" not in str(e):
                time.sleep(2.5 * (idx + 1))

    for model_id in _discover_active_flash_models(client):
        if model_id in PREFERRED_MODELS:
            continue
        try:
            resp = client.models.generate_content(
                model=model_id,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=temperature,
                    max_output_tokens=4096,
                ),
            )
            return _parse_json_safe(resp.text)
        except Exception as e:
            tried_errors.append(f"{model_id}: {str(e)[:140]}")

    raise RuntimeError("Gemini script generation failed -> " + " | ".join(tried_errors))


def generate_validated_script(topic_packet, cfg, past_entries):
    client = genai.Client(api_key=GEMINI_API_KEY)
    mode = topic_packet["story_mode"]
    pillar = topic_packet.get("content_pillar", "SCENE_DECODE_TO_THEORY")
    channel_brief = cfg.get("CONTENT_PROMPT", "")
    avoid_titles = "\n".join(f"- {t}" for t in past_entries[:30]) or "None"

    clues_text = "\n\n".join(
        f"- [{c.get('source', 'Source')}] {c.get('title', '')}\n  {c.get('summary', '')}"
        for c in topic_packet.get("live_clues", [])
    ) or "Use real, verifiable canon movie/series scenes, official trailers, and confirmed cast/release facts."

    if mode == "PART1_CLIFFHANGER":
        ending_rule = (
            "PART 1 CLIFFHANGER ARC:\n"
            "- Beats 9-10 MUST deliver ONE real, mind-blowing payoff from the decoded clues so viewers feel rewarded.\n"
            "- Beat 11 MUST freeze on ONE specific unanswered mystery question.\n"
            "- `cliffhanger_hook` MUST summarize that EXACT Beat 11 question verbatim so Part 2 resolves the exact cliffhanger!\n"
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
            "- Decode 2 real, verifiable details from an iconic scene/trailer/post-credits moment, then escalate into a gripping theory.\n"
            "- Final beat MUST say: \"Genius theory or total stretch? Comment your guess, hit like, and subscribe for the next breakdown!\""
        )

    prompt = f"""
You are the lead writer & visual director for a viral movie & series breakdown YouTube Shorts channel (style: New Rockstars meets Easter Eggs Vault).

CHANNEL MISSION (FROM CONFIG):
{channel_brief}

FRANCHISE: {topic_packet['franchise']}
PROJECT: {topic_packet['upcoming_title']} ({topic_packet.get('release_date', '2026-2027')})
FORMAT: {pillar}
STORY MODE: {mode}
KEY ANGLE: {topic_packet['theory_angle']}

VERIFIED NEWS & FAN RESEARCH:
{clues_text}

DO NOT REPEAT THESE RECENT TOPICS:
{avoid_titles}

STRICT AUDIO-VISUAL SYNC RULES:
1. 12 BEATS (105 to 130 total words = 38 to 46 seconds). Every beat is 7 to 11 crisp, concrete visual words. ZERO greetings, ZERO made-up fake runes/lore.
2. OPTIONAL DIALOGUE: Keep `speaker: "NARRATOR"` for almost all beats. ONLY use `speaker: "ALT"` for 1 short punchy question/reaction beat if it sharpens the twist.
3. EXACT PER-BEAT VISUAL MATCHING (CRITICAL — NEVER SHOW RANDOM POSTERS!):
   For EVERY SINGLE BEAT, specify:
   - `visual_mode`:
     * `"ai_scene"` whenever the beat mentions a specific unfilmed scene, theory visual, iconic object, or character moment that generic backdrops won't match (e.g., Loki's glowing green Yggdrasil timeline tree, Doctor Doom's iron mask and emerald hooded cloak, a decaying universe branch, Council of Kangs, Spider-Man facing Doom). Aim for **7 to 10 `"ai_scene"` beats** so almost every single line matches 100%!
     * `"tmdb_still"` ONLY when a real still from a specific released movie/TV show fits well (e.g., Tony Stark in Endgame, Loki at the TVA, Spider-Man in No Way Home).
   - `beat_tmdb_title`: The EXACT released movie/TV show title for THIS beat (e.g., `"Loki"`, `"Spider-Man: No Way Home"`, `"Avengers: Endgame"`, `"Ant-Man and the Wasp: Quantumania"`, `"Dune: Part Two"`). NEVER reuse one movie title across unrelated beats!
   - `expected_subject`: Short 3-6 word description of what MUST appear in the image for Vision verification (e.g., `"glowing green multiverse tree in space"`, `"armored villain in green hooded cloak"`, `"Spider-Man in red and blue suit"`).
   - `ai_scene_prompt`: Ultra-vivid, concrete 35-55 word cinematic film-still prompt for FLUX describing exact subject, costume/colors, facial expression, environment, dramatic volumetric lighting, shallow depth of field, movie still look, NO text, NO letters, NO collage, NO poster layout.
   - `scene_clip_query`: Exact 4-6 word YouTube scene search query for this specific moment (e.g., `"Loki season 2 Yggdrasil tree scene"`).
   - `callout_type`: `"red_arrow"` or `"red_circle"` on AT MOST 2 beats where one clear object is explicitly pointed out; `"none"` otherwise.
   - `callout_target`: Exact 2-4 word object name if `callout_type != "none"`, else `""`.
4. MOVIE-MATCHED MUSIC: Output a 3-6 word `music_search_query` matching this movie/series' iconic sound.
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence curiosity summary + 'New breakdowns & theories drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "{topic_packet.get('tmdb_fallback', topic_packet['upcoming_title'])}",
  "music_search_query": "Exact 3-6 word soundtrack/theme query",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, exact 6-12 word summary matching Beat 11's mystery; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff answering Beat 11; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR | ALT",
      "narration": "7 to 11 crisp, visual words",
      "visual_mode": "ai_scene | tmdb_still",
      "beat_tmdb_title": "Exact released movie or series for THIS beat",
      "expected_subject": "3 to 6 word visual subject that must appear on screen",
      "ai_scene_prompt": "Ultra-vivid cinematic film still prompt describing exact scene, lighting, colors, composition, no text, no poster",
      "scene_clip_query": "Exact YouTube scene query for this beat",
      "callout_type": "none | red_arrow | red_circle",
      "callout_target": "",
      "motion": "zoom_in | zoom_out | pan_left | pan_right | shake_hit",
      "pause_after_ms": 90
    }}
  ]
}}
"""
    return _call_gemini_json(client, prompt, temperature=0.68)
