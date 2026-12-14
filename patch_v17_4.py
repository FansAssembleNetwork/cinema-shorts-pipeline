with open("visual_composer.py", "r", encoding="utf-8") as f:
    vc = f.read()

# 1. Tighten GIPHY meme/cartoon/text rejection keywords
old_rej = 'blu[-\\s]?ray|digital|in theaters|now playing|available now|dvd|caption|subtitle|come again'
new_rej = (
    'blu[-\\s]?ray|digital|in theaters|now playing|available now|dvd|caption|subtitle|come again|'
    'cartoon|animated|animation|8-bit|pixel|retro|ok hand|thumbs|lets go|let\'s go|things just|got out of hand'
)
assert old_rej in vc, "Could not locate _GIPHY_MEME_REJECT_RE"
vc = vc.replace(old_rej, new_rej, 1)

# 2. Prefer verified studio clips ONLY when building multi-shot montages so random meme GIFs don't sneak into shots 2-4
old_others = '''    # Order remaining clips: verified + fresh first, then verified reuse, then remaining
    others = [p for i, p in enumerate(probed) if i != lead_i]
    others.sort(key=lambda p: (p[4], p[5], p[7]), reverse=True)
    ordered = [probed[lead_i]] + others'''

new_others = '''    # Order remaining clips: strictly prefer verified studio clips so meme-caption GIFs don't sneak into shots 2-4
    others = [p for i, p in enumerate(probed) if i != lead_i and p[4]]
    if not others:
        others = [p for i, p in enumerate(probed) if i != lead_i]
    others.sort(key=lambda p: (p[4], p[5], p[7]), reverse=True)
    ordered = [probed[lead_i]] + others'''

assert old_others in vc, "Could not locate montage ordering block"
vc = vc.replace(old_others, new_others, 1)

# 3. Track session_tmdb_used so real_tmdb_reuse never repeats the exact same still twice in one Short
old_sess = '"session_vault_used": set(),'
new_sess = '"session_vault_used": set(),\n        "session_tmdb_used": set(),'
assert old_sess in vc, "Could not locate session_vault_used"
vc = vc.replace(old_sess, new_sess, 1)

old_reuse = '''    for ent_name in cand_entities:
        for u in (entity_cache.get(ent_name) or {}).get("stills", []):
            try:
                r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_jpg):
                    return idx, out_jpg, False, f"real_tmdb_reuse:{ent_name}", None
            except Exception:
                continue'''

new_reuse = '''    sess_tmdb = state.setdefault("session_tmdb_used", set())
    for allow_dup in (False, True):
        for ent_name in cand_entities:
            for u in (entity_cache.get(ent_name) or {}).get("stills", []):
                ukey = os.path.basename(u)
                if not allow_dup:
                    with state["budget_lock"]:
                        if ukey in sess_tmdb:
                            continue
                try:
                    r = requests.get(u, headers=HTTP_HEADERS, timeout=(4, 6))
                    if r.status_code == 200 and len(r.content) > 15000 and _frame_image_9x16(r.content, out_jpg):
                        with state["budget_lock"]:
                            sess_tmdb.add(ukey)
                        return idx, out_jpg, False, f"real_tmdb_reuse:{ent_name}", None
                except Exception:
                    continue'''

assert old_reuse in vc, "Could not locate real_tmdb_reuse loop"
vc = vc.replace(old_reuse, new_reuse, 1)

with open("visual_composer.py", "w", encoding="utf-8") as f:
    f.write(vc)
print("OK: visual_composer.py patched to v17.4")

with open("main.py", "r", encoding="utf-8") as f:
    mp = f.read()
mp = mp.replace("v17.3", "v17.4")
with open("main.py", "w", encoding="utf-8") as f:
    f.write(mp)
print("OK: main.py patched to v17.4")
