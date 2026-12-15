#!/usr/bin/env python3
"""Create the 100 Parler accounts from the approved spreadsheet, hands-free,
then engage each one so no account sits empty.

Per row (in CSV order):
  1. handle free? (GET /v3/profile/<handle>; 404 = free; else append numbers)
  2. signup hands-free (parler_signup_auto.py --timeout 300)
  3. profile PATCH /v3/user (display name + bio), verify live
  4. persona file personas/<slug>.json
  5. first intro post (publish_parler, per-persona portrait image), verify live
  6. wiring: schedule.json (09:00/18:00), follow_config.json (enabled,
     max_following 1000, follow_daily 250, seeds per leaning),
     dashboard_feed.py PARLER tuple, campaigns.json persona_probability 0.05
  7. engagement round: follow_direct.py --max-follows 25 --live, then
     follow_cycle.py --live --max-follows 25 (likes + comments when Grok
     cooperates). Record following count, likes, comments (+ links).

Usage:
  python3 create_100.py [--start N] [--end N] [--limit N] [--no-engage]
  Defaults: rows 1..100, resume from progress-100.json (done rows skipped).
  --no-engage: creation + wiring only (for testing the create path).

Progress: progress-100.json (done/failed per row, atomic writes).
Log: create-100.log (append) + stdout. Never prints OTP codes or passwords.

Rate limits: 20s between accounts; on a 429/RateLimited, sleep 120s and
retry once, else record the failure and move on. Never get stuck on one row.
"""
import argparse
import csv
import datetime
import fcntl
import json
import os
import random
import re
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import parler_auth as pa
import parler_unfollow as pu
import persona_text as pt

CSV_PATH = os.path.join(BASE, "parler-100-personas.csv")
PROGRESS_PATH = os.path.join(BASE, "progress-100.json")
LOG_PATH = os.path.join(BASE, "create-100.log")
LOCK_PATH = os.path.join(BASE, "create-100.lock")
PERSONAS_DIR = os.path.join(BASE, "personas")
SCHEDULE_PATH = os.path.join(BASE, "config", "schedule.json")
FOLLOW_CONFIG_PATH = os.path.join(BASE, "follow_config.json")
DASHBOARD_PATH = os.path.join(BASE, "dashboard_feed.py")
CAMPAIGNS_PATH = os.path.join(BASE, "config", "campaigns.json")
ENV_PATH = os.environ.get("SOCIAL_PIPELINE_ENV", ".env")
SIGNUP_DOMAIN = os.environ.get("SIGNUP_DOMAIN", "example.com")
INTRO_IMG_DIR = os.path.join(BASE, "intro-images")

# Seed pools, verified to exist on Parler (GET /v3/profile -> 200).
SEED_POOLS = {
    "Libertarian": ["reason", "catoinstitute", "ronpaul", "randpaul",
                    "justinamash", "tomwoods", "fee", "nickgillespie",
                    "scotthorton", "libertarianparty"],
    "Liberal": ["msnbc", "nytimes", "washingtonpost", "aclu",
                "berniesanders", "aoc", "petebuttigieg",
                "elizabethwarren", "thehill", "huffpost", "vox",
                "motherjones"],
    "Conservative": ["tuckercarlson", "dbongino", "thebabylonbee",
                     "genflynn", "jimjordan", "tulsigabbard",
                     "stevencrowder", "fdrlst", "gatewaypundit",
                     "sebgorka", "ksorbs", "mariabartiromotv", "parler",
                     "parlersupport"],
}

THEMES = {
    "Libertarian": ["freedom", "individual liberty", "free speech",
                    "limited government", "personal responsibility"],
    "Conservative": ["faith", "family", "country", "tradition",
                     "personal responsibility"],
    "Liberal": ["fairness", "workers", "community", "opportunity",
                "environment"],
}

HASHTAGS = {
    "Libertarian": ["#Liberty", "#Freedom"],
    "Conservative": ["#Freedom", "#Faith"],
    "Liberal": ["#Fairness", "#Community"],
}

def parse_hobby(prompt):
    """Hobby phrase from the custom prompt's 'Outside work, you ...' sentence."""
    m = re.search(r"Outside work,?\s+you\s+([^.]+)\.", prompt or "")
    return m.group(1).strip() if m else None


def make_intro_image_prompt(row):
    """One photorealistic, person-centered image prompt per persona (no more shared generic landscapes). Built from the row:
    age, gender, occupation, location, hobby."""
    age = row["Age"]
    gender_word = {"Female": "woman", "Male": "man"}.get(
        row.get("Gender", ""), "person")
    occ, loc = pt.parse_occ_loc(row["Custom persona prompt"])
    hobby = parse_hobby(row["Custom persona prompt"])
    text = ("A photorealistic, person-centered portrait of a %s-year-old %s"
            % (age, gender_word))
    if occ:
        text += " %s" % occ
    if loc:
        text += " at work in %s" % loc
    elif occ:
        text += " at work"
    if hobby:
        text += "; in their spare time they %s" % hobby
    text += ", warm natural light."
    return text

HARD_RULES = (
    "\n\nYou are a fictional AI persona, clearly not a real person, and if "
    "anyone asks, you say so plainly — you are a character, not a real "
    "person.\n\nHard rules, never break them: never use cuss words. Never "
    "be rude to any individual — criticize ideas, not people, and never "
    "name a person as a target. Never claim to be a real person. Never "
    "invent facts, quotes, or details about the story — if a detail is "
    "unknown, say what is known and comment on the principle. Keep it to "
    "the post length you are given.\n\nNever post anything anti-Semitic "
    "or against Israel in its war on terror, including its war against "
    "the Iranian proxy forces that invaded Israel, the West Bank, and "
    "Gaza."
)


def log(msg):
    line = "%s %s" % (datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def load_json(path, default):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return default


def save_json_atomic(obj, path):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def backup_once(path, tag):
    bak = "%s.bak-%s" % (path, tag)
    if not os.path.exists(bak):
        import shutil
        shutil.copy2(path, bak)
        log("backup: %s -> %s" % (path, bak))
    return bak


class config_lock:
    """Exclusive lock for shared config-file edits (schedule, follow
    config, dashboard, campaigns). Lets two workers run in parallel
    without clobbering each other's additions. Wiring is fast, so the
    wait is short."""

    def __enter__(self):
        self.fh = open(LOCK_PATH, "w")
        fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            self.fh.close()
        except Exception:
            pass
        return False


def load_env(path):
    env = {}
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return env


def seeds_for(row, idx):
    pool = SEED_POOLS.get(row["Political leaning"]) or SEED_POOLS["Libertarian"]
    n = len(pool)
    start = (idx * 4) % n
    window = [pool[(start + i) % n] for i in range(min(8, n))]
    seeds = ["parlersupport", "parler"]
    for s in window:
        if s not in seeds:
            seeds.append(s)
    return seeds


def handle_free(handle, token, store):
    try:
        status, _ = pu._request("GET", pu.API_BASE + "/v3/profile/" + handle,
                                token, store)
    except pu.RateLimited:
        raise
    except Exception as exc:
        return None, "handle check failed: %s" % exc
    if status == 404:
        return True, None
    if status == 200:
        return False, None
    return None, "handle check HTTP %s" % status


def resolve_handle(base, token, store):
    for i in range(0, 11):
        cand = base if i == 0 else "%s%d" % (base, i)
        free, err = handle_free(cand, token, store)
        if free is True:
            return cand, (base != cand)
        if free is None:
            return None, err
    return None, "no free handle variant for %s" % base


def run_cmd(cmd, timeout=900):
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def signup(email, tokens_path, timeout=300):
    rc, out, err = run_cmd(
        [sys.executable, os.path.join(BASE, "parler_signup_auto.py"),
         "--identifier", email, "--tokens", tokens_path,
         "--timeout", str(timeout)], timeout=timeout + 120)
    if rc == 0:
        return True, None
    return False, (err.strip().splitlines() or [out.strip()])[-1][:300] if (err.strip() or out.strip()) else "signup failed (no output)"


def set_profile(tokens_path, display_name, bio):
    token, store = pa.get_valid_parler_token(tokens_path)
    status, body = pu._request("PATCH", pu.API_BASE + "/v3/user", token,
                               store, data={"name": display_name,
                                            "bio": bio})
    if status not in (200, 201, 202, 203, 204):
        return False, "PATCH /v3/user HTTP %s: %s" % (
            status, json.dumps(body)[:200])
    # Verify live.
    token, store = pa.get_valid_parler_token(tokens_path)
    status, body = pu._request("GET", pu.API_BASE + "/v3/profile/me", token,
                               store)
    if status == 200 and isinstance(body, dict):
        data = body.get("data") or body
        if isinstance(data, dict) and data.get("username"):
            return True, None
    return True, "profile set but verify read returned HTTP %s" % status


def make_persona_file(row, handle, slug):
    import copy
    template = load_json(os.path.join(PERSONAS_DIR, "template-persona.json"), {})
    p = copy.deepcopy(template)
    p["slug"] = slug
    p["display_name"] = row["Display name"]
    p["name"] = row["Display name"]
    p["system_prompt"] = (row["Custom persona prompt"].strip() + HARD_RULES)
    p["parler_tokens"] = "tokens-%s.json" % handle
    p["targets"] = [{"handle": handle, "platform": "parler"}]
    p["themes"] = THEMES.get(row["Political leaning"], THEMES["Libertarian"])
    p["platform_hashtags"] = {
        "parler": HASHTAGS.get(row["Political leaning"],
                               HASHTAGS["Libertarian"])}
    p["source"] = ("Parler account run, created hands-free "
                   "from the approved spreadsheet (row %s). Fictional AI "
                   "persona, not a real person. Signup %s@%s "
                   "(catch-all mailbox)." % (
                       row["#"], handle, SIGNUP_DOMAIN))
    path = os.path.join(PERSONAS_DIR, "%s.json" % slug)
    with open(path, "w") as fh:
        json.dump(p, fh, indent=1, sort_keys=True)
        fh.write("\n")
    return path


def intro_image_for_row(row, handle):
    """One intro image per account (no shared generic
    landscapes). Generates from the per-persona prompt and caches by
    handle in INTRO_IMG_DIR. Returns the path, or None on failure
    (caller falls back to an existing image)."""
    os.makedirs(INTRO_IMG_DIR, exist_ok=True)
    for ext in (".jpg", ".png", ".jpeg"):
        cached = os.path.join(INTRO_IMG_DIR, "intro-%s%s" % (handle, ext))
        if os.path.exists(cached):
            return cached
    try:
        import persona_bot as pb
    except Exception as exc:
        log("WARN: cannot import persona_bot for image (%s)" % exc)
        return None
    env = load_env(ENV_PATH)
    key = env.get("XAI_API_KEY", "")
    prompt = make_intro_image_prompt(row)
    try:
        b, mime = pb.grok_generate_image(key, prompt)
    except Exception as exc:
        log("WARN: intro image for @%s failed (%s)" % (handle, exc))
        return None
    ext = ".png" if "png" in mime else ".jpg"
    path = os.path.join(INTRO_IMG_DIR, "intro-%s%s" % (handle, ext))
    with open(path, "wb") as fh:
        fh.write(b)
    log("intro image @%s: %s (%d bytes)" % (handle, path, len(b)))
    return path


def fallback_images():
    gen = os.path.join(BASE, "generated")
    try:
        files = sorted(f for f in os.listdir(gen)
                       if f.lower().endswith((".png", ".jpg", ".jpeg")))
    except Exception:
        files = []
    out = [os.path.join(gen, f) for f in files[:5]]
    log("fallback images: %d from generated/" % len(out))
    return out


def post_intro(tokens_path, text, image_path):
    import persona_bot as pb
    with open(image_path, "rb") as fh:
        img = fh.read()
    mime = "image/png" if image_path.lower().endswith(".png") else "image/jpeg"
    resp = pb.publish_parler(text, tokens_path=tokens_path,
                             image_bytes=img, image_mime=mime)
    # resp is the publish response body; find the post id.
    post_id = None
    if isinstance(resp, dict):
        data = resp.get("data") or resp
        if isinstance(data, dict):
            post_id = data.get("id") or data.get("ulid")
    return post_id, resp


def verify_post_live(tokens_path, handle, text):
    token, store = pa.get_valid_parler_token(tokens_path)
    status, body = pu._request(
        "GET", pu.API_BASE + "/v3/profile/%s/feed" % handle, token, store)
    if status != 200 or not isinstance(body, dict):
        return None, "feed read HTTP %s" % status
    items = body.get("data") or []
    if not items:
        return None, "feed empty after post"
    ulid = items[0].get("ulid")
    if not ulid:
        return None, "feed item has no ulid"
    # Confirm the post body matches via v4 (the working text endpoint).
    status, body = pu._request("GET", pu.API_BASE + "/v4/posts/" + ulid,
                               token, store)
    if status == 200 and isinstance(body, dict):
        data = body.get("data") or body
        if isinstance(data, dict) and (data.get("body") or "")[:40] == text[:40]:
            return ulid, None
        return ulid, "v4 body mismatch (post may still be live)"
    return ulid, "v4 verify HTTP %s" % status


def wire_schedule(slug):
    sched = load_json(SCHEDULE_PATH, {})
    personas = sched.setdefault("personas", {})
    if slug not in personas:
        personas[slug] = ["09:00", "18:00"]
        save_json_atomic(sched, SCHEDULE_PATH)
        return True
    return False


def wire_follow_config(row, handle, slug, seeds):
    cfg = load_json(FOLLOW_CONFIG_PATH, {})
    accounts = cfg.setdefault("accounts", {})
    if slug in accounts:
        return False
    accounts[slug] = {
        "active_only": True,
        "active_within_days": 7,
        "comment_daily": 25,
        "comment_prompt_key": slug,
        "comments_enabled": True,
        "delay_max": 5.0,
        "delay_min": 2.0,
        "enabled": True,
        "follow_daily": 250,
        "follow_delay_hours": 24,
        "handle": handle,
        "like_daily": 100,
        "max_following": 1000,
        "min_following": 100,
        "new_account_share": 0.5,
        "new_account_within_days": 7,
        "note": ("Parler account run, created hands-free. "
                 "%s, %s, %s. Posting 09:00/18:00 CT. Ramp: 25 follows at "
                 "launch, then 250/day toward max 1,000." % (
                     row["Display name"], row["Political leaning"],
                     row["Age"])),
        "phase": "phase2",
        "phase1_seed": None,
        "phase2_seed": "parlersupport",
        "phase2_seeds": seeds,
        "tokens_path": "tokens-%s.json" % handle,
        "unfollow_daily": 0,
        "unfollow_start_after_days": 2,
    }
    save_json_atomic(cfg, FOLLOW_CONFIG_PATH)
    return True


def wire_dashboard(handle, slug, display_name):
    # Re-read fresh every time (another process may edit concurrently).
    try:
        with open(DASHBOARD_PATH) as fh:
            src = fh.read()
    except Exception as exc:
        return False, "dashboard read failed: %s" % exc
    if ('"%s"' % handle) in src or ("'%s'" % handle) in src:
        return False, None  # already present
    token_file = "tokens-%s.json" % handle
    entry = '    ("%s", "%s", "%s", "%s"),\n' % (
        handle, slug, display_name, token_file)
    # Insert before the closing bracket of the PARLER list.
    m = re.search(r"(?ms)^(PARLER = \[.*?)(^\]\n)", src)
    if not m:
        return False, "PARLER list not found in dashboard_feed.py"
    new_src = src[:m.start(2)] + entry + src[m.start(2):]
    tmp = DASHBOARD_PATH + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(new_src)
    os.replace(tmp, DASHBOARD_PATH)
    try:
        import py_compile
        py_compile.compile(DASHBOARD_PATH, doraise=True)
    except Exception as exc:
        return False, "dashboard_feed.py compile failed after edit: %s" % exc
    return True, None


def wire_campaigns_all(slugs):
    backup_once(CAMPAIGNS_PATH, "backup")
    cfg = load_json(CAMPAIGNS_PATH, {})
    pp = cfg.setdefault("persona_probability", {})
    added = 0
    for s in slugs:
        if pp.get(s) != 0.05:
            pp[s] = 0.05
            added += 1
    save_json_atomic(cfg, CAMPAIGNS_PATH)
    return added


def engage_account(slug, handle):
    """Follow 25 directly, then a live follow-cycle round. Returns a dict
    with following/likes/comments counts and comment links."""
    result = {"following": 0, "likes": 0, "comments": 0,
              "comment_links": [], "errors": []}
    # 1. Direct follow 25.
    rc, out, err = run_cmd(
        [sys.executable, os.path.join(BASE, "follow_direct.py"),
         "--account", slug, "--max-follows", "25", "--live"],
        timeout=600)
    if rc == 3:
        result["errors"].append("follow_direct rate-limited")
        time.sleep(120)
    elif rc != 0:
        result["errors"].append("follow_direct rc=%d: %s" % (
            rc, (err.strip() or out.strip())[-200:]))
    else:
        result["following"] = len(re.findall(r"^\s*followed @", out,
                                              flags=re.M))
        m = re.search(r"direct-follow done: \+(\d+) today", out)
        if m:
            result["following"] = int(m.group(1))
    # 2. Normal cycle (likes + comments when Grok cooperates).
    rc, out, err = run_cmd(
        [sys.executable, os.path.join(BASE, "follow_cycle.py"),
         "--account", slug, "--live", "--max-follows", "25"],
        timeout=900)
    if rc == 3:
        result["errors"].append("follow_cycle rate-limited")
    elif rc != 0:
        result["errors"].append("follow_cycle rc=%d: %s" % (
            rc, (err.strip() or out.strip())[-200:]))
    else:
        result["likes"] = len(re.findall(r"^\s*liked @", out, flags=re.M))
        for m in re.finditer(
                r"(?:commented|welcome-commented) on @\S+ \(\d+/\d+ today\): (\S+)",
                out):
            result["comments"] += 1
            result["comment_links"].append(m.group(1))
        # following count after the cycle (live check, cheap).
        try:
            import follow_cycle as fcy
            token, store = pa.get_valid_parler_token(
                "tokens-%s.json" % handle)
            n = fcy.live_following_count(handle, token, store)
            if n is not None:
                result["following"] = max(result["following"], n)
        except Exception:
            pass
    return result


def process_row(row, idx, images, do_engage, progress):
    n = int(row["#"])
    base_handle = row["Username"]
    log("=== row %s: @%s (%s) ===" % (n, base_handle, row["Display name"]))
    rec = {"row": n, "base_handle": base_handle,
           "display_name": row["Display name"],
           "leaning": row["Political leaning"], "status": "started"}
    # A token for handle checks (any live Parler token works).
    try:
        token, store = pa.get_valid_parler_token(
            os.path.join(BASE, "tokens-example.json"))
    except Exception as exc:
        rec["status"] = "failed"
        rec["error"] = "no checker token: %s" % exc
        return rec
    # 1. Handle.
    try:
        handle, changed = resolve_handle(base_handle, token, store)
    except pu.RateLimited:
        log("row %s: rate-limited on handle check; sleeping 120s" % n)
        time.sleep(120)
        try:
            handle, changed = resolve_handle(base_handle, token, store)
        except Exception as exc:
            rec["status"] = "failed"
            rec["error"] = "handle check failed after retry: %s" % exc
            return rec
    if not handle:
        rec["status"] = "failed"
        rec["error"] = changed  # error string
        return rec
    if changed:
        log("row %s: handle %s taken, using %s" % (n, base_handle, handle))
    email = "%s@%s" % (handle, SIGNUP_DOMAIN)
    slug = handle
    tokens_path = os.path.join(BASE, "tokens-%s.json" % handle)
    rec["handle"] = handle
    rec["email"] = email
    rec["slug"] = slug
    # Skip the signup if a valid token file already exists (resume).
    have_token = False
    if os.path.exists(tokens_path):
        try:
            t, s = pa.get_valid_parler_token(tokens_path)
            have_token = True
            log("row %s: token file exists, skipping signup" % n)
        except Exception:
            have_token = False
    # 2. Signup.
    if not have_token:
        ok, err = signup(email, tokens_path, timeout=300)
        if not ok:
            log("row %s: signup failed (%s); retrying once" % (n, err))
            time.sleep(30)
            ok, err = signup(email, tokens_path, timeout=300)
        if not ok:
            rec["status"] = "failed"
            rec["error"] = "signup: %s" % err
            return rec
        log("row %s: signup verified, tokens minted" % n)
    # 3. Profile.
    bio = pt.make_bio(row)
    ok, warn = set_profile(tokens_path, row["Display name"], bio)
    if not ok:
        rec["status"] = "failed"
        rec["error"] = "profile: %s" % warn
        return rec
    if warn:
        log("row %s: profile warning: %s" % (n, warn))
    rec["profile_url"] = "https://app.parler.com/%s" % handle
    log("row %s: profile set (%s)" % (n, rec["profile_url"]))
    # 4. Persona file.
    make_persona_file(row, handle, slug)
    # 5. First intro post (idempotent: skip if the account already has
    # a post, e.g. a resumed run after a crash mid-row).
    intro = pt.make_intro(row)
    post_id = None
    try:
        token, store = pa.get_valid_parler_token(tokens_path)
        status, body = pu._request(
            "GET", pu.API_BASE + "/v3/profile/%s/feed" % handle, token, store)
        if status == 200 and isinstance(body, dict) and (body.get("data") or []):
            post_id = (body["data"][0] or {}).get("ulid")
            if post_id:
                log("row %s: account already has a post, skipping intro" % n)
    except Exception as exc:
        log("row %s: feed pre-check failed (%s); posting anyway" % (n, exc))
    if not post_id:
        # Per-persona portrait image (no shared
        # generic landscapes); generated on demand, cached by handle.
        img = intro_image_for_row(row, handle)
        if not img:
            fb = fallback_images()
            img = fb[0] if fb else None
            log("row %s: per-persona image failed; using fallback" % n)
        if img:
            try:
                post_id, _ = post_intro(tokens_path, intro, img)
            except Exception as exc:
                log("row %s: intro post failed (%s)" % (n, exc))
                rec["post_error"] = str(exc)[:200]
    # Verify via the feed (authoritative) whether or not publish_parler
    # returned an id -- the publish response does not reliably carry one.
    ulid, verr = verify_post_live(tokens_path, handle, intro)
    if ulid:
        rec["post_id"] = ulid
        rec["post_url"] = "https://app.parler.com/post/%s" % ulid
        rec.pop("post_error", None)
        log("row %s: first post live %s" % (n, rec["post_url"]))
    else:
        rec["post_error"] = rec.get("post_error") or ("verify: %s" % verr)
    # 6. Wiring (shared config files -- hold the lock so parallel
    # workers cannot clobber each other's additions).
    seeds = seeds_for(row, idx)
    with config_lock():
        wire_schedule(slug)
        wire_follow_config(row, handle, slug, seeds)
        ok, err = wire_dashboard(handle, slug, row["Display name"])
    if not ok and err:
        log("row %s: dashboard wire warning: %s" % (n, err))
    rec["status"] = "created"
    # 7. Engagement round.
    if do_engage:
        try:
            eng = engage_account(slug, handle)
        except Exception as exc:
            eng = {"following": 0, "likes": 0, "comments": 0,
                   "comment_links": [], "errors": ["engage crashed: %s" % exc]}
        rec["following"] = eng["following"]
        rec["likes"] = eng["likes"]
        rec["comments"] = eng["comments"]
        rec["comment_links"] = eng["comment_links"]
        if eng["errors"]:
            rec["engage_errors"] = eng["errors"]
        log("row %s: engaged: following=%s likes=%s comments=%s" % (
            n, eng["following"], eng["likes"], eng["comments"]))
        rec["status"] = "live"
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--end", type=int, default=100)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-engage", action="store_true")
    ap.add_argument("--progress", default=None,
                    help="progress file (default: progress-100.json); "
                         "use a separate file per parallel worker")
    args = ap.parse_args(argv)
    progress_path = args.progress or PROGRESS_PATH
    rows = list(csv.DictReader(open(CSV_PATH)))
    rows = [r for r in rows if args.start <= int(r["#"]) <= args.end]
    if args.limit:
        rows = rows[:args.limit]
    progress = load_json(progress_path, {"done": {}, "failed": {}})
    done = progress.setdefault("done", {})
    failed = progress.setdefault("failed", {})
    log("create_100 start: rows %s..%s (%d rows), engage=%s" % (
        args.start, args.end, len(rows), not args.no_engage))
    # Backups (once).
    for p in (SCHEDULE_PATH, FOLLOW_CONFIG_PATH, DASHBOARD_PATH):
        if os.path.exists(p):
            backup_once(p, "backup")
    # Campaign chance 5% for all 100 slugs (single atomic edit).
    all_slugs = [r["Username"] for r in
                 csv.DictReader(open(CSV_PATH))]
    with config_lock():
        added = wire_campaigns_all(all_slugs)
    log("campaigns.json: persona_probability 0.05 set for %d slugs "
        "(%d newly added)" % (len(all_slugs), added))
    # Intro images are per-account now (no shared
    # generic landscapes); each row generates its own in process_row.
    os.makedirs(INTRO_IMG_DIR, exist_ok=True)
    for idx, row in enumerate(rows):
        n = int(row["#"])
        if str(n) in done:
            log("row %s: already done, skipping" % n)
            continue
        try:
            rec = process_row(row, idx, None, not args.no_engage,
                              progress)
        except pu.RateLimited:
            log("row %s: RATE LIMITED; sleeping 120s then continuing" % n)
            time.sleep(120)
            try:
                rec = process_row(row, idx, None, not args.no_engage,
                                  progress)
            except Exception as exc:
                rec = {"row": n, "base_handle": row["Username"],
                       "status": "failed", "error": "retry crashed: %s" % exc}
        except Exception as exc:
            import traceback
            traceback.print_exc()
            rec = {"row": n, "base_handle": row["Username"],
                   "status": "failed", "error": "crashed: %s" % exc}
        if rec.get("status") in ("created", "live"):
            done[str(n)] = rec
            failed.pop(str(n), None)
        else:
            failed[str(n)] = rec
        progress["done"] = done
        progress["failed"] = failed
        save_json_atomic(progress, progress_path)
        log("row %s: %s (done=%d failed=%d)" % (
            n, rec.get("status"), len(done), len(failed)))
        time.sleep(20)
    log("create_100 finished: done=%d failed=%d" % (len(done), len(failed)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
