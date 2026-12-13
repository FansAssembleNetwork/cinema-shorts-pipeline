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
    "this speculation suggests",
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
    if len(beats) < 10 or len(beats) > 13:
        return False, f"Got {len(beats)} beats (need 11-12 so Short runs ~52-58 seconds)"

    narration_lines = [(b.get("narration") or "").strip() for b in beats]
    full_text = " ".join(narration_lines).lower()
    total_words = sum(len(ln.split()) for ln in narration_lines)

    if total_words < 108 or total_words > 146:
        return False, f"Word count {total_words} out of range (need 118-138 words for a crisp 52-58s Short under 1 min)"

    short_beats = sum(1 for ln in narration_lines if len(ln.split()) < 7)
    if short_beats > 2:
        return False, f"{short_beats} choppy short beats (<7 words); write full, natural spoken English sentences"

    if any(_SPOKEN_LABEL_RE.match(ln) for ln in narration_lines):
        return False, "Narration contains spoken header label like 'Speculation:' or 'Theory:' — speak naturally instead"

    last_line = narration_lines[-1].lower()
    if not any(k in last_line for k in ("like", "subscribe", "comment", "guess")):
        return False, "Final beat missing Like/Comment/Subscribe CTA"

    if re.search(r"(?:secret wars|doomsday|brand new day|dune\s*part\s*three|batman\s*part\s*ii)[^.!?]{0,35}(?:post[-\s]?credit|mid[-\s]?credit|episode\s*1)", full_text):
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
    if any(k in narrs[-1].lower() for k in ("like", "subscribe", "comment", "guess", "verdict")):
        score += 30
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
                    {"role": "system", "content": "You are an elite viral YouTube Shorts movie-breakdown writer. Write sharp, conversational storytelling with concrete canon details—never generic trailer cliches. HIGH-RETENTION FAN-THEORY, SYNC & VISUAL RULES (v18.7 — ALL CINEMATIC UNIVERSES): 1) Write 10-12 beats totaling 118-136 words (52-58 seconds runtime, strictly under 60s). ONE concrete visual point per beat so the image switches at the exact moment narration moves to the next point. 2) UNIVERSAL 4-ACT FAN STORY STRUCTURE (Marvel, Harry Potter, MonsterVerse, Dune, Star Wars, DC, GOT, Jumanji, Stranger Things, etc.): - Beat 0 (0-4s Visual-Aligned Hook): Open with a sharp curiosity question or bold lore contradiction naming the iconic hero/villain/monster in the first 6 words so the opening real movie frame matches the spoken words 100% AND hooks fans scrolling Shorts. NEVER start with 'Everyone missed' or 'Most fans missed'. Never write 'Doctor Doomsday'. - Beats 1-4 (Real Canon Proof): Cite 2-3 REAL, specific in-universe details fans recognize (named artifacts, scenes, spells, post-credit moments, comic/book lore, character quotes). - Beats 5-8 (Mind-Blowing Twist & Stakes): Deliver ONE concrete, surprising theory connecting those canon clues to the upcoming movie/series. STRICTLY FORBIDDEN: generic PR/marketing filler ('showrunners promised', 'expanded runtime', 'minor book mentions', 'complete reinvention', 'television formula', 'ultimate crossover'). Tell an actual in-universe story! - Beats 9-11 (2-Sided Fan Debate + CTA): Pose a sharp two-sided lore question fans will want to argue over in the comments (e.g. 'Is X actually saving Y or secretly trapping them?'), then close with a punchy Like, Comment, and Subscribe to Fans Assemble Network CTA. 3) ZERO AI HUMANS RULE: Set visual_mode='real_scene' on Beat 0 (MUST match Beat 0's named recognizable character/cast!) AND on EVERY beat showing unmasked human characters. 4) Use visual_mode='ai_scene' ONLY on 3-4 beats depicting unmistakable NON-HUMAN subjects: iconic movie props/artifacts, dimensional portals, unfilmed giant monsters (SpaceGodzilla, Sandworm, Dragon) — ALWAYS use visual_mode='real_scene' for released Godzilla and Kong movie scenes (max 3 ai_scene beats total on MonsterVerse), fully masked icons (Doctor Doom steel mask, Spider-Man mask, Batman cowl), or atmospheric empty movie locations. 5) On EVERY ai_scene beat, write a richly detailed 45-65 word theatrical live-action film-still 'ai_scene_prompt' specifying: exact subject appearance & weathered costume materials, concrete physical action & iconic prop/weapon/energy, layered foreground & background environment (NEVER plain black voids or medieval fantasy clichés), dramatic practical lighting & atmospheric particles, and cinema lens/angle. Return ONLY valid JSON."},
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
            fix_prompt = prompt + f"\n\nFIX REQUIRED: Your draft was rejected because: {reason}. Return ALL 11-12 beats (strictly 10-13) (122-142 total words) ending with the exact CTA beat!"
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
            fix_prompt = prompt + f"\n\nFIX REQUIRED: {reason}. You MUST output 11-12 complete beats (122-142 total words) ending with the exact CTA beat!"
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
        fix_prompt = prompt + f"\n\nCRITICAL REWRITE REQUIRED: {reason}. Write ALL 11-12 beats (strictly 10-13) (122-142 total words) ending with the exact CTA beat!"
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
            "- Beats 8-9 MUST deliver ONE sharp payoff from the decoded canon clues.\n"
            "- Second-to-last beat MUST freeze on ONE specific unanswered mystery question.\n"
            "- `cliffhanger_hook` MUST be a concise 6-10 word noun/question phrase (NO trailing question mark).\n"
            "- Final beat (CTA) MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, drop your guess, and subscribe to Fans Assemble Network for Part 2 at 6:16!\""
        )
    elif mode == "PART2_RESOLUTION":
        ending_rule = (
            f"PART 2 RESOLUTION (Resolves '{topic_packet.get('part1_title')}'):\n"
            f"- Beat 1 MUST be a standalone viral hook that works even for new viewers who missed Part 1 — "
            f"NEVER say 'Remember that cliffhanger'. Instead open punchily about '{hook_clean}' (e.g., "
            f"'Everyone missed who secretly holds the real answer—here is the Part 2 reveal.').\n"
            f"- Deliver the full payoff using: {topic_packet.get('resolution_notes', '')}\n"
            "- Final beat MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, comment your verdict, and subscribe to Fans Assemble Network for the next secret!\""
        )
    else:
        ending_rule = (
            "STANDALONE CURIOSITY ARC:\n"
            "- Decode 2 real, verifiable canon details from iconic scenes/post-credit moments, then escalate into a gripping theory.\n"
            "- Final beat MUST be tagged `visual_mode: \"ai_scene\"` and say EXACTLY: "
            "\"Hit like, comment your guess, and subscribe to Fans Assemble Network for the next breakdown!\""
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
1. EXACTLY 11 OR 12 BEATS (Total **122 to 142 words** = 53 to 59 seconds at a relaxed, normal speaking pace!).
   - Every beat MUST be **10 to 13 natural, grammatically complete spoken English words** (NEVER drop "a", "an", "the", or "his/her", and NEVER sound rushed or robotic).
   - NEVER write spoken bullet labels like "Speculation:", "Theory:", "Fact:", or "Twist:" — transition naturally in conversation ("Wait—what if...", "Here is the wild twist...").
   - BANNED phrases: "this speculation suggests", "theories suggest", "remarkably", "beyond any repair", "hangs in the balance", "remains a mystery", "battle rages on", "recent re-releases", "closed the gauntlet".
   - AUTHENTIC FAN LORE & DIGITS: Always write universe numbers in digits ("Earth-616", "Earth-10005", NEVER spelled out as "Earth-six-sixteen"). Use true in-universe phrasing ("snapped the Nano Gauntlet", "wielded the Infinity Stones") and cite specific scenes, never vague meta talk.
   - Beat 1 MUST hook a cold scroller in 2 seconds with a bold paradox or twist. NEVER use double punctuation like "??".
   - Use `speaker: "NARRATOR"` for most beats and `speaker: "ALT"` for **1 sharp rhetorical question beat** mid-video (Beat 5 or 6).
2. STRICT CANON ACCURACY & NO FABRICATED RELICS:
   - Obey the VERIFIED CANON FACT SHEET word-for-word.
   - NEVER confuse a movie title with a character name ("Avengers: Doomsday" is a movie title—the villain is Doctor Doom, NEVER "Doomsday").
   - NEVER invent fake relics, fake powers, or wrong adjectives (e.g., Doctor Doom does NOT wear a "cursed crown"—he uses Latverian armor, sorcery, and tech; Logan is not "ancient"). Anchor Beats 1-6 in real released canon, then build a believable theory on top of real lore.
3. CLEAN MOVIE CLIPS + PHOTOREALISTIC LIVE-ACTION AI FRAMES:
   - Tag **6-7 beats** as `visual_mode: "real_scene"` whenever referencing iconic ALREADY RELEASED movie/TV scenes.
   - In `scene_clip_query`, target ONLY clean raw movie/TV footage (e.g., `"Deadpool and Wolverine Paradox Anchor Being official clip 4k"` or `"The Marvels mid credit scene Beast HD"`). NEVER write `"explained"`, `"breakdown"`, `"theory"`, or `"reaction"` in `scene_clip_query`.
   - Tag **4-5 beats** as `visual_mode: "ai_scene"` for unfilmed scenes, hypothetical twists, and the Final CTA beat.
   - For EVERY `"real_scene"` beat, set `beat_tmdb_title` strictly to the 1-2 ALREADY RELEASED titles matching this topic.
   - NO LITERAL PUNS IN `ai_scene_prompt`: Never put metaphorical words like "anchor", "seed", or "key" into `ai_scene_prompt` (AI models draw a literal ship's anchor or plant seed!). Always describe the actual visual scene (e.g., a glowing multiverse nexus or silhouetted superhero).
   - LIVE-ACTION CHARACTER REPLICATION GUIDE (write every `ai_scene_prompt` as an authentic live-action film production still — specify camera lens, practical lighting, authentic weathered costume materials; NEVER write "3D render", "digital art", "neon", "concept art"):
     * Doctor Strange (Stephen Strange): rugged man in his 40s with neat dark goatee and silver-streaked temples, layered dark-navy textured mystic sorcerer tunic with cloth sashes, billowing crimson Cloak of Levitation with high sculpted collar, bronze Eye of Agamotto, glowing golden-orange Eldritch mandala sparks orbiting his hands (NO wooden wizard staff).
     * Clea: fierce platinum-blonde woman in a textured dark-violet and gunmetal paneled superhero battle suit with silver-purple armor accents and violet cape, gripping a glowing violet-white crystalline dimensional sword slicing a jagged electrified purple tear in reality.
     * Dormammu / Dark Dimension: surreal Marvel Dark Dimension packed with floating iridescent violet, magenta, and obsidian fractal crystal monoliths, inverted gravity shards, glowing cosmic dust nebulae, and Dormammu's colossal dark-violet cosmic energy face with burning violet eyes (NO Gothic stone castle, NO candles, NO clip-art runes).
     * Incursion / Multiverse Collapse: sky-splitting cosmic incursion where two alternate city skylines bleed upside-down into each other through torn blazing crimson-and-violet dimensional shockwaves and floating debris under volumetric light rays.
     * Doctor Doom: menacing live-action sovereign in a battle-scarred riveted brushed-steel faceplate with shadowed eye slits, heavy rough-woven dark forest-green hooded wool cloak over dark gunmetal tech-plate armor, brass cloak clasps, crackling emerald-green arcane energy inside a stormy misty iron citadel or dark cosmic void (NO orange Doctor Strange sling-ring portal, NO sunlit medieval castle).
     * Wanda Maximoff / Scarlet Witch: pale woman with windswept auburn waves, weathered dark crimson leather corset and tattered burgundy wool coat, forged dark-red metallic crown headpiece, subtle translucent crimson energy wisps around fingertips, moody dim interior film lighting.
     * Deadpool: scuffed matte red-and-black paneled leather tactical suit with fine black stitching, expressive white eye lenses, twin katana hilts strapped behind shoulders, realistic dusty daylight cinema lighting.
     * Wolverine / Logan: grizzled man in his late 40s with messy dark hair and thick mutton-chop beard, battle-worn matte yellow-and-navy paneled tactical suit, scratched brushed-steel claws, gritty natural cinema lighting.
     * Spider-Man / Symbiote: finely textured red-and-navy woven fabric suit with raised matte black webbing, realistic glossy black organic liquid symbiote creeping across the shoulder under wet city streetlight at night.
     * Beast (Hank McCoy): muscular scientist covered in dense dark indigo-blue fur wearing thin round wire spectacles and a crisp white cotton medical lab coat, cool clinical hospital lighting.
     * Monica Rambeau: Black woman with natural dark curls wearing a fitted white-and-black woven tactical flight suit in a metallic white medical bay, soft clinical lighting.
     * Loki: lean pale man with windswept shoulder-length black hair in weathered dark-emerald woven linen robes and aged gold clasps, grasping luminous emerald-gold timeline strands in cosmic shadow.
     * Eddie Brock: rugged bearded man in his 40s wearing a worn brown leather jacket over a faded grey tee seated at a dimly lit wooden Mexican beach bar with warm amber tungsten lamps.
     * Paul Atreides: pale intense young man with tousled dark hair and vivid ice-blue eyes in a dusty matte charcoal Fremen stillsuit under harsh natural desert sun.
     * Sandworm: colossal eyeless ring-toothed desert worm erupting from sunlit Arrakis sand dunes, raw tan leathery segmented hide, thick airborne dust haze, NO legs, NO cobra hood.
   - STRICT BAN ON TEXT-PRONE PROPS: NEVER include vials, bottles, jars, labels, screens, signs, books, scrolls, runes, or text graphics in `ai_scene_prompt`.
   - FINAL CTA BEAT BACKDROP: Describe a rich, atmospheric wide live-action cinematic movie frame matching this franchise (e.g., silhouetted hero facing a swirling golden-crimson multiverse rift with volumetric light rays) — NEVER a plain empty black screen.
4. Output a 3-6 word `music_search_query` matching this franchise's iconic sound.
5. {ending_rule}

Return STRICT JSON:
{{
  "title": "High-curiosity, unique title under 62 chars with 1 emoji ending in #Shorts",
  "description": "2-sentence curiosity summary + 'New Fans Assemble Network (F.A.N.) breakdowns drop daily at 6:16 PM & 1:13 AM IST 👀' + 'Images & metadata via TMDB.' + 4-5 targeted hashtags",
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
      "pause_after_ms": 150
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
