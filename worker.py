"""Multi-user video worker (GitHub Actions).

Reads `queued` jobs from Supabase, builds a video for each user's chosen niche
using the SAME free pipeline (script -> voiceover -> visuals -> edit), then
uploads it to THAT user's own channel using their stored refresh token.

Env (from GitHub Secrets):
  SUPABASE_URL, SUPABASE_SERVICE_KEY   -> the DB (service key bypasses RLS to read tokens)
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET -> to mint per-user access tokens
  GEMINI_API_KEY (optional), PEXELS_API_KEY (optional)
  YT_PRIVACY (default 'private'), MAX_JOBS (default 3)
"""
import os
import sys
import glob
import time
import traceback
from datetime import datetime

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass

import requests
import config
from bot import script_gen, voiceover, visuals, editor, uploader, story

STORY_CATEGORY = "Cartoon Stories"

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
GOOGLE_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]
GOOGLE_CLIENT_SECRET = os.environ["GOOGLE_CLIENT_SECRET"]
PRIVACY = os.getenv("YT_PRIVACY", "private").strip()
MAX_JOBS = int(os.getenv("MAX_JOBS", "3"))

_H = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}


# ---------- tiny Supabase REST helpers ----------
def _db(method, path, *, headers=None, retries=3, **kw):
    """Supabase REST call with retries — a single slow response must not kill the run."""
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    last = None
    for attempt in range(retries):
        try:
            r = requests.request(method, url, headers=headers or _H, timeout=60, **kw)
            r.raise_for_status()
            return r
        except Exception as ex:
            last = ex
            print(f"[db] {method} {path} attempt {attempt + 1}/{retries} failed: {ex}")
            if attempt < retries - 1:
                time.sleep(5 * (attempt + 1))   # 5s, 10s backoff
    raise last


def sb_get(path, **params):
    return _db("GET", path, params=params).json()


def sb_patch(path, data, **params):
    h = dict(_H, **{"Content-Type": "application/json", "Prefer": "return=minimal"})
    _db("PATCH", path, headers=h, params=params, json=data)


def sb_delete(path, **params):
    h = dict(_H, **{"Prefer": "return=minimal"})
    _db("DELETE", path, headers=h, params=params)


def access_token_for(user_id: str) -> str:
    """Exchange the user's stored refresh token for a fresh access token."""
    rows = sb_get("channel_tokens", user_id=f"eq.{user_id}", select="refresh_token")
    if not rows:
        raise RuntimeError("no refresh token stored for this user (reconnect needed)")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": rows[0]["refresh_token"],
        "grant_type": "refresh_token",
    })
    if r.status_code != 200:
        body = r.text[:200]
        # Dead token (expired in Testing mode, or user revoked access): clear it so the
        # dashboard shows "Enabled: No" and the user knows to sign in again.
        if "invalid_grant" in body:
            try:
                sb_delete("channel_tokens", user_id=f"eq.{user_id}")
                sb_patch("channels", {"upload_ready": False}, user_id=f"eq.{user_id}")
            except Exception:
                pass
            raise RuntimeError("refresh token expired/revoked — user must sign in with Google again "
                               "(publish the OAuth app so tokens stop expiring after 7 days)")
        raise RuntimeError(f"token refresh failed: {body}")
    return r.json()["access_token"]


# ---------- build ----------
def _apply_language(lang: str):
    lang = (lang or "en").lower()
    config.LANG = lang
    config.VOICE = {"en": "en-US-AvaMultilingualNeural",
                    "hi": "hi-IN-SwaraNeural"}.get(lang, "en-US-AvaMultilingualNeural")


def recent_titles(user_id, limit=25):
    """The user's already-made video titles — so we never repeat a topic."""
    try:
        rows = sb_get("jobs", user_id=f"eq.{user_id}", title="not.is.null",
                      select="title", order="created_at.desc", limit=str(limit))
        return [r["title"] for r in rows if r.get("title")]
    except Exception:
        return []


def series_name(job) -> str:
    # niche name without emoji, e.g. "Extreme Places"
    raw = job.get("subcategory") or job.get("category") or "Amazing Facts"
    return "".join(c for c in raw if c.isalnum() or c in " &'-").strip() or "Amazing Facts"


def next_episode(user_id, series: str) -> int:
    """Episode no. = how many of this user's uploads already carry '<series> #'."""
    try:
        rows = sb_get("jobs", user_id=f"eq.{user_id}", status="eq.done",
                      title=f"ilike.*{series} #*", select="id", limit="5000")
        return len(rows) + 1
    except Exception:
        return 0


def _series_title(title: str, series: str, ep: int) -> str:
    # "<hook title> | Extreme Places #12 #Shorts" (fits YouTube's 100-char limit)
    core = title.replace("#Shorts", "").replace("#shorts", "").strip(" |-")
    tail = f" | {series} #{ep} #Shorts"
    return core[:100 - len(tail)].rstrip(" |-,:") + tail


def build_video(job, base, avoid_titles=None, episode=0):
    cat = job.get("category") or ""
    sub = job.get("subcategory") or ""
    topic = sub or cat or "Amazing facts"
    field = f"{cat} > {sub}".strip(" >")
    series = series_name(job)
    ctx = (f"This faceless channel's fixed niche is '{field}'. Pick ONE fresh, specific, "
           f"fascinating idea strictly within this niche; vary it so videos never repeat.")
    if episode:
        ctx += (f" This video is episode #{episode} of the channel's daily series '{series}'. "
                f"In the FINAL scene, replace the generic subscribe line with exactly this idea: "
                f"'Follow for {series} number {episode + 1} tomorrow.' Keep the title under "
                f"65 characters (a series tag gets appended).")
    if avoid_titles:
        ctx += (" Do NOT repeat or closely resemble any of these already-made videos: "
                + "; ".join(avoid_titles[:25]) + ". Choose a clearly different topic.")

    if STORY_CATEGORY in cat or (job.get("format") or "") == "story":
        return build_story(sub or "Twist Endings", base, ctx, series, episode)

    meta = script_gen.generate(topic, ctx)
    if episode:
        meta["title"] = _series_title(meta["title"], series, episode)
    # STRICT safety gate — never auto-upload clearly unsafe content, whatever the niche.
    if not script_gen.is_safe(meta):
        raise RuntimeError("script failed safety check — skipped, not uploaded")
    vis, credits = visuals.get_scene_visuals(meta["scenes"], topic, base)
    scenes = []
    for i, (sc, (vp, vk)) in enumerate(zip(meta["scenes"], vis)):
        voice = f"{base}_s{i}_voice.mp3"
        words = voiceover.make_voiceover(sc["narration"], voice)
        scenes.append({
            "narration": sc["narration"], "narration_en": sc.get("narration_en", ""),
            "voice_path": voice, "visual_path": vp, "visual_kind": vk, "words": words,
        })
    out = base + ".mp4"
    editor.build_slideshow(scenes, out)
    return out, meta, credits


def build_story(genre, base, ctx, series, episode):
    """Story mode: original cartoon story video with its own soundtrack."""
    meta = story.write_story(genre, ctx)
    if not script_gen.is_safe(meta):
        raise RuntimeError("story failed safety check — skipped, not uploaded")
    title = meta.get("title") or f"{genre} #Shorts"
    if "#short" not in title.lower():
        title = title[:88] + " #Shorts"
    meta["title"] = _series_title(title, series, episode) if episode else title[:100]
    tags = (meta.get("tags") or []) + ["shorts", "story", "cartoon", "kahani"]
    meta["tags"] = list(dict.fromkeys(t.strip() for t in tags if t.strip()))[:12]
    meta["description"] = (meta.get("description") or genre) + "\n\n#Shorts #story #cartoon"
    out = story.build(meta, base, genre)
    return out, meta, ["Images: AI-generated (Pollinations)"]


def _description(meta, credits):
    parts = [meta.get("description", ""), "", config.AI_DISCLOSURE, config.DISCLAIMER]
    if credits:
        uniq = list(dict.fromkeys(credits))
        parts += ["", "Image credits:"] + [f"- {c}" for c in uniq]
    return "\n".join(parts)


def _cleanup(base):
    for f in glob.glob(base + "*"):
        try:
            os.remove(f)
        except Exception:
            pass


def process(job):
    jid, uid = job["id"], job["user_id"]
    print(f"[worker] job {jid}: {job.get('category')} > {job.get('subcategory')} "
          f"(lang={job.get('language')})")
    sb_patch("jobs", {"status": "building"}, id=f"eq.{jid}")
    base = str(config.OUTPUT_DIR / f"job_{jid}")
    try:
        # get the user's access token FIRST -> fail fast if auth is broken (no wasted build)
        token = access_token_for(uid)
        _apply_language(job.get("language"))
        ep = next_episode(uid, series_name(job))
        video, meta, credits = build_video(job, base, avoid_titles=recent_titles(uid), episode=ep)
        url = uploader.upload_with_token(video, meta["title"], _description(meta, credits),
                                         meta["tags"], token, PRIVACY)
        sb_patch("jobs", {"status": "done", "video_url": url, "title": meta["title"]}, id=f"eq.{jid}")
        print(f"[worker] job {jid} DONE -> {url}")
        return True
    except Exception as ex:
        traceback.print_exc()
        print(f"[worker] job {jid} FAILED: {ex}")
        sb_patch("jobs", {"status": "error", "error": str(ex)[:500]}, id=f"eq.{jid}")
        return False
    finally:
        _cleanup(base)


def main():
    jobs = sb_get("jobs", status="eq.queued", order="created_at.asc", limit=str(MAX_JOBS))
    if not jobs:
        print("[worker] no queued jobs — nothing to upload. "
              "(Check: users have a content field, auto_daily on, and auto-upload enabled.)")
        return
    print(f"[worker] {len(jobs)} job(s) to process at {datetime.now():%Y-%m-%d %H:%M}")
    failed = 0
    for job in jobs:
        if not process(job):
            failed += 1
    ok = len(jobs) - failed
    print(f"[worker] done. {ok} uploaded, {failed} failed.")
    if failed:
        # surface failures as a RED workflow run instead of a silent green one
        sys.exit(1)


if __name__ == "__main__":
    main()
