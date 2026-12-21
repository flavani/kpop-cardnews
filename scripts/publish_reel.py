"""Roundup reel: string the posts from the latest publishing batch into one 9:16 video and post it as a Reel.

Runs right after the hourly publish job has posted its batch (up to 4 posts, one per hour). It
  1. collects every post published since the previous reel (needs >= 2; at most 8 shown,
     highest hook first),
  2. orders them so the most eye-catching story leads (post.json `hook` 1-10 set by the editor,
     otherwise a category heuristic),
  3. renders templates/reel.py to an MP4,
  4. waits for the usual publishing gap (min_publish_interval_minutes) and honours the pause,
     the action-block cooldown, the publishing quota and the duplicate check, like publish.py,
  5. attaches music through Instagram's Audio API: the song named in the lead story
     (post.json `song`, or a quoted title in a music headline) by the lead artist, else another
     song by that artist; if Instagram's catalog has neither, the next story's artist is tried,
  6. uploads the video (resumable upload, no public URL needed) and publishes it.

usage:
  python scripts/publish_reel.py                 # normal run (Actions, after publish)
  python scripts/publish_reel.py --test [dirs]   # render + audio search + upload, NO publish;
                                                 # writes data/reel_test_result.json
  python scripts/publish_reel.py --local dirs    # render only, no Instagram calls
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from common import (DATA, KST, POSTED, ROOT, iso, now_utc, parse_iso, queue_posts,  # noqa: E402
                    raw_url, save_json, settings)
from publish import (IG, blocked_until, find_on_instagram, is_block_error, posted_index,  # noqa: E402
                     set_block)

sys.path.insert(0, str(ROOT / "templates"))
import reel  # noqa: E402

REELS = ROOT / "reels"
FIRST_LOOKBACK_HOURS = 24
MAX_STORIES = 8          # more than this since the last reel: the highest-hook ones lead the reel
MAX_WAIT_MIN = 80

CATEGORY_HOOK = {"COMEBACK": 8, "MV": 8, "RELEASE": 7, "TEASER": 7, "DEBUT": 7, "CHART": 7, "AWARD": 7,
                 "MUSIC SHOW": 6, "TOUR": 6, "CONCERT": 6, "OFFICIAL": 6, "FANMEETING": 5, "AD": 5,
                 "TV": 5, "MAGAZINE": 4, "NEWS": 5}
MUSIC_CATEGORIES = {"COMEBACK", "MV", "RELEASE", "TEASER", "DEBUT", "CHART", "AWARD", "MUSIC SHOW"}


# ---------- batch ----------

def find_post_dir(pid):
    for base in [POSTED] + [ROOT / "queue"]:
        for d in base.glob(f"**/{pid}"):
            if (d / "post.json").exists():
                return d
    return None


def latest_batch():
    """Every post published after the previous reel (that no reel has covered yet)."""
    rows = posted_index()
    covered, last_reel = set(), ""
    for r in rows:
        if r.get("kind") == "reel":
            covered.update(r.get("covers") or [])
            last_reel = max(last_reel, r.get("published_at") or "")
    if not last_reel:   # no reel yet: only look back a day
        last_reel = iso(now_utc() - timedelta(hours=FIRST_LOOKBACK_HOURS))
    ids = [r["id"] for r in rows
           if r.get("kind") != "reel" and r.get("id") not in covered and r.get("published_at")
           and r["published_at"] > last_reel]
    return [d for d in (find_post_dir(i) for i in ids) if d]


def load(d, handle):
    post = json.loads((d / "post.json").read_text(encoding="utf-8"))
    created = parse_iso(post["created_at"]) if post.get("created_at") else datetime.now(KST)
    post["date"] = created.astimezone(KST).strftime("%b %d, %Y").upper()
    post["handle"] = handle
    photo = d / "photo.jpg"
    post["photo"] = photo.resolve().as_uri() if photo.exists() else None
    return post


def hook(post):
    try:
        return float(post["hook"])
    except (KeyError, TypeError, ValueError):
        return CATEGORY_HOOK.get(post.get("category", ""), 5)


def order(posts):
    """Lead with the most eye-catching story; ties keep publishing order."""
    return sorted(posts, key=lambda p: -hook(p))


# ---------- music ----------

def norm(s):
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def artist_matches(artist, display_artist):
    """Exact artist match on normalized names, or one of the credited artists
    ("IU, SUGA" / "IU feat. X") — never a substring ('IU' must not match 'Global Genius')."""
    na = norm(artist)
    if not na or not display_artist:
        return False
    parts = re.split(r",|&|\band\b|\bfeat\.?|\bft\.?|\bx\b|\bwith\b|\(|\)", display_artist, flags=re.I)
    return any(norm(p) == na for p in parts + [display_artist])


def song_hint(post):
    """(title or None, artist) the reel music should come from."""
    if "song" in post and not post["song"]:      # editor said: no song for this story
        return None, ""
    s = post.get("song") or {}
    artist = s.get("artist") or post.get("artist") or post.get("group") or ""
    title = s.get("title")
    if not title and post.get("category") in MUSIC_CATEGORIES:
        m = re.search(r"'([^']{2,40})'", post.get("headline", ""))
        title = m.group(1) if m else None
    return title, artist


def search_audio(ig, uid, query):
    data = ig.call("GET", "ig_audio", audio_type="music", user_id=uid, search_query=query)
    if isinstance(data, list):
        return data
    return data.get("audio") or data.get("data") or []


def pick_music(ig, uid, posts, log):
    for rank, post in enumerate(posts):
        title, artist = song_hint(post)
        na = norm(artist)
        if len(na) < 2:
            continue
        queries = ([f"{artist} {title}"] if title else []) + [artist]
        same_artist = []
        for q in queries:
            try:
                res = search_audio(ig, uid, q)
            except Exception as ex:
                log.append({"query": q, "error": str(ex)[:300]})
                continue
            log.append({"query": q, "results": [{k: a.get(k) for k in ("audio_id", "title", "display_artist")}
                                                for a in res[:5]]})
            for a in res:
                if not artist_matches(artist, a.get("display_artist")):
                    continue
                if title and norm(title) and norm(title) in norm(a.get("title")):
                    return a, post, "named song" if rank == 0 else f"named song of story {rank + 1}"
                same_artist.append(a)
            if same_artist:
                break
        if same_artist:
            return same_artist[0], post, "artist's song" if rank == 0 else f"artist's song of story {rank + 1}"
    return None, None, "no matching music in Instagram's catalog"


# 2026-12-21: one track ("Good Time") had ended up on 191 of 258 reels. Widen the pool:
# search several moods each time, skip tracks used on recent reels, pick at random.
# Queries checked against the catalog on 2026-12-21 (reel-test probe); "happy", "summer", "fun",
# "boy band" etc. returned birthday songs, carols and folk jigs, "electropop" returned nothing.
FALLBACK_QUERIES = ["upbeat pop", "dance pop", "kpop", "k-pop dance", "energetic", "future bass",
                    "groovy", "hype", "confident", "feel good", "catchy", "party"]
FALLBACK_SKIP_TITLE = re.compile(r"christmas|xmas|carol|birthday|mariachi|halloween|ghoul|lullaby|"
                                 r"jig|acapella|piano|loop|reels sound|캐롤|크리스마스", re.I)
FALLBACK_QUERIES_PER_PICK = 4
FALLBACK_AVOID_RECENT = 30          # reels


def recent_music_ids(n=FALLBACK_AVOID_RECENT):
    """audio_ids attached to the n most recently published reels (newest first)."""
    rows = []
    for f in POSTED.glob("*/*/post.json"):
        try:
            p = json.loads(f.read_text())
        except Exception:
            continue
        m = p.get("music") or {}
        if m.get("audio_id") and p.get("published_at"):
            rows.append((p["published_at"], str(m["audio_id"])))
    rows.sort(reverse=True)
    return [a for _, a in rows[:n]]


def fallback_music(ig, uid, log, queries=None, rng=None):
    """Instagram's API catalog (business accounts) has no K-pop label tracks; use an upbeat
    track from it, rotating so the same track doesn't repeat across reels."""
    import random
    rng = rng or random.Random()
    queries = list(queries or FALLBACK_QUERIES)
    rng.shuffle(queries)
    pool = {}
    for n, q in enumerate(queries):
        if n >= FALLBACK_QUERIES_PER_PICK and pool:      # enough searched; keep going only if empty
            break
        try:
            res = search_audio(ig, uid, q)
        except Exception as ex:
            log.append({"query": q, "fallback": True, "error": str(ex)[:300]})
            continue
        log.append({"query": q, "fallback": True,
                    "results": [{k: a.get(k) for k in ("audio_id", "title", "display_artist")} for a in res[:8]]})
        for a in res:
            if (a.get("audio_id") and (a.get("duration_in_ms") or 0) >= 25000
                    and not FALLBACK_SKIP_TITLE.search(f"{a.get('title')} {a.get('display_artist')}")):
                pool.setdefault(str(a["audio_id"]), a)
    if not pool:
        return None
    recent = recent_music_ids()
    fresh = [a for i, a in pool.items() if i not in recent]
    if fresh:
        return rng.choice(fresh)
    # everything was used lately: take the one used longest ago
    return max(pool.values(), key=lambda a: recent.index(str(a["audio_id"])))


# ---------- caption ----------

def caption_for(posts, handle):
    when = datetime.now(KST)
    nums = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣"]
    lines = [f"📰 K-pop roundup · {when.strftime('%b %d').upper()} — {posts[0]['headline']}", ""]
    lines += [f"{nums[i]} {p['headline']}" for i, p in enumerate(posts)]
    lines += ["", "Full story on each in our latest posts 👆 Follow for K-pop news straight from Korean sources."]
    tags, seen = [], set()
    for p in posts:
        t = "#" + re.sub(r"[^0-9A-Za-z가-힣]", "", p.get("group", ""))
        if len(t) > 1 and t.lower() not in seen:
            seen.add(t.lower()); tags.append(t)
    tags += ["#kpop", "#kpopnews", "#kpoproundup"]
    return "\n".join(lines + ["", " ".join(tags[:10])])[:2200]


# ---------- instagram ----------

def wait_video(ig, cid, minutes=10):
    end = time.time() + minutes * 60
    while time.time() < end:
        s = ig.call("GET", cid, fields="status_code,status")
        if s.get("status_code") == "FINISHED":
            return
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"video container {cid}: {s}")
        time.sleep(10)
    raise RuntimeError(f"video container {cid} not ready after {minutes} min")


MEDIA_BRANCH = "reel-media"


def host_video(video, name, extra=None):
    """Put the MP4 on a public URL: a one-file orphan commit force-pushed to the `reel-media`
    branch (main never carries videos; each push replaces the previous one). Instagram's Audio
    API documents music attachment with `video_url`; the resumable upload accepted
    audio_configuration but published the reels without music (2026-11-23)."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return None
    git = lambda *a, **kw: subprocess.run(["git", *a], cwd=ROOT, check=True, capture_output=True,
                                          text=True, **kw).stdout.strip()
    files = {name: video, **(extra or {})}
    entries = "".join(f"100644 blob {git('hash-object', '-w', str(path))}\t{fname}\n"
                      for fname, path in sorted(files.items()))
    tree = git("mktree", input=entries)
    commit = git("-c", "user.name=cardnews-bot", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit-tree", tree, "-m", f"reel video {name}")
    git("push", "-q", "-f", "origin", f"{commit}:refs/heads/{MEDIA_BRANCH}")
    url = raw_url(name, ref=MEDIA_BRANCH)
    for _ in range(12):   # wait until the raw CDN serves it
        try:
            if requests.head(url, timeout=20, allow_redirects=True).status_code == 200:
                break
        except requests.RequestException:
            pass
        time.sleep(5)
    return url, {fname: raw_url(fname, ref=MEDIA_BRANCH) for fname in (extra or {})}


def create_and_upload(ig, uid, video, caption, audio_id, ai_label, thumb_ms, video_url=None, cover_url=None):
    params = dict(media_type="REELS", caption=caption, share_to_feed="true")
    if cover_url:
        params["cover_url"] = cover_url          # custom thumbnail (headline card)
    else:
        params["thumb_offset"] = str(thumb_ms)
    if ai_label:
        params["is_ai_generated"] = "true"
    if audio_id:
        params["audio_configuration"] = json.dumps({"audio_id": str(audio_id), "audio_volume": 100,
                                                    "video_volume": 1})
    if video_url:
        params["video_url"] = video_url
        cid = ig.call("POST", f"{uid}/media", **params)["id"]
    else:
        c = ig.call("POST", f"{uid}/media", upload_type="resumable", **params)
        cid = c["id"]
        uri = c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{cid}"
        data = Path(video).read_bytes()
        r = requests.post(uri, data=data, timeout=300, headers={
            "Authorization": f"OAuth {ig.token}", "offset": "0", "file_size": str(len(data))})
        if r.status_code >= 400:
            raise RuntimeError(f"video upload failed {r.status_code}: {r.text[:300]}")
    wait_video(ig, cid)
    return cid


def make_container(ig, uid, video, caption, audio, ai_label, n, log):
    """Returns (container id, audio used or None, how the video was sent)."""
    thumb = int((reel.STORY * 0.6) * 1000)          # lead story with its headline fully in
    audio_id = audio and audio["audio_id"]
    base = Path(video).parent.name
    cover = Path(video).with_suffix(".jpg")
    cover_url = None
    try:
        hosted = host_video(video, base + ".mp4", {base + ".jpg": cover} if cover.exists() else None)
        url, extra = hosted if hosted else (None, {})
        cover_url = extra.get(base + ".jpg")
    except Exception as ex:
        url = None
        log.append({"host_video_error": str(ex)[:300]})
    if url:
        try:
            return create_and_upload(ig, uid, video, caption, audio_id, ai_label, thumb, url, cover_url), audio, "video_url"
        except Exception as ex:
            if is_block_error(str(ex)):
                raise
            log.append({"video_url_error": str(ex)[:300]})
            print(f"[warn] video_url container failed ({ex}); falling back to direct upload", file=sys.stderr)
    try:
        return create_and_upload(ig, uid, video, caption, audio_id, ai_label, thumb), audio, "resumable"
    except Exception as ex:
        if not audio or is_block_error(str(ex)):
            raise
        log.append({"music_attach_error": str(ex)[:300]})
        print(f"[warn] container with music failed ({ex}); retrying without music", file=sys.stderr)
        return create_and_upload(ig, uid, video, caption, None, ai_label, thumb), None, "resumable"


# ---------- main ----------

def wait_for_gap(cfg):
    gap = cfg.get("min_publish_interval_minutes", 0)
    last = max((r.get("published_at") or "" for r in posted_index()), default="")
    if not gap or not last:
        return True
    wait = gap * 60 - (now_utc() - parse_iso(last)).total_seconds()
    if wait > MAX_WAIT_MIN * 60:
        print(f"next slot is {wait / 60:.0f} min away; skipping this reel")
        return False
    if wait > 0:
        print(f"waiting {wait / 60:.0f} min for the publishing gap")
        time.sleep(wait)
    return True


def gate(cfg):
    paused = cfg.get("publish_paused_until")
    if paused and parse_iso(paused) > now_utc():
        print(f"publishing paused until {paused}; no reel")
        return False
    until = blocked_until()
    if until:
        print(f"publishing blocked until {until}; no reel")
        return False
    return True


def main():
    args = sys.argv[1:]
    mode = args[0] if args and args[0].startswith("--") else "--run"
    dirs = [Path(a).resolve() for a in args[1:]] if mode != "--run" else []
    cfg = settings()
    handle = cfg.get("handle", "@kpop.quokka")

    if mode == "--run":
        if not cfg.get("roundup_reel", True):
            print("roundup reels are off (every card is published as its own reel)")
            return
        if not gate(cfg):
            return
        dirs = latest_batch()
    elif not dirs:   # --test without dirs: newest rendered queue posts
        dirs = [d for d, p in queue_posts() if p.get("rendered") and (d / "photo.jpg").exists()][-MAX_STORIES:]
    if len(dirs) < 2:
        print(f"only {len(dirs)} post(s) since the last reel; no reel")
        return

    posts = order([load(d, handle) for d in dirs])[:MAX_STORIES]
    reel_id = datetime.now(KST).strftime("%Y%m%d-%H%M") + "-roundup"
    out_dir = REELS / reel_id
    out_dir.mkdir(parents=True, exist_ok=True)
    video = reel.render(posts, handle, out_dir / "reel.mp4")
    print(f"rendered {video} ({reel.duration(len(posts)):.1f}s): " + " | ".join(p["id"] for p in posts))
    if mode == "--local":
        return

    token = os.environ.get("IG_ACCESS_TOKEN")
    if not token:
        print("[dry-run] IG_ACCESS_TOKEN not set; rendered only")
        return
    ig = IG(token, cfg.get("graph_version", ""))
    uid = os.environ.get("IG_USER_ID") or cfg.get("ig_user_id")
    caption = caption_for(posts, handle)
    log = []
    audio, lead, why = pick_music(ig, uid, posts, log)
    if not audio and cfg.get("reel_fallback_music", True):
        audio = fallback_music(ig, uid, log)
        if audio:
            why = "artist not in Instagram's API catalog; upbeat catalog track instead"
    music = {k: audio.get(k) for k in ("audio_id", "title", "display_artist")} if audio else None
    print(f"music: {music} ({why})")
    meta = {"id": reel_id, "covers": [p["id"] for p in posts], "order_hooks": [hook(p) for p in posts],
            "music": music, "music_reason": why, "music_search": log, "caption": caption}

    if mode == "--test":
        probes = []
        req = json.loads((DATA / "reel_test_request.json").read_text())
        for q in req.get("probe_queries") or (None, "christmas"):
            try:
                kw = dict(audio_type="music", user_id=uid)
                if q:
                    kw["search_query"] = q
                res = search_audio(ig, uid, q) if q else ig.call("GET", "ig_audio", **kw).get("audio", [])
                probes.append({"query": q, "hits": [f"{a.get('display_artist')} - {a.get('title')}" for a in res[:6]]})
            except Exception as ex:
                probes.append({"query": q, "error": str(ex)[:300]})
        meta["audio_probes"] = probes
        if req.get("probe_only"):
            save_json(DATA / "reel_test_result.json", meta); print(json.dumps(probes, ensure_ascii=False)[:3000]); return
        try:
            cid, used, how = make_container(ig, uid, video, caption, audio, cfg.get("ai_label", True), len(posts), log)
            meta.update(test_container=cid, test_status="FINISHED (not published)", music_attached=bool(used),
                        video_sent_as=how)
        except Exception as ex:
            meta.update(test_error=str(ex)[:500])
        meta["tested_at"] = iso(now_utc())
        save_json(DATA / "reel_test_result.json", meta)
        print(json.dumps(meta, ensure_ascii=False, indent=1)[:3000])
        return

    if not wait_for_gap(cfg) or not gate(cfg):
        save_json(out_dir / "reel.json", {**meta, "status": "skipped"})
        return
    try:
        lim = ig.call("GET", f"{uid}/content_publishing_limit", fields="quota_usage,config")
        row = (lim.get("data") or [{}])[0]
        total = (row.get("config") or {}).get("quota_total")
        if total and row.get("quota_usage", 0) >= total:
            print(f"publishing limit reached ({row['quota_usage']}/{total}); no reel")
            return
    except Exception as ex:
        print(f"[warn] limit check failed: {ex}", file=sys.stderr)

    probe = {"caption": caption}
    try:
        found = find_on_instagram(ig, uid, probe)
    except Exception:
        found = None
    if not found:
        try:
            cid, used, how = make_container(ig, uid, video, caption, audio, cfg.get("ai_label", True), len(posts), log)
            meta.update(music_attached=bool(used), video_sent_as=how)
            media_id = ig.call("POST", f"{uid}/media_publish", creation_id=cid)["id"]
            try:
                link = ig.call("GET", media_id, fields="permalink").get("permalink")
            except Exception:
                link = None
            found = (media_id, link)
        except Exception as ex:
            msg = str(ex)
            print(f"[error] reel failed: {msg}", file=sys.stderr)
            time.sleep(20)
            try:
                found = find_on_instagram(ig, uid, probe)
            except Exception:
                found = None
            if not found:
                if is_block_error(msg):
                    print(f"Instagram action block: cooldown until {set_block(msg)}", file=sys.stderr)
                save_json(out_dir / "reel.json", {**meta, "status": "failed", "error": msg[:500]})
                sys.exit(1)

    media_id, link = found
    meta.update(status="published", media_id=media_id, permalink=link, published_at=iso(now_utc()))
    save_json(out_dir / "reel.json", meta)
    with (POSTED / "index.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": reel_id, "kind": "reel", "news_key": reel_id, "covers": meta["covers"],
                            "headline": f"Roundup: {posts[0]['headline']}", "music": music,
                            "published_at": meta["published_at"], "permalink": link}, ensure_ascii=False) + "\n")
    print(f"published reel {reel_id}: {link}")


if __name__ == "__main__":
    main()
