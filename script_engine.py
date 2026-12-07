import os
import re
import json
import time
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
PREFERRED_MODELS = ("gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash")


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
    # Prefer newer versions (3.x before 2.x)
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

    # Auto-discover live models if preferred list failed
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
            "- Beat 11 MUST freeze on an even bigger unanswered mystery that creates intense curiosity.\n"
            "- Beat 12 (Final CTA) MUST say: \"Hit like, drop your guess below, and subscribe now—Part 2 drops next with the shocking answer!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'):\n"
            f"- Beat 1 MUST open with: \"Remember that hidden clue about {topic_packet.get('cliffhanger_hook')}?\"\n"
            f"- Deliver the full payoff using: {topic_packet.get('resolution_notes', '')}\n"
            "- Final beat MUST say: \"Genius breakdown or total stretch? Comment below, hit like, and subscribe for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE CURIOSITY ARC:\n"
            "- First decode 2 real, verifiable details from an iconic scene/trailer/post-credits moment.\n"
            "- Then connect those details into a spine-tingling theory that reframes what audiences think will happen.\n"
            "- Final beat MUST say: \"Genius theory or total stretch? Comment your guess, hit like, and subscribe for the next breakdown!\""
        )

    prompt = f"""
You are the lead writer & editor for a viral, deeply-researched movie & series breakdown YouTube Shorts channel (style: New Rockstars meets Easter Eggs Vault).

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

STRICT QUALITY & CURIOSITY RULES:
1. RESEARCH INTEGRITY (ZERO MADE-UP FLUFF): NEVER invent fake symbols, fake runes, or fake studio confirmations. Every clue must be grounded in actual canon events, real actor/director confirmations, or explicitly framed as a fan theory.
2. HIGH-CURIOSITY PACING (12 TO 14 BEATS, 105 TO 135 WORDS = 38 TO 48 SECONDS):
   - Beat 1 (0-3s): Start with an irresistible paradox or hidden connection—NO greetings, NO generic openers.
   - Every beat: 7 to 11 crisp, visual words.
   - OPTIONAL DIALOGUE: Keep `speaker: "NARRATOR"` for almost all beats. ONLY use `speaker: "ALT"` for 1 short punchy question/reaction beat if it genuinely makes the twist hit harder.
3. VISUAL-TO-SCRIPT SYNC & SMART CALLOUTS:
   - `visual_source`: Use `"tmdb_still"` for general character/film moments, `"trailer"` for 1-2 action moments, and `"ai_scene"` for up to 4 beats showing a specific unfilmed Doomsday/theory visual or close-up object.
   - `callout_type`: Use `"red_arrow"` or `"red_circle"` on AT MOST 2 BEATS where a single unmistakable physical object/face is directly named in the narration. Set `"none"` on all other beats!
   - `callout_target`: If `callout_type != "none"`, write the exact 2-4 word visual target to locate in the image. Leave `""` when `callout_type == "none"`.
4. MOVIE-MATCHED MUSIC: Output a clean 3-6 word `music_search_query` matching the iconic vibe of this exact movie/series (e.g. "Avengers epic orchestral theme", "House of the Dragon cello theme", "Dune Hans Zimmer ambient theme", "Harry Potter mystical orchestral theme").
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence curiosity summary + 'New breakdowns & theories drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags (#Shorts #Marvel #AvengersDoomsday #MovieTheories)",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "{topic_packet.get('tmdb_fallback', topic_packet['upcoming_title'])}",
  "music_search_query": "Exact 3-6 word soundtrack/theme query for this movie or series",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, 6-10 word hook for Part 2; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR | ALT",
      "narration": "7 to 11 crisp, visual, curiosity-driven words",
      "visual_source": "tmdb_still | trailer | ai_scene",
      "trailer_search": "Official movie trailer or scene search query",
      "ai_scene_prompt": "Detailed 3D cinematic movie still showing the exact subject & clue, dramatic rim lighting, no text",
      "callout_type": "none | red_arrow | red_circle",
      "callout_target": "Exact 2-4 word object in the frame if callout_type != none, else empty string",
      "motion": "zoom_in | zoom_out | pan_left | pan_right | shake_hit",
      "pause_after_ms": 90
    }}
  ]
}}
"""
    return _call_gemini_json(client, prompt, temperature=0.68)
