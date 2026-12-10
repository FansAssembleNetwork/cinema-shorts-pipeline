import os
import re
import json
import time
import requests
from topic_selector import is_duplicate_topic

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

GEMINI_MODEL_CHAIN = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
)

BANNED_CLICHES = (
    "hangs in the balance",
    "remains a mystery",
    "battle rages on",
    "sinister plot unfolds",
    "not what it seems",
    "remains hidden",
    "must find a way to stop",
    "dark energy signature",
    "answer remains",
    "fate of the multiverse",
)


def _parse_json_safe(raw_text):
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
    txt = re.sub(r"\s*```$", "", txt).strip()
    s, e = txt.find("{"), txt.rfind("}")
    if s != -1 and e > s:
        txt = txt[s:e + 1]
    txt = re.sub(r",\s*([}\]])", r"\1", txt)
    return json.loads(txt, strict=False)


def _validate_script_quality(script):
    if not isinstance(script, dict):
        return False, "Output is not a JSON object"
    beats = script.get("beats") or []
    if len(beats) < 10 or len(beats) > 13:
        return False, f"Got {len(beats)} beats (need 11-12 so video runs 40-54 seconds)"

    narration_lines = [(b.get("narration") or "").strip() for b in beats]
    full_text = " ".join(narration_lines).lower()
    total_words = sum(len(ln.split()) for ln in narration_lines)

    if total_words < 90 or total_words > 145:
        return False, f"Word count {total_words} out of range (need 98-135 words for 40-54s Short)"

    short_beats = sum(1 for ln in narration_lines if len(ln.split()) < 6)
    if short_beats > 3:
        return False, f"{short_beats} choppy short beats (<6 words); write natural flowing sentences"

    last_line = narration_lines[-1].lower()
    if not any(k in last_line for k in ("like", "subscribe", "comment", "guess")):
        return False, "Final beat missing Like/Comment/Subscribe CTA"

    found_cliches = [c for c in BANNED_CLICHES if c in full_text]
    if found_cliches:
        return False, f"Contains hollow trailer cliches: {', '.join(found_cliches)}"

    return True, "ok"


def _score_script_candidate(script):
    if not isinstance(script, dict):
        return -1
    beats = script.get("beats") or []
    n = len(beats)
    if n == 0:
        return -1
    words = sum(len((b.get("narration") or "").split()) for b in beats)
    score = 0
    if 10 <= n <= 13:
        score += 100
    else:
        score += n * 5
    if 90 <= words <= 145:
        score += 50
    elif 80 <= words <= 160:
        score += 25
    last_line = (beats[-1].get("narration") or "").lower()
    if any(k in last_line for k in ("like", "subscribe", "comment", "guess")):
        score += 30
    return score


def _call_gemini_rest_json(model_id, prompt, temperature=0.68):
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
        timeout=(5, 30),
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:160]}")
    text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    return _parse_json_safe(text)



def _call_groq_70b_json(prompt, temperature=0.70):
    if not GROQ_API_KEY:
        raise RuntimeError("Groq fallback unavailable (GROQ_API_KEY not set)")
    last_err = None
    for g_model in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"):
        try:
            payload = {
                "model": g_model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": "You are an elite viral YouTube Shorts movie-breakdown writer. Write sharp, conversational storytelling with concrete canon details—never generic trailer cliches. Return ONLY valid JSON."},
                    {"role": "user", "content": prompt},
                ],
                "temperature": temperature,
                "max_tokens": 6144,
            }
            if g_model.startswith("openai/gpt-oss"):
                payload["reasoning_effort"] = "medium"
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                json=payload,
                timeout=(5, 30),
            )
            if r.status_code != 200:
                last_err = f"Groq {g_model} HTTP {r.status_code}: {r.text[:140]}"
                continue
            text = r.json()["choices"][0]["message"]["content"]
            parsed = _parse_json_safe(text)
            if isinstance(parsed, dict) and len(parsed.get("beats") or []) >= 10:
                print(f"[SCRIPT FALLBACK] Generated via Groq {g_model}", flush=True)
                return parsed
            last_err = f"Groq {g_model}: missing beats"
        except Exception as e:
            last_err = f"Groq {g_model}: {str(e)[:140]}"
    raise RuntimeError(last_err or "Groq failed")

def _call_cloudflare_70b_json(prompt, temperature=0.70):
    if not (CF_ACCOUNT_ID and CF_API_TOKEN):
        raise RuntimeError("Cloudflare LLM fallback unavailable (missing credentials)")
    cf_model = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{cf_model}"
    sys_msg = (
        "You are an elite viral YouTube Shorts movie-breakdown writer (like New Rockstars and Easter Eggs Vault). "
        "Write sharp, conversational, deeply researched storytelling—NEVER generic movie-trailer cliches. "
        "Every narration line must be 8 to 11 natural spoken words delivering concrete canon details or sharp twists. "
        "Return ONLY a raw valid JSON object with no markdown."
    )
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"},
        json={
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 3600,
            "temperature": temperature,
        },
        timeout=(5, 35),
    )
    if r.status_code != 200:
        raise RuntimeError(f"{cf_model}: HTTP {r.status_code} {r.text[:140]}")
    res_val = (r.json().get("result") or {}).get("response")
    parsed = res_val if isinstance(res_val, dict) else _parse_json_safe(str(res_val or ""))
    print(f"[SCRIPT FALLBACK] Generated via Cloudflare {cf_model}", flush=True)
    return parsed


def _call_llm_with_quality_gate(prompt, temperature=0.70):
    tried_errors = []
    best_candidate = None
    best_score = -1

    def _track(cand):
        nonlocal best_candidate, best_score
        sc = _score_script_candidate(cand)
        if sc > best_score:
            best_score = sc
            best_candidate = cand

    for idx, model_id in enumerate(GEMINI_MODEL_CHAIN):
        try:
            parsed = _call_gemini_rest_json(model_id, prompt, temperature=temperature)
            _track(parsed)
            ok, reason = _validate_script_quality(parsed)
            if ok:
                print(f"[SCRIPT] Passed quality gate via Gemini {model_id}", flush=True)
                return parsed
            print(f"[SCRIPT RETRY] Gemini {model_id} failed gate ({reason}); retrying...", flush=True)
            fix_prompt = prompt + f"\n\nFIX REQUIRED: Your draft was rejected because: {reason}. Return ALL 11-12 beats (100-130 total words) ending with the exact CTA beat!"
            parsed2 = _call_gemini_rest_json(model_id, fix_prompt, temperature=min(0.85, temperature + 0.1))
            _track(parsed2)
            ok2, reason2 = _validate_script_quality(parsed2)
            if ok2:
                print(f"[SCRIPT] Passed quality gate on retry via Gemini {model_id}", flush=True)
                return parsed2
            tried_errors.append(f"{model_id} gate: {reason2}")
        except Exception as e:
            err_msg = f"{model_id}: {str(e)[:120]}"
            print(f"[SCRIPT GEMINI SKIP] {err_msg}", flush=True)
            tried_errors.append(err_msg)
            if idx < len(GEMINI_MODEL_CHAIN) - 1:
                time.sleep(1.5)

    if GROQ_API_KEY:
        try:
            parsed = _call_groq_70b_json(prompt, temperature=temperature)
            _track(parsed)
            ok, reason = _validate_script_quality(parsed)
            if ok:
                print("[SCRIPT] Passed quality gate via Groq", flush=True)
                return parsed
            print(f"[SCRIPT GROQ RETRY] Failed gate ({reason}); rewriting...", flush=True)
            fix_prompt = prompt + f"\n\nFIX REQUIRED: {reason}. You MUST output 11-12 complete beats (100-130 total words) ending with the exact CTA beat!"
            parsed2 = _call_groq_70b_json(fix_prompt, temperature=0.75)
            _track(parsed2)
            ok2, reason2 = _validate_script_quality(parsed2)
            if ok2:
                print("[SCRIPT] Passed quality gate on retry via Groq", flush=True)
                return parsed2
            tried_errors.append(f"Groq gate: {reason2}")
        except Exception as g_err:
            tried_errors.append(str(g_err))

    try:
        parsed = _call_cloudflare_70b_json(prompt, temperature=temperature)
        _track(parsed)
        ok, reason = _validate_script_quality(parsed)
        if ok:
            print("[SCRIPT] Passed quality gate via Cloudflare", flush=True)
            return parsed
        print(f"[SCRIPT CF RETRY] Llama 70B failed gate ({reason}); rewriting...", flush=True)
        fix_prompt = prompt + f"\n\nCRITICAL REWRITE REQUIRED: {reason}. Write ALL 11-12 beats (100-130 total words) ending with the exact CTA beat!"
        parsed2 = _call_cloudflare_70b_json(fix_prompt, temperature=0.78)
        _track(parsed2)
        ok2, reason2 = _validate_script_quality(parsed2)
        if ok2:
            return parsed2
        tried_errors.append(f"CF gate: {reason2}")
    except Exception as cf_err:
        tried_errors.append(str(cf_err))

    if best_candidate and len(best_candidate.get("beats") or []) >= 10:
        print(f"[SCRIPT BEST FALLBACK] Using highest-scoring valid-length draft (score={best_score}, beats={len(best_candidate['beats'])})", flush=True)
        return best_candidate
    raise RuntimeError("All LLM providers failed to produce a 10+ beat script -> " + " | ".join(tried_errors))


def generate_validated_script(topic_packet, cfg, past_entries):
    mode = topic_packet["story_mode"]
    pillar = topic_packet.get("content_pillar", "SCENE_DECODE_TO_THEORY")
    channel_brief = cfg.get("CONTENT_PROMPT", "")
    avoid_titles = "\n".join(f"- {t}" for t in past_entries[-45:]) or "None"

    clues_text = "\n\n".join(
        f"- [{c.get('source', 'Source')}] {c.get('title', '')}\n  {c.get('summary', '')}"
        for c in topic_packet.get("live_clues", [])
    ) or "Use real, verifiable canon movie/series scenes, post-credit scenes, and confirmed cast/release facts."

    canon_facts = (topic_packet.get("canon_facts") or "").strip() or (
        "Use ONLY verified scenes from already-released movies, episodes, or books. "
        "Frame any prediction about unreleased projects clearly as a fan theory."
    )

    if mode == "PART1_CLIFFHANGER":
        ending_rule = (
            "PART 1 CLIFFHANGER ARC:\n"
            "- Beats 9-10 MUST deliver ONE sharp payoff from the decoded canon clues.\n"
            "- Beat 11 MUST freeze on ONE specific unanswered mystery question.\n"
            "- `cliffhanger_hook` MUST summarize that EXACT Beat 11 question verbatim so Part 2 resolves it.\n"
            "- Beat 12 (Final CTA) MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, drop your guess, and subscribe for Part 2 at 6:16!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'):\n"
            f"- Beat 1 MUST open directly with: \"Remember that cliffhanger about {topic_packet.get('cliffhanger_hook')}?\"\n"
            f"- Deliver the full payoff using: {topic_packet.get('resolution_notes', '')}\n"
            "- Final beat MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, comment your verdict, and subscribe for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE CURIOSITY ARC:\n"
            "- Decode 2 real, verifiable canon details from iconic scenes/post-credit moments, then escalate into a gripping theory.\n"
            "- Final beat MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, comment your guess, and subscribe for the next breakdown!\""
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

VERIFIED CANON FACT SHEET (ABSOLUTE TRUTH — NEVER CONTRADICT):
{canon_facts}

VERIFIED NEWS & RESEARCH:
{clues_text}

ANTI-REPEAT BAN LIST (DO NOT REPEAT THESE PAST SHORTS):
{avoid_titles}

NARRATION & VISUAL RULES (STRICT):
1. EXACTLY 11 OR 12 BEATS (Total **98 to 122 words** = 40 to 52 seconds, NEVER over 56 seconds!).
   - Every beat MUST be **8 to 12 natural, grammatically complete spoken English words** (NEVER drop "a", "an", or "the", and NEVER pad lines with awkward filler words like "tonight" or "forever").
   - Beat 1 MUST open with an irresistible curiosity question or paradox.
   - NO hollow cliches ("hangs in the balance", "remains a mystery", "battle rages on", "sinister plot unfolds").
   - Use `speaker: "NARRATOR"` for most beats and `speaker: "ALT"` for **1 sharp rhetorical question beat** mid-video (Beat 5 or 6).
2. STRICT CANON ACCURACY & UNRELEASED-PROJECT GUARDRAIL:
   - Obey the VERIFIED CANON FACT SHEET above word-for-word.
   - NEVER confuse a movie title with a character name (e.g., "Avengers: Doomsday" is a movie title—the villain is Doctor Doom, NEVER "Doomsday").
   - NEVER invent fake aired scenes, fake "Episode 1" quotes, or fake post-credit scenes for unreleased titles. Anchor Beats 1-6 in real released canon, then frame upcoming twists clearly as speculation ("Could...", "What if...", "This theory suggests...").
3. VISUAL HOOK + STRICTLY MATCHED REAL SCENES + PHYSICAL AI PROMPTS:
   - Beat 1 (opening hook) and the Final CTA Beat MUST both be tagged `visual_mode: "ai_scene"`.
   - Tag **5 beats** total as `visual_mode: "ai_scene"` (Beat 1, Final CTA Beat, plus 3 unfilmed/key twist beats) and the remaining 6-7 beats as `visual_mode: "real_scene"`.
   - For EVERY `"real_scene"` beat, set `beat_tmdb_title` to ONE of the 1-2 ALREADY RELEASED movies/shows directly relevant to this topic (NEVER pick random unrelated MCU movies like Thor or Loki if this Short is about Venom/Spider-Man!).
   - CHARACTER VISUAL CHEAT SHEET (ALWAYS spell out physical look in `ai_scene_prompt`—never rely on names alone):
     * Doctor Doom: menacing figure in a tattered dark emerald hooded cloak and forged brushed silver iron mask with glowing green energy.
     * Beast (Hank McCoy): muscular blue-furred mutant scientist wearing round spectacles and a crisp white medical lab coat.
     * Monica Rambeau: Black woman astronaut in a sleek white-and-black cosmic tactical suit surrounded by glowing blue-white energy.
     * Eddie Brock: rugged bearded man in a worn dark leather jacket at a dimly lit wooden beach bar.
     * Spider-Man / Symbiote: red-and-blue webbed superhero suit with glossy living black alien tendrils creeping across the fabric.
     * Paul Atreides: pale intense young man with glowing ice-blue eyes in a dark desert stillsuit.
     * Sandworm: colossal eyeless ring-toothed desert worm erupting from dunes with NO legs and NO cobra hood.
   - STRICT BAN ON TEXT-PRONE OBJECTS: NEVER put vials, bottles, jars, labels, screens, monitors, signs, book covers, scrolls, maps with words, or "Part 2" graphics in `ai_scene_prompt` (they cause garbled AI letters). For Beat 12 (Final CTA), describe a clean, dark, moody, wide atmospheric sci-fi/cinema backdrop with empty lower-center and right-edge space so the Like and Subscribe animations pop cleanly.
4. Output a 3-6 word `music_search_query` matching this franchise's iconic sound.
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity, unique title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence curiosity summary + 'New VerseWatch breakdowns drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "{topic_packet.get('tmdb_fallback', topic_packet['upcoming_title'])}",
  "music_search_query": "Exact 3-6 word soundtrack/theme query",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, exact 6-12 word summary matching Beat 11; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff answering Beat 11; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR | ALT",
      "narration": "8 to 11 natural, curiosity-driven spoken words with concrete lore",
      "visual_mode": "real_scene | ai_scene",
      "beat_tmdb_title": "Already-released movie or TV show title",
      "expected_subject": "3 to 6 word visual subject that must appear on screen",
      "scene_clip_query": "Popular YouTube scene or post credit scene search query",
      "ai_scene_prompt": "Unique vivid 35mm cinematic movie still prompt describing exact character/object/lighting—NO movie titles, NO logos, NO text",
      "motion": "zoom_in | zoom_out | pan_left | pan_right",
      "pause_after_ms": 55
    }}
  ]
}}
"""
    script = _call_llm_with_quality_gate(base_prompt, temperature=0.70)

    if mode != "PART2_RESOLUTION" and is_duplicate_topic(script.get("title", ""), "", past_entries, set()):
        print(f"[DEDUP RETRY] Title '{script.get('title')}' overlapped past Shorts; regenerating...", flush=True)
        retry_prompt = (
            base_prompt
            + f"\n\nCRITICAL: Previous title '{script.get('title')}' overlapped a published Short. Pick a completely different scene, clue, and title!"
        )
        script = _call_llm_with_quality_gate(retry_prompt, temperature=0.80)

    return script
