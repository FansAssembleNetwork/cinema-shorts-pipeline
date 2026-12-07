import os
import re
import json
import time
import requests
from google import genai
from google.genai import types
from topic_selector import is_duplicate_topic

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
PREFERRED_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.7-flash")
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()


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
            if "flash" in name.lower() and not any(x in name.lower() for x in ("image", "audio", "omni", "preview", "tts")):
                if not methods or "generateContent" in methods:
                    found.append(name)
    except Exception:
        pass
    found.sort(reverse=True)
    return found[:4]



def _call_cloudflare_llm_json(prompt, temperature=0.65):
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        raise RuntimeError("Cloudflare LLM fallback unavailable (credentials missing)")
    last_err = None
    for cf_model in ("@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/meta/llama-3.1-8b-instruct-fast"):
        try:
            url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{cf_model}"
            r = requests.post(
                url,
                headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
                json={
                    "messages": [
                        {"role": "system", "content": "You are a strict JSON generator. Return ONLY a valid JSON object matching the exact schema requested, with no markdown fences or extra text."},
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": 3600,
                    "temperature": temperature,
                },
                timeout=45,
            )
            if r.status_code != 200:
                last_err = f"{cf_model}: HTTP {r.status_code} {r.text[:140]}"
                continue
            res_val = (r.json().get("result") or {}).get("response")
            parsed = res_val if isinstance(res_val, dict) else _parse_json_safe(str(res_val or ""))
            if isinstance(parsed, dict) and parsed.get("beats"):
                print(f"[SCRIPT FALLBACK] Generated cleanly via Cloudflare {cf_model}", flush=True)
                return parsed
            last_err = f"{cf_model}: missing beats in JSON"
        except Exception as e:
            last_err = f"{cf_model}: {str(e)[:140]}"
    raise RuntimeError(f"Cloudflare LLM fallback failed -> {last_err}")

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

    # Automatic ₹0 fallback to Cloudflare Workers AI when Gemini has a 503 demand spike
    try:
        return _call_cloudflare_llm_json(prompt, temperature=temperature)
    except Exception as cf_err:
        tried_errors.append(str(cf_err))
    raise RuntimeError("All LLM providers failed -> " + " | ".join(tried_errors))


def generate_validated_script(topic_packet, cfg, past_entries):
    client = genai.Client(api_key=GEMINI_API_KEY)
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
            "- Decode 2 real, verifiable details from iconic canon scenes/trailers/post-credits moments, then escalate into a gripping theory.\n"
            "- Final beat MUST say: \"Genius theory or total stretch? Comment your guess, hit like, and subscribe for the next breakdown!\""
        )

    base_prompt = f"""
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

STRICT ANTI-REPEAT BAN LIST (DO NOT REPEAT ANY OF THESE PAST SHORTS OR PREMISES):
{avoid_titles}

STRICT VARIABLE HYBRID VISUAL RULES (40% MINIMUM AI, UP TO 60% REAL CUTS):
1. 12 BEATS (105 to 130 total words = 38 to 46 seconds). Every beat is 7 to 11 crisp, concrete visual words.
   - NEVER invent fake trailer timestamps or "frame four" details for unreleased projects. Ground clues in real canon scenes, confirmed news, or clearly framed fan theories.
2. OPTIONAL DIALOGUE: Keep `speaker: "NARRATOR"` for most beats. Use `speaker: "ALT"` for at most 1-2 short reaction/question lines ONLY when it sharpens pacing.
3. VISUAL ALLOCATION (OUT OF 12 BEATS):
   - Tag **AT LEAST 5 BEATS (40%+ minimum)** as `visual_mode: "ai_scene"` for unfilmed upcoming twists (e.g., *Avengers: Doomsday* concepts, hypothetical reveals, close-up mystery props, unreachable book-only scenes).
   - Tag **UP TO 7 BEATS (max 60%)** as `visual_mode: "real_scene"` for moments from ALREADY RELEASED movies/series (the pipeline automatically expands AI if a matching real cut can't be verified).
   - ZERO REPEATED VISUALS: Every single beat MUST have a completely distinct visual subject, camera angle, and `ai_scene_prompt`—never describe the same image twice across beats!
   - For every `"real_scene"` beat, set `beat_tmdb_title` to an **ALREADY RELEASED** movie or TV show (e.g., `"Avengers: Endgame"`, `"Loki"`, `"Spider-Man: No Way Home"`, `"Dune: Part Two"`, `"Harry Potter and the Philosopher's Stone"`).
   - `scene_clip_query`: Specific 4-7 word YouTube scene search query for that exact moment.
   - `expected_subject`: 3-6 word description of what MUST appear on screen so Vision verifies audio-visual sync.
   - `ai_scene_prompt`: Vivid 35-55 word cinematic 35mm movie-still prompt (no text, no watermark, no poster) used on `ai_scene` beats AND as seamless dynamic expansion if a real cut isn't found.
   - `callout_type`: `"red_arrow"` or `"red_circle"` on AT MOST 2 beats where one specific object/detail is clearly visible; `"none"` otherwise.
   - `callout_target`: Exact 2-4 word physical object to highlight if `callout_type != "none"`, else `""`.
4. MOVIE-MATCHED MUSIC: Output a 3-6 word `music_search_query` matching this franchise's iconic sound.
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity, unique title under 62 chars with 1 emoji ending in #Shorts",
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
      "visual_mode": "real_scene | ai_scene",
      "beat_tmdb_title": "Already-released movie or TV show title where this scene exists",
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
    script = _call_gemini_json(client, base_prompt, temperature=0.70)

    # Anti-repeat guard: if generated title/hook duplicates a previously published Short, retry once with fresh angle
    if mode != "PART2_RESOLUTION" and is_duplicate_topic(script.get("title", ""), "", past_entries, set()):
        print(f"[DEDUP RETRY] Title '{script.get('title')}' overlapped past Shorts; regenerating fresh angle...", flush=True)
        retry_prompt = (
            base_prompt
            + f"\n\nCRITICAL CORRECTION: Your previous draft title '{script.get('title')}' was too close to an already published Short. "
              f"Pick a COMPLETELY DIFFERENT scene, character clue, and title within {topic_packet['franchise']}!"
        )
        script = _call_gemini_json(client, retry_prompt, temperature=0.82)

    return script
