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
    "this speculation suggests", "this speculates", "speculates that",
    "theories suggest",
    "it is worth noting",
    "beyond any repair",
    "remarkably",
    "delve into",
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


_SPOKEN_LABEL_RE = re.compile(
    r"^(?:speculation|theory|fan theory|fact|canon|twist|reveal|hook|note|update|part\s*2\s*reveal)\s*:\s*",
    flags=re.IGNORECASE,
)


def _validate_script_quality(script):
    if not isinstance(script, dict):
        return False, "Output is not a JSON object"
    beats = script.get("beats") or []
    if len(beats) < 7 or len(beats) > 8:
        return False, f"Got {len(beats)} beats (need 7-8 so Short runs a tight ~26-33 seconds at 1.12x)"

    narration_lines = [(b.get("narration") or "").strip() for b in beats]
    full_text = " ".join(narration_lines).lower()
    total_words = sum(len(ln.split()) for ln in narration_lines)

    if total_words < 60 or total_words > 90:
        return False, f"Word count {total_words} out of range (need 66-82 words for a tight 26-33s high-retention Short)"

    short_beats = sum(1 for ln in narration_lines[:-1] if len(ln.split()) < 6)
    if short_beats > 2:
        return False, f"{short_beats} choppy short beats (<6 words); write natural spoken English sentences"

    if any(_SPOKEN_LABEL_RE.match(ln) for ln in narration_lines):
        return False, "Narration contains spoken header label like 'Speculation:' or 'Theory:' — speak naturally instead"

    last_line = narration_lines[-1].lower()
    if re.search(r"\b(like,\s*comment|hit\s+like|subscribe\s+to)\b", last_line):
        return False, "Final beat must NOT contain a Like/Comment/Subscribe CTA — end abruptly on a punchy debate question"
    if "?" not in " ".join(narration_lines[-2:]):
        return False, "Final beat missing a sharp debate question hook"
    if re.search(r"\bearth[-\s]?(\d+)\b[^.!?]{0,45}\bnot\s+earth[-\s]?\1\b", full_text):
        return False, "Contradictory duplicate Earth number (e.g. Earth 616, not Earth 616)"
    if re.search(r"\bfans\s+(?:argue|debate|theorize|wonder)\b", full_text):
        return False, "Remove meta-filler like 'fans argue' — stay 100% inside the story"

    if re.search(r"(?:secret wars|batman\s*part\s*ii)[^.!?]{0,35}(?:post[-\s]?credit|mid[-\s]?credit|episode\s*1)", full_text):
        return False, "Hallucinated post-credit or aired scene for an unreleased project"

    dangling_re = re.compile(r"\b(?:but\s+someone|a|an|the|and|but|or|with|from|into|of|to|for|that|which|whose)[.?!]*$", re.IGNORECASE)
    if any(dangling_re.search(ln) for ln in narration_lines):
        return False, "One or more beats end mid-sentence on a dangling word; complete every thought cleanly"

    found_cliches = [c for c in BANNED_CLICHES if c in full_text]
    if found_cliches:
        return False, f"Contains stiff or cliche phrases: {', '.join(found_cliches)}"

    if "doctor doomsday" in full_text or "doctor doomsday" in str(script.get("title", "")).lower():
        return False, "Title or narration wrote 'Doctor Doomsday' instead of 'Doctor Doom' / 'Avengers: Doomsday'"

    return True, "ok"


_PR_FLUFF_PHRASES = (
    "showrunners have promised", "showrunners promised", "expanded runtime",
    "minor book mentions", "television formula", "complete reinvention",
    "publishing lore", "ultimate crossover", "changes every rule established",
    "get ready for the ultimate", "upcoming television adaptation",
    "fans speculate the first season will dedicate",
)


def _score_script_candidate(script):
    if not isinstance(script, dict):
        return -1
    beats = script.get("beats") or []
    n = len(beats)
    if n == 0:
        return -1
    narrs = [(b.get("narration") or "").strip() for b in beats]
    full_low = " ".join(narrs).lower()
    words = sum(len(x.split()) for x in narrs)
    score = 0
    if 10 <= n <= 12:
        score += 110
    elif 9 <= n <= 13:
        score += 90
    else:
        score += n * 5
    if 118 <= words <= 138:
        score += 60
    elif 108 <= words <= 146:
        score += 35

    # Reward sharp curiosity hook & penalize recycled openers
    first_low = narrs[0].lower()
    if "?" in narrs[0]:
        score += 20
    if any(first_low.startswith(p) for p in ("everyone missed", "most fans missed", "did you notice that everyone")):
        score -= 55

    # Heavily penalize vague studio/PR filler so real lore theories always win
    fluff_hits = sum(1 for p in _PR_FLUFF_PHRASES if p in full_low)
    score -= fluff_hits * 35

    # Reward real fan-debate question near the end + CTA
    tail_low = " ".join(narrs[-2:]).lower()
    if "?" in " ".join(narrs[-2:]):
        score += 20
    if "?" in narrs[-1]:
        score += 30
    if re.search(r"\b(subscribe|like,\s*comment|hit\s+like)\b", narrs[-1].lower()):
        score -= 40
    return score



def _sanitize_script_text(script):
    if not isinstance(script, dict):
        return script
    if script.get("title"):
        t_clean = re.sub(r"\bDoctor\s+Doomsday\b", "Doctor Doom", str(script["title"]), flags=re.IGNORECASE)
        script["title"] = re.sub(r"\?{2,}", "?", re.sub(r"!{2,}", "!", t_clean)).strip()
    if script.get("cliffhanger_hook"):
        script["cliffhanger_hook"] = str(script["cliffhanger_hook"]).strip().rstrip("?!.")
    for b in script.get("beats") or []:
        if b.get("narration"):
            txt = str(b["narration"]).strip()
            txt = _SPOKEN_LABEL_RE.sub("", txt)
            txt = re.sub(r"\?{2,}", "?", txt)
            txt = re.sub(r"!{2,}", "!", txt)
            txt = re.sub(r"\bEarth[-\s]+six(?:[-\s]+hundred)?(?:[-\s]+and)?[-\s]+sixteen\b", "Earth-616", txt, flags=re.IGNORECASE)
            txt = re.sub(r"\bEarth[-\s]+six[-\s]+one[-\s]+six\b", "Earth-616", txt, flags=re.IGNORECASE)
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and txt[0].islower():
                txt = txt[0].upper() + txt[1:]
            b["narration"] = txt
    return script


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
                    {"role": "system", "content": "You are an elite viral YouTube Shorts movie-breakdown writer. Write sharp, conversational storytelling with concrete canon details—never generic trailer cliches. HIGH-RETENTION FAN-THEORY, SYNC & VISUAL RULES (v18.7 — ALL CINEMATIC UNIVERSES): 1) Write 8-9 beats totaling 82-104 words (35-44 seconds runtime for maximum Shorts loop retention). ONE concrete visual point per beat so the image switches at the exact moment narration moves to the next point. 2) UNIVERSAL 4-ACT FAN STORY STRUCTURE (Marvel, Harry Potter, MonsterVerse, Dune, Star Wars, DC, GOT, Jumanji, Stranger Things, etc.): - Beat 0 (0-4s Visual-Aligned Hook): Open with a sharp curiosity question or bold lore contradiction naming the iconic hero/villain/monster in the first 6 words so the opening real movie frame matches the spoken words 100% AND hooks fans scrolling Shorts. NEVER start with 'Everyone missed' or 'Most fans missed'. Never write 'Doctor Doomsday'. - Beats 1-4 (Real Canon Proof): Cite 2-3 REAL, specific in-universe details fans recognize (named artifacts, scenes, spells, post-credit moments, comic/book lore, character quotes). - Beats 5-8 (Mind-Blowing Twist & Stakes): Deliver ONE concrete, surprising theory connecting those canon clues to the upcoming movie/series. STRICTLY FORBIDDEN: generic PR/marketing filler ('showrunners promised', 'expanded runtime', 'minor book mentions', 'complete reinvention', 'television formula', 'ultimate crossover'). Tell an actual in-universe story! - Final Beat (Loopable 2-Sided Question): End abruptly on ONE punchy 6-to-10 word two-sided lore question that loops straight back to Beat 0 (e.g. 'Did the rings save us or doom us from the start?'). ZERO 'like', 'comment', 'subscribe', or channel outro. NEVER write meta-filler like 'Fans argue'. 3) ZERO AI HUMANS RULE: Set visual_mode='real_scene' on Beat 0 (MUST match Beat 0's named recognizable character/cast!) AND on EVERY beat showing unmasked human characters. 4) Use visual_mode='ai_scene' ONLY on 3-4 beats depicting unmistakable NON-HUMAN subjects: iconic movie props/artifacts, dimensional portals, unfilmed giant monsters (SpaceGodzilla, Sandworm, Dragon) — ALWAYS use visual_mode='real_scene' for released Godzilla and Kong movie scenes (max 3 ai_scene beats total on MonsterVerse), fully masked icons (Doctor Doom steel mask, Spider-Man mask, Batman cowl), or atmospheric empty movie locations. 5) On EVERY ai_scene beat, write a richly detailed 45-65 word theatrical live-action film-still 'ai_scene_prompt' specifying: exact subject appearance & weathered costume materials, concrete physical action & iconic prop/weapon/energy, layered foreground & background environment (NEVER plain black voids or medieval fantasy clichés), dramatic practical lighting & atmospheric particles, and cinema lens/angle. Return ONLY valid JSON."},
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
            if isinstance(parsed, dict) and len(parsed.get("beats") or []) >= 9:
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
            fix_prompt = prompt + f"\n\nFIX REQUIRED: Your draft was rejected because: {reason}. Return 8-9 crisp beats (82-104 total words, 36-44s) ending abruptly on ONE punchy debate question (ZERO like/subscribe CTA)!"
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
            fix_prompt = prompt + f"\n\nFIX REQUIRED: {reason}. You MUST output 8-9 complete beats (82-104 total words, 36-44s) ending abruptly on ONE punchy debate question (ZERO like/subscribe CTA)!"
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
        fix_prompt = prompt + f"\n\nCRITICAL REWRITE REQUIRED: {reason}. Write 8-9 crisp beats (82-104 total words, 36-44s) ending abruptly on ONE punchy debate question (ZERO like/subscribe CTA)!"
        parsed2 = _call_cloudflare_70b_json(fix_prompt, temperature=0.78)
        _track(parsed2)
        ok2, reason2 = _validate_script_quality(parsed2)
        if ok2:
            return parsed2
        tried_errors.append(f"CF gate: {reason2}")
    except Exception as cf_err:
        tried_errors.append(str(cf_err))

    if best_candidate and len(best_candidate.get("beats") or []) >= 9:
        print(f"[SCRIPT BEST FALLBACK] Using highest-scoring valid-length draft (score={best_score}, beats={len(best_candidate['beats'])})", flush=True)
        return best_candidate
    raise RuntimeError("All LLM providers failed to produce a 8+ beat script -> " + " | ".join(tried_errors))


def _tag_part_title(title, part_label):
    t = re.sub(r"\s+", " ", (title or "").strip())
    if not t or not part_label:
        return t
    if re.search(r"part\s*[12]", t, flags=re.IGNORECASE):
        return t
    if "#shorts" in t.lower():
        t = re.sub(r"\s*#shorts\b", f" ({part_label}) #Shorts", t, flags=re.IGNORECASE)
    else:
        t = f"{t} ({part_label}) #Shorts"
    return t[:74]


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

    hook_clean = (topic_packet.get("cliffhanger_hook") or "").strip().rstrip("?!.")

    if mode == "PART1_CLIFFHANGER":
        ending_rule = (
            "PART 1 CLIFFHANGER ARC:\n"
            "- Beat 1 MUST be a 2-second conflict hook featuring a recognizable released hero/movie scene (NEVER a slow summary like 'In Thunderbolts, Bob unlocks...').\n"
            "- Beat 7 MUST deliver ONE sharp payoff from the decoded canon clues.\n"
            "- Beat 8 (second-to-last) MUST freeze on ONE specific unanswered mystery question.\n"
            "- `cliffhanger_hook` MUST be a concise 6-10 word question phrase (NO trailing question mark).\n"
            "- Final beat (Beat 9 CTA) MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Drop your guess below and subscribe for Part 2 at 6:16!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'):\n"
            f"- Beat 1 MUST literally start with 'Part 2:' followed immediately by a punchy standalone hook about '{hook_clean}' "
            f"(example: 'Part 2: Can Doctor Doom survive Sentry's Void? Here is the dark truth.') so both returning fans AND new viewers get hooked instantly!\n"
            f"- Deliver the full payoff across Beats 2-8 using: {topic_packet.get('resolution_notes', '')}\n"
            "- Final beat (Beat 9 CTA) MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Drop your verdict below and subscribe for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE CURIOSITY ARC:\n"
            "- Beat 1 MUST be a bold, debatable 2-second hook challenging a popular fan assumption on a recognizable released character (e.g. 'Everyone thinks X — what if Y?' or a shocking canon twist; NEVER a flat recap).\n"
            "- Beats 2-6: Decode 2 real, verifiable canon details from iconic scenes, then escalate into one sharp theory (explicitly framing unconfirmed predictions with 'What if...' rather than stating fake scenes as fact).\n"
            "- Final beat (Beat 8) MUST be tagged `visual_mode: \"ai_scene\"` and end abruptly on ONE crisp 6-to-9 word A-vs-B debate question viewers can answer in 2 words (e.g. 'Was it Kang\'s signal or Doom\'s trap?') that loops straight back into Beat 1 (ZERO spoken 'like', 'comment', or 'subscribe')."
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
1. EXACTLY 8 BEATS (Total **66 to 82 words** = crisp **26 to 33 seconds** at 1.12x pace for >100% Shorts completion & replays!).
   - Beats 1-7 MUST each be **8 to 11 natural, fluid, grammatically complete spoken English words** (NEVER drop articles like 'the', 'a', or 'his' to save words, NEVER write choppy fragments like 'mourns lost child' or 'destabilizing multiverse', and NEVER cut off an idiom early).
   - NEVER write spoken bullet labels like "Speculation:", "Theory:", "Fact:", or "Twist:" — transition naturally ("Wait—what if...", "Here's the twist..."). Note: opening a Part 2 Short with "Part 2:" IS required when STORY MODE is PART2_RESOLUTION.
   - BANNED phrases: "this speculation suggests", "theories suggest", "remarkably", "beyond any repair", "hangs in the balance", "remains a mystery", "battle rages on", "recent re-releases", "closed the gauntlet".
   - AUTHENTIC FAN LORE & TTS-SAFE NUMBERS: Write universe numbers with a SPACE instead of a hyphen ("Earth 616", "Earth 10005" — NEVER write "Earth-10005" with a hyphen because TTS reads the hyphen as "minus"). Cite specific canon scenes, never vague meta talk.
   - Beat 1 MUST feature a recognizable ALREADY-RELEASED character or iconic film moment (`visual_mode: "real_scene"`) with immediate dramatic conflict in 2 seconds.
   - OPEN & CLOSED LOOPS RETENTION CHAIN (0-3s CRITICAL): Beat 1 MUST open immediately with a shocking contradiction or mysterious claim that opens a burning 'Wait—how/why?' question in the first 3 seconds. Then EVERY beat from Beat 2 through Beat 7 MUST close the previous beat's question while immediately opening a bigger new question (Answer -> 'Wait, what?' -> Answer -> 'Wait, what?'), chaining one single mystery to a chilling payoff twist on Beat 7. NEVER list disconnected facts or jump randomly across unrelated characters.
   - Always use `speaker: "NARRATOR"` for EVERY beat (single consistent narrator voice).
2. STRICT CANON ACCURACY & NO FABRICATED RELICS:
   - Obey the VERIFIED CANON FACT SHEET word-for-word.
   - NEVER confuse a movie title with a character name ("Avengers: Doomsday" is the movie; the villain is Doctor Doom).
   - NEVER invent fake relics (Doctor Doom does NOT wear a medieval crown or beard — he wears a riveted silver metallic mask and emerald hooded cloak).
3. 50/50 REAL MOVIE STILLS + PHOTOREALISTIC LIVE-ACTION AI FRAMES:
   - Tag **4-5 beats** (ALWAYS including Beat 1!) as `visual_mode: "real_scene"` whenever referencing iconic ALREADY RELEASED movie/TV characters (Sentry/Bob Reynolds, Loki, Tony Stark, Doctor Strange, Spider-Man, Wolverine, Godzilla, Kong, Paul Atreides, Batman).
   - Tag **3-4 beats** (ONLY unfilmed Doctor Doom / SpaceGodzilla / cosmic artifacts / portals — NEVER unmasked released humans like Wong, Shang-Chi, Kamala Khan, or Carol Danvers, which MUST be `visual_mode: "real_scene"`) as `visual_mode: "ai_scene"`.
   - NEVER write meta-filler like "Fans argue" or repeat the same Earth number in a contrast ("Earth 616, not Earth 616").
   - For EVERY `"real_scene"` beat, set `beat_tmdb_title` strictly to the ALREADY RELEASED movie/TV title matching that beat (e.g. `"Thunderbolts*"`, `"Loki"`, `"Avengers: Endgame"`, `"Doctor Strange in the Multiverse of Madness"`, `"Godzilla x Kong: The New Empire"`, `"Dune: Part Two"`).
   - In `expected_subject`, name the EXACT visible character and action in 3-6 words (e.g. `"Bob Reynolds Sentry glowing golden"`, `"Loki holding glowing green timelines"`, `"Doctor Strange casting emerald magic"`). On every beat (especially Beat 1), `expected_subject` MUST name the exact primary character mentioned in that beat's `narration` (never substitute Mystique, Ms. Marvel, or Captain Marvel when `narration` is about Beast).
   - NO LITERAL PUNS OR TEXT PROPS IN `ai_scene_prompt`: Never put vials, bottles, screens, signs, books, runes, or text graphics in `ai_scene_prompt`. Describe authentic IMAX live-action cinema frames.
   - ULTRA-DETAILED POSITIVE-ONLY CHARACTER PROMPTS: For EVERY character in `ai_scene_prompt`, describe exact live-action facial structure, hair, skin tone, costume colors/materials, pose, lighting, and setting using ONLY positive descriptions (NEVER write negative "NO X" lists, because FLUX draws the negated words!). Examples: Doctor Doom = sculpted brushed-silver metallic faceplate with shadowed eye slits, dark emerald hooded wool cloak over gunmetal armor; Beast (Hank McCoy) = sturdy broad-shouldered stocky blue-furred humanoid mutant scientist with realistic human facial proportions, intelligent brow, prominent thin round wire-frame glasses on his nose, neatly groomed cobalt-blue fur across his face and hands, swept-back dark-blue hair and sideburns, wearing a buttoned white medical lab coat over a dark navy crew-neck shirt; Monica Rambeau = Black woman with dark natural coils in matte white-and-black tactical flight suit; Maria Rambeau / Binary = Black woman with dark braids in luminous white-and-crimson cosmic armor; Sentry = clean-shaven blonde hero in matte-gold and dark-navy suit with navy cape.
   - STRICT UNIVERSE VISUAL STRUCTURE: Every `ai_scene_prompt` MUST describe concrete, film-accurate architecture, wardrobe, lighting, and creature anatomy native to that exact franchise (e.g. Dune = brutalist sandstone Arrakis, dusty charcoal Fremen stillsuits, ice-blue spice eyes, organic pale-tan sandtrout membrane, colossal eyeless sandworms; never superhero capes, Egyptian hieroglyphs, or abstract glass/crystal shapes).
4. Output a 3-6 word `music_search_query` matching this franchise's iconic sound.
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "Natural, readable 5-8 word curiosity hook under 55 chars (e.g. 'Shang-Chi\'s Rings Summoned Doctor Doom? 🌀' — NEVER choppy keyword salad, NO #Shorts, NO Part 1/2)",
  "description": "2-sentence curiosity summary + 'New Fans Assemble Network (F.A.N.) breakdowns drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags",
  "franchise": "{topic_packet['franchise']}",
  "tmdb_search_title": "{topic_packet.get('tmdb_fallback', topic_packet['upcoming_title'])}",
  "music_search_query": "Exact 3-6 word soundtrack/theme query",
  "story_mode": "{mode}",
  "cliffhanger_hook": "If PART1_CLIFFHANGER, exact 6-10 word question phrase matching Beat 8; else empty string",
  "part2_resolution_notes": "If PART1_CLIFFHANGER, 2-sentence Part 2 payoff answering Beat 8; else empty string",
  "beats": [
    {{
      "speaker": "NARRATOR",
      "narration": "8 to 11 natural, punchy spoken words with concrete lore",
      "visual_mode": "real_scene | ai_scene",
      "beat_tmdb_title": "Already-released movie or TV show title",
      "expected_subject": "3 to 6 word exact character and scene visible on screen",
      "scene_clip_query": "Clean raw movie scene search query",
      "ai_scene_prompt": "Rich 35mm live-action cinema still describing exact character appearance (face, hair, skin tone, exact costume materials/colors), action, lighting, and detailed movie setting using positive descriptions only",
      "motion": "zoom_in | zoom_out | pan_left | pan_right",
      "pause_after_ms": 120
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

    # Enforce single voice + guaranteed "Part 2:" spoken opening + (Part 1)/(Part 2) title tags
    beats = script.get("beats") or []
    for b in beats:
        b["speaker"] = "NARRATOR"

    if mode == "PART2_RESOLUTION":
        if beats:
            b0 = (beats[0].get("narration") or "").strip()
            if not re.match(r"^part\s*2\b", b0, flags=re.IGNORECASE):
                beats[0]["narration"] = f"Part 2: {b0}"
        script["title"] = _tag_part_title(script.get("title", ""), "Part 2")
    elif mode == "PART1_CLIFFHANGER":
        script["title"] = _tag_part_title(script.get("title", ""), "Part 1")

    if mode == 'STANDALONE':
        try:
            from shorts_growth_filters import clean_short_title
            script['title'] = clean_short_title(script.get('title', ''))
        except Exception:
            pass
    return script
