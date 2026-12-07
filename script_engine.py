import os
import re
import json
import time
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
MODEL_CHAIN = ("gemini-3.8-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash")


def _parse_json_safe(raw_text):
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt).strip()
    s, e = txt.find("{"), txt.rfind("}")
    if s != -1 and e > s:
        txt = txt[s:e + 1]
    txt = re.sub(r",\s*([}\]])", r"\1", txt)
    return json.loads(txt, strict=False)


def _call_gemini_json(client, prompt, temperature=0.72):
    last_err = None
    for idx, model_id in enumerate(MODEL_CHAIN):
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
            last_err = e
            time.sleep(2.0 * (idx + 1))
    raise RuntimeError(f"Gemini script generation failed: {last_err}")


def generate_validated_script(topic_packet, past_entries):
    client = genai.Client(api_key=GEMINI_API_KEY)
    mode = topic_packet["story_mode"]
    pillar = topic_packet.get("content_pillar", "SCENE_DECODE_TO_THEORY")
    avoid_titles = "\n".join(f"- {t}" for t in past_entries[:30]) or "None"

    clues_text = "\n\n".join(
        f"- [{c.get('source', 'Source')}] {c.get('title', '')}\n  {c.get('summary', '')}"
        for c in topic_packet.get("live_clues", [])
    ) or "Use real canon scenes, post-credits details, and confirmed upcoming release details."

    if mode == "PART1_CLIFFHANGER":
        ending_rule = (
            "PART 1 CLIFFHANGER ARC: Beat 9-10 delivers ONE concrete visual payoff from the decoded scene. "
            "Beat 11-12 freezes on an even bigger unanswered mystery. "
            "Final beat MUST say: \"Hit like, comment your guess, and subscribe now—Part 2 drops next with the shocking answer!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'): "
            f"Beat 1 opens with: \"Remember that wild clue about {topic_packet.get('cliffhanger_hook')}?\" "
            f"Deliver the full answer using: {topic_packet.get('resolution_notes', '')}. "
            "Final beat MUST say: \"Genius breakdown or total stretch? Comment below, hit like, and subscribe for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE SCENE-DECODE + THEORY ARC: First decode 2 concrete visible details from a real scene/trailer/post-credits moment, "
            "then connect them into a mind-blowing theory about what happens next. "
            "Final beat MUST say: \"Genius theory or total stretch? Comment your guess, hit like, and subscribe for the next breakdown!\""
        )

    prompt = f"""
You are the director of a viral movie & series breakdown YouTube Shorts channel (style: Easter Eggs Vault / New Rockstars) targeting USA + India audiences of all ages.

FRANCHISE: {topic_packet['franchise']}
PROJECT: {topic_packet['upcoming_title']} ({topic_packet.get('release_date', '2026-2027')})
CONTENT FORMAT: {pillar} (Start by decoding concrete hidden details/Easter eggs in a real scene, then build a compelling theory from those clues!)
STORY MODE: {mode}
ANGLE: {topic_packet['theory_angle']}

LIVE CLUES:
{clues_text}

RECENTLY PUBLISHED (DO NOT REPEAT):
{avoid_titles}

CRITICAL RULES:
1. 12 TO 14 VISUAL BEATS (Total 95 to 125 words = 36 to 46 seconds). Every beat is 1 crisp sentence (6 to 11 words) describing something visually concrete on screen. ZERO greetings, ZERO numbering, ZERO vague jargon.
2. NATURAL NARRATION + OPTIONAL DIALOGUE:
   - Default to `speaker: "NARRATOR"` for crisp, high-retention storytelling.
   - ONLY use `speaker: "ALT"` for 1 or 2 short, well-timed reaction/character lines IF it naturally sharpens the twist or comedic beat—never force dialogue if narrator-only flows better.
3. VISUAL MATCHING PER BEAT:
   - `visual_source`: `"trailer"` (for beats showing action from an official released movie/trailer), `"tmdb_still"` (for character/franchise stills), or `"ai_scene"` (for unfilmed *Avengers: Doomsday* or "What-If" theory beats—keep `ai_scene` to at most 3 key beats per Short so render stays fast and crisp!).
   - `trailer_search`: Short clean YouTube search query for the official trailer/scene (e.g. `"Avengers Endgame final battle official clip"` or `"Fantastic Four First Steps official trailer"`).
   - `ai_scene_prompt`: Vivid 3D cinematic scene description (no text, no watermarks, dramatic lighting) used when `visual_source` is `"ai_scene"`.
   - `callout_type`: `"red_arrow"` or `"red_circle"` on 2 to 3 concrete visual-clue beats; `"none"` otherwise.
   - `motion`: `"zoom_in"`, `"zoom_out"`, `"pan_left"`, `"pan_right"`, or `"shake_hit"`.
   - `sfx`: `"bass_hit"`, `"pop"`, `"whoosh"`, `"suspense_riser"`, or `"none"`.
4. {ending_rule}

Return STRICT JSON:
{{
  "title": "Curiosity-gap title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence intrigue summary + 'New breakdowns & theories drop daily at 6:16 PM & 1:13 AM IST 👀' + disclaimer if theory/rumor + 4-5 hashtags (#Shorts #Marvel #AvengersDoomsday #MovieTheories)",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "Clean movie or series title for TMDB image lookup (e.g. Avengers Endgame, Fantastic Four, Spider-Man No Way Home)",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, 6-10 word hook for Part 2; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR | ALT",
      "narration": "6 to 11 crisp, visual words",
      "visual_source": "tmdb_still | trailer | ai_scene",
      "trailer_search": "Official trailer or scene search query",
      "ai_scene_prompt": "Vivid 3D cinematic scene description with dramatic lighting",
      "callout_type": "none | red_arrow | red_circle",
      "motion": "zoom_in | zoom_out | pan_left | pan_right | shake_hit",
      "sfx": "none | whoosh | pop | suspense_riser | bass_hit",
      "pause_after_ms": 80
    }}
  ]
}}
"""
    return _call_gemini_json(client, prompt, temperature=0.70)
