"""
ytmusic-stream-server — tiny FastAPI service that bridges Jellyfin Music
Discovery to YouTube Music for on-demand audio streaming.

Endpoints:
  GET /health              -> {ok:true}
  GET /search?artist=&title=
                           -> {videoId, title, artist, durationSeconds, thumbnail}
  GET /stream?artist=&title=
                           -> 302 redirect to a direct audio URL (or 502 on failure)
  GET /stream/by-video/{videoId}
                           -> 302 redirect to a direct audio URL for that video
  GET /radio?videoId= | ?artist=&title= | ?artist=
                           -> {seed, count, tracks:[{videoId,title,artist,album,durationSeconds,thumbnail}]}

Notes:
  - YouTube audio URLs are signed and short-lived (~6 hours), but the redirect
    is ad-hoc so each play resolves a fresh URL.
  - We prefer YouTube Music search results because they're audio-first.
"""

from __future__ import annotations
import asyncio
import logging
import os
import time
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, JSONResponse, StreamingResponse, Response
from ytmusicapi import YTMusic
import ytmusicapi.mixins.watch as _yt_watch

# ytmusicapi 1.8.2's get_watch_playlist dies with KeyError('endpoint') when a
# song's "Related"/"Lyrics" tab has no browse endpoint (most songs now), before
# returning any tracks. /radio doesn't use those ids, so treat missing as None.
# ponytail: monkeypatch pinned to 1.8.2; drop it when ytmusicapi is upgraded.
_orig_tab_browse_id = _yt_watch.get_tab_browse_id
def _tab_browse_id_or_none(renderer, tab_id):
    try:
        return _orig_tab_browse_id(renderer, tab_id)
    except (KeyError, IndexError):
        return None
_yt_watch.get_tab_browse_id = _tab_browse_id_or_none
import httpx
import yt_dlp

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ytmusic-stream-server")

app = FastAPI(title="ytmusic-stream-server", version="0.1.0")

# A single shared YTMusic client — instantiation is non-trivial.
_yt: Optional[YTMusic] = None
def yt() -> YTMusic:
    global _yt
    if _yt is None:
        _yt = YTMusic()
    return _yt

# yt-dlp config — pull the best audio-only stream URL, no download.
# Leaving player_client at default lets yt-dlp pick whichever YT client surface
# exposes audio-only formats. The CLI default works; explicit overrides hide
# audio-only formats on some client surfaces.
# Prefer m4a (AAC) over webm (Opus) — Safari/iOS only reliably plays m4a/aac.
# Other browsers (Chrome/Firefox) support both, so this preference order works
# universally. Final fallback to "best" handles videos with weird format sets.
YDL_OPTS = {
    "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "noplaylist": True,
}

# Video selector — prefer high-quality H.264 DASH up to 1080p. yt-dlp
# returns two URLs (video + audio) for DASH; we mux them with ffmpeg
# `-c copy` (no re-encode, just container repack) to a single MP4 that
# serves seekably from disk.
#
# Format priority:
#   bestvideo[h264, <=1080] + bestaudio[aac]   — DASH 1080p, our target
#   22                                          — legacy 720p progressive (rare)
#   18                                          — 360p progressive fallback
#
# We ALWAYS pick avc1/H.264 over VP9 because iOS Safari refuses VP9 and
# our muxer-copy can't transcode codecs without burning Pi CPU.
YDL_VIDEO_OPTS = {
    "format": (
        "bestvideo[height<=1080][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        "bestvideo[height<=720][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        "22/18/best[ext=mp4]"
    ),
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "noplaylist": True,
}

# YouTube login (Netscape cookies.txt) so age-restricted tracks resolve. yt-dlp writes
# rotated cookies back into this file, so the directory is mounted read-write.
# Read at startup: restart the container after adding or replacing it.
# Audio tries YDL_OPTS first: no cookies, no JS runtime (~1s). Only if that fails
# (age-restricted, or YouTube changes) does it use YDL_OPTS_FULL: cookies + deno
# challenge solving (~4.5s).
COOKIES = "/app/cookies/cookies.txt"
YDL_OPTS_FULL = dict(YDL_OPTS)
YDL_OPTS["js_runtimes"] = {}
if os.path.isfile(COOKIES):
    YDL_OPTS_FULL["cookiefile"] = YDL_VIDEO_OPTS["cookiefile"] = COOKIES

# In-memory caches below are {key: (expires_at, value)}, written only through _put,
# which evicts expired entries and caps the size, so none of them grow forever.
# ponytail: O(n) sweep per insert, fine at CACHE_CAP; switch to a heap if it ever grows a lot.
CACHE_CAP = 2000

def _put(cache: dict, key, value, expires_at: float) -> None:
    now = time.time()
    cache.pop(key, None)              # re-insert at the end = most recently used
    cache[key] = (expires_at, value)
    for k in [k for k, (exp, _) in cache.items() if exp <= now]:
        del cache[k]
    while len(cache) > CACHE_CAP:     # dicts keep insertion order: oldest first
        del cache[next(iter(cache))]

def _get(cache: dict, key, min_left: float = 0):
    hit = cache.get(key)
    return hit[1] if hit and hit[0] > time.time() + min_left else None

_url_cache: dict[str, tuple[float, str]] = {}      # videoId -> signed audio URL, until it expires
# videoIds YouTube refused with "Sign in to confirm..." (age gate): skip them for an
# hour so every play doesn't burn a ~5s yt-dlp call before falling back.
_signin_fail: dict[str, tuple[float, bool]] = {}
# (artist, title) -> best_match result. Saves the YT Music search (~0.4s) that every
# HEAD and GET would otherwise repeat; 7 days so removed/replaced uploads get re-searched.
_match_cache: dict[tuple[str, str], tuple[float, dict]] = {}
MATCH_TTL = 7 * 86400
# Note: video URLs aren't cached in-memory anymore — we cache the muxed
# MP4 file on disk instead, which gives both URL persistence and fast
# subsequent plays in one mechanism.

def _expire_from_yt_url(url: str) -> Optional[int]:
    """YouTube embeds an `expire=<unix>` query param in signed audio URLs."""
    import urllib.parse as up
    try:
        q = up.urlparse(url).query
        for kv in q.split("&"):
            if kv.startswith("expire="):
                return int(kv.split("=", 1)[1])
    except Exception:
        pass
    return None


def get_audio_url(video_id: str, force: bool = False) -> Optional[str]:
    """Resolve a YouTube videoId to a direct audio stream URL via yt-dlp."""
    now = time.time()
    if not force:
        # Cache hit only if the URL still has a comfortable lifetime.
        # YouTube signed URLs are ~6h but they can be invalidated earlier; we
        # honor the embedded expire and pad 5 minutes for clock skew.
        cached = _get(_url_cache, video_id, min_left=300)
        if cached:
            return cached
        if _get(_signin_fail, video_id):
            return None
    url = f"https://music.youtube.com/watch?v={video_id}"
    ex = None
    for opts in (YDL_OPTS, YDL_OPTS_FULL):   # fast first, full only on failure
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            audio_url = info.get("url") if info else None
            if not audio_url and info and info.get("requested_formats"):
                audio_url = info["requested_formats"][0].get("url")
            if audio_url:
                expire = _expire_from_yt_url(audio_url) or (int(now) + 60 * 30)
                _put(_url_cache, video_id, audio_url, expire)
                return audio_url
        except Exception as e:
            ex = e
    log.warning("yt-dlp failed for %s: %s", video_id, ex)
    # judged on the FULL (cookies) attempt's error:
    # logged out (no/expired cookies): "Sign in to confirm your age"
    # logged in but account not age-verified: "Sorry, this content is age-restricted"
    if ex and ("Sign in to confirm" in str(ex) or "age-restricted" in str(ex)):
        _put(_signin_fail, video_id, True, now + 3600)
        log.warning("AGE-RESTRICTED %s: %s", video_id,
                    "no cookies.txt mounted" if "cookiefile" not in YDL_OPTS_FULL
                    else "account in cookies.txt is not age-verified" if "age-restricted" in str(ex)
                    else "YouTube cookies have EXPIRED, re-export cookies.txt")
    return None


def get_video_urls(video_id: str) -> Optional[tuple[str, Optional[str]]]:
    """Resolve a YouTube videoId to (video_url, audio_url_or_None) via
    yt-dlp. For DASH formats (the 720p+ path) we get two URLs and mux
    them server-side. For progressive formats (the 22/18 fallback) only
    the video URL is set — it already contains audio."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        with yt_dlp.YoutubeDL(YDL_VIDEO_OPTS) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info:
            return None
        # DASH path: yt-dlp picked separate streams.
        rf = info.get("requested_formats")
        if rf and len(rf) >= 2:
            v_url = rf[0].get("url")
            a_url = rf[1].get("url")
            if v_url and a_url:
                return (v_url, a_url)
        # Progressive single-URL path.
        single = info.get("url")
        if single:
            return (single, None)
        return None
    except Exception as ex:
        log.warning("yt-dlp video failed for %s: %s", video_id, ex)
        return None


def find_artist_videos(artist: str, limit: int = 20) -> list:
    """
    Search YouTube Music for music videos by an artist. Returns a list of
    {videoId, title, artist, thumbnail, durationSeconds} dicts, scored to
    prefer official music videos (artist name match, "Official" in title).
    """
    if not artist:
        return []
    try:
        results = yt().search(artist, filter="videos", limit=max(limit * 3, 30))
    except Exception as ex:
        log.warning("ytmusicapi videos search failed: %s", ex)
        return []
    if not results:
        return []

    artist_l = artist.lower()

    def score(r: dict) -> int:
        s = 0
        rt = (r.get("title") or "").lower()
        # Boost the things that look like real official MVs over random
        # uploads / lyric videos / cover bands.
        if "official" in rt: s += 30
        if any(k in rt for k in ("music video", "official video", "official mv")): s += 20
        if "lyric" in rt: s -= 10
        if any(k in rt for k in ("cover", "remake", "tribute", "karaoke")): s -= 30
        for a in r.get("artists") or []:
            an = (a.get("name") or "").lower()
            if an == artist_l: s += 50
            elif artist_l and artist_l in an: s += 20
        return s

    results.sort(key=score, reverse=True)
    out = []
    for r in results[:limit]:
        vid = r.get("videoId")
        if not vid:
            continue
        out.append({
            "videoId": vid,
            "title": r.get("title"),
            "artist": ", ".join(a.get("name") for a in (r.get("artists") or []) if a.get("name")) or artist,
            "thumbnail": _normalize_thumbnail(r),
            "durationSeconds": r.get("duration_seconds"),
        })
    return out


def best_match(artist: str, title: str) -> Optional[dict]:
    """_search_best_match, cached for MATCH_TTL. Misses (None) aren't cached, so a
    failed or empty search is retried next time. Returns a copy: callers edit it."""
    key = (artist.strip().lower(), title.strip().lower())
    hit = _get(_match_cache, key)
    if hit is None:
        hit = _search_best_match(artist, title)
        if hit is None:
            return None
        _put(_match_cache, key, hit, time.time() + MATCH_TTL)
    return dict(hit)


def _search_best_match(artist: str, title: str) -> Optional[dict]:
    """Search YT Music for `artist - title` and pick the best song result."""
    if not title:
        return None
    query = f"{artist} {title}".strip() if artist else title
    try:
        results = yt().search(query, filter="songs", limit=8)
    except Exception as ex:
        log.warning("ytmusicapi search failed: %s", ex)
        return None
    if not results:
        return None

    title_l = title.lower()
    artist_l = (artist or "").lower()

    def score(r: dict) -> int:
        s = 0
        rt = (r.get("title") or "").lower()
        if rt == title_l: s += 50
        if title_l in rt: s += 20
        for a in r.get("artists") or []:
            an = (a.get("name") or "").lower()
            if artist_l and an == artist_l: s += 40
            elif artist_l and artist_l in an: s += 15
        return s

    def same_song(r: dict) -> bool:
        rt = (r.get("title") or "").lower()
        names = [(a.get("name") or "").lower() for a in r.get("artists") or []]
        if not artist_l:
            return rt == title_l
        return title_l in rt and any(artist_l in n or n in artist_l for n in names if n)

    results.sort(key=score, reverse=True)
    top = results[0]
    return {
        "videoId": top.get("videoId"),
        # other uploads of the same song (clean edit, re-upload), tried if the top
        # one can't be streamed (age-restricted without cookies)
        "alternates": [r["videoId"] for r in results[1:] if r.get("videoId") and same_song(r)],
        "title": top.get("title"),
        "artist": ", ".join(a.get("name") for a in (top.get("artists") or []) if a.get("name")),
        "durationSeconds": top.get("duration_seconds"),
        "thumbnail": (top.get("thumbnails") or [{}])[-1].get("url"),
    }


# =====================================================================
# /radio — YouTube Music's "song radio" (the watch playlist with radio=True)
# for a seed track. Used by the Jellyfin plugin to back Instant Mix with
# real recommendations. Seed by videoId, by artist+title, or by artist alone
# (that artist's top song).
# =====================================================================
@app.get("/radio")
def radio(videoId: str = Query(""), artist: str = Query(""), title: str = Query(""),
          limit: int = Query(50, ge=1, le=100)):
    vid = videoId
    try:
        if not vid and title:
            vid = (best_match(artist, title) or {}).get("videoId")
        if not vid and artist:
            vid = next((r.get("videoId") for r in yt().search(artist, filter="songs", limit=3) if r.get("videoId")), None)
        if not vid:
            raise HTTPException(status_code=404, detail="no seed track")
        wp = yt().get_watch_playlist(videoId=vid, radio=True, limit=limit)
    except HTTPException:
        raise
    except Exception as ex:
        log.warning("radio for %s failed: %s", vid or f"{artist} - {title}", ex)
        raise HTTPException(status_code=502, detail="ytmusicapi radio failed")

    def secs(length):  # "3:45" / "1:02:03" -> seconds
        try:
            n = 0
            for part in (length or "").split(":"):
                n = n * 60 + int(part)
            return n or None
        except ValueError:
            return None

    tracks = [{
        "videoId": t["videoId"],
        "title": t.get("title"),
        "artist": ", ".join(a.get("name") for a in (t.get("artists") or []) if a.get("name")),
        "album": (t.get("album") or {}).get("name"),
        "durationSeconds": secs(t.get("length")),
        "thumbnail": ((t.get("thumbnail") or [{}])[-1] or {}).get("url"),
    } for t in wp.get("tracks") or [] if t.get("videoId")]
    return {"seed": vid, "count": len(tracks), "tracks": tracks}


# /search/songs — plain YT Music song search, several results. The plugin adds
# these to Jellyfin search next to Deezer/iTunes: YT Music matches across
# scripts ("endspiel" finds Эндшпиль), which Deezer does not.
@app.get("/search/songs")
def search_songs(q: str = Query(..., min_length=1), limit: int = Query(8, ge=1, le=25)):
    try:
        results = yt().search(q, filter="songs", limit=limit)
    except Exception as ex:
        log.warning("ytmusicapi song search failed for %r: %s", q, ex)
        raise HTTPException(status_code=502, detail="ytmusicapi search failed")
    return {"songs": [{
        "videoId": r["videoId"],
        "title": r.get("title"),
        "artist": ", ".join(a.get("name") for a in (r.get("artists") or []) if a.get("name")),
        "album": (r.get("album") or {}).get("name"),
        "durationSeconds": r.get("duration_seconds"),
        "thumbnail": (r.get("thumbnails") or [{}])[-1].get("url"),
    } for r in results[:limit] if r.get("videoId")]}


@app.get("/health")
def health():
    return {"ok": True, "service": "ytmusic-stream-server", "version": "0.1.0"}


@app.get("/search")
def search(artist: str = Query(""), title: str = Query(...)):
    match = best_match(artist, title)
    if not match or not match.get("videoId"):
        raise HTTPException(status_code=404, detail="No match found.")
    return match


async def _proxy_audio_with_retry(video_id: str, request: Request, raw: bool = False):
    """
    Fetch the upstream audio URL and stream it. If upstream returns 403/410
    (URL expired, peer rejected, etc.) we re-resolve the videoId once and
    retry — handles the "URL was cached but YouTube already invalidated it"
    case that surfaces as random MediaDecodeError on subsequent plays.

    raw=True serves YouTube's native AAC bytes untouched (see
    _passthrough_audio); raw=False keeps the legacy MP3 transcode path.
    """
    for attempt in (0, 1):
        force = attempt == 1
        audio_url = get_audio_url(video_id, force=force)
        if not audio_url:
            raise HTTPException(status_code=502, detail="yt-dlp could not resolve audio URL.")
        if raw:
            result = await _passthrough_audio(audio_url, request)
        else:
            result = await _proxy_audio(audio_url, request)
        if result.status_code in (403, 410, 502, 504) and attempt == 0:
            log.info("upstream returned %d on first attempt, refreshing URL", result.status_code)
            continue
        return result
    raise HTTPException(status_code=502, detail="upstream rejected even after URL refresh")


# =====================================================================
# Passthrough — serve YouTube's native AAC/M4A bytes with no transcode.
#
# Why this exists: the MP3 path below burns ~4.15s of CPU per cold track
# (measured, libmp3lame 192k, 4-min track) and nothing reaches the client
# until the encode finishes. It also re-encodes lossy→lossy (AAC 128 →
# MP3 192), so it produces *worse* audio at *double* the bytes. Passing
# itag 140 through untouched drops cold TTFB ~5.9s → ~1.9s at ~0 CPU.
#
# ⚠️ googlevideo THROTTLES open-ended GETs on these URLs. Measured on the
# same URL, same host: a plain `GET <url>` runs at 0.03 MB/s (116.8s for
# a 3.8 MB track), while sequential 1 MiB Range requests run at 6.5 MB/s
# (0.59s) — ~200x. ffmpeg only ever felt fast because it ranges
# internally. NEVER replace this with a single open-ended GET or a naive
# stream-the-response passthrough; that is the trap.
# =====================================================================

RANGE_CHUNK = 1 << 20  # 1 MiB — comfortably past the throttle boundary
_UA = "Mozilla/5.0"


async def _upstream_head(audio_url: str) -> tuple[int, str]:
    """(total_bytes, content_type) for the upstream URL."""
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        r = await client.head(audio_url, headers={"User-Agent": _UA})
        r.raise_for_status()
        total = int(r.headers.get("content-length") or 0)
        ctype = r.headers.get("content-type") or "audio/mp4"
    return total, ctype


async def _iter_ranges(audio_url: str, start: int, end: int):
    """Yield bytes [start, end] inclusive, fetched as sequential Range chunks."""
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        pos = start
        while pos <= end:
            stop = min(pos + RANGE_CHUNK - 1, end)
            r = await client.get(
                audio_url,
                headers={"User-Agent": _UA, "Range": f"bytes={pos}-{stop}"},
            )
            if r.status_code not in (200, 206):
                log.warning("range %d-%d returned %s, aborting", pos, stop, r.status_code)
                return
            chunk = r.content
            if not chunk:
                return
            yield chunk
            pos += len(chunk)


async def _passthrough_audio(audio_url: str, request: Request):
    """Serve upstream AAC untouched, with real Content-Length + Range support."""
    try:
        total, ctype = await _upstream_head(audio_url)
    except Exception as ex:
        log.warning("passthrough HEAD failed: %s", ex)
        return Response(status_code=502, content=b"upstream HEAD failed")
    if total <= 0:
        log.warning("passthrough: upstream gave no content-length")
        return Response(status_code=502, content=b"no content-length upstream")

    start, end, status = 0, total - 1, 200
    headers = {"accept-ranges": "bytes", "content-type": ctype}

    rng = request.headers.get("range")
    if rng and rng.startswith("bytes="):
        spec = rng.split("=", 1)[1].split(",")[0].strip()
        s, _, e = spec.partition("-")
        try:
            if s:
                start = int(s)
                end = int(e) if e else total - 1
            elif e:  # suffix form: bytes=-N (last N bytes)
                start = total - int(e)
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))
            status = 206
            headers["content-range"] = f"bytes {start}-{end}/{total}"
        except ValueError:
            start, end, status = 0, total - 1, 200
            headers.pop("content-range", None)

    headers["content-length"] = str(end - start + 1)
    log.info("passthrough %s bytes %d-%d/%d", ctype, start, end, total)

    if request.method == "HEAD":
        return Response(status_code=status, headers=headers)

    return StreamingResponse(
        _iter_ranges(audio_url, start, end),
        status_code=status,
        headers=headers,
    )


CACHE_DIR = "/tmp/ytmusic-cache"
os.makedirs(CACHE_DIR, exist_ok=True)
DISK_CACHE_DAYS = 7


def _prune_disk_cache() -> None:
    """Delete cached files not played for DISK_CACHE_DAYS (mtime is bumped on every
    hit), and leftover .part files from interrupted transcodes after a day."""
    now = time.time()
    for name in os.listdir(CACHE_DIR):
        path = os.path.join(CACHE_DIR, name)
        try:
            age = now - os.path.getmtime(path)
            if age > (86400 if name.endswith(".part") else DISK_CACHE_DAYS * 86400):
                os.remove(path)
                log.info("disk cache: removed %s (unused %.0f days)", name, age / 86400)
        except OSError:
            pass   # another worker removed it first


_prune_disk_cache()   # also at startup, for files left from before a restart


def _cache_path_for(audio_url: str) -> str:
    """Stable filename per upstream URL. yt-dlp's signed URLs include an
    `id=` parameter that survives expiration changes; falls back to a hash."""
    import hashlib, urllib.parse as up
    try:
        q = up.parse_qs(up.urlparse(audio_url).query)
        vid = q.get("id", [None])[0]
        if vid:
            return os.path.join(CACHE_DIR, f"{vid}.mp3")
    except Exception:
        pass
    digest = hashlib.sha256(audio_url.encode()).hexdigest()[:16]
    return os.path.join(CACHE_DIR, f"{digest}.mp3")


async def _transcode_to_file(audio_url: str, out_path: str) -> bool:
    """ffmpeg → MP3 → out_path. Returns True on success."""
    tmp_path = out_path + ".part"
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "warning",
        "-i", audio_url,
        "-vn",
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        "-f", "mp3",
        "-y", tmp_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        log.warning("ffmpeg failed (%s): %s", proc.returncode, stderr.decode(errors="replace")[:500])
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return False
    try:
        os.replace(tmp_path, out_path)
    except OSError as ex:
        log.warning("rename failed: %s", ex)
        return False
    return True


async def _proxy_audio(audio_url: str, request: Request):
    """
    Stream YouTube's audio to the client RE-ENCODED as MP3.

    Why re-encode instead of just forwarding bytes? YouTube serves audio as
    fragmented MP4 (DASH) — audio engines treat that as an open-ended
    stream and never fire "ended". MP3 is self-contained, ends cleanly.

    Why buffer to disk first instead of streaming the ffmpeg pipe directly?
    Native Jellyfin clients (iOS app, macOS app) and strict browsers
    (Safari) validate audio responses for proper Content-Length and
    Accept-Ranges:bytes. Without those, the audio element rejects the
    stream with "media not supported" — which Finer's permissive AVPlayer
    happens to overlook. Caching to a temp file gives us:
      - Exact Content-Length (file size on disk)
      - Real Range support (FastAPI's FileResponse handles it)
      - Subsequent plays of the same track are instant (cache hit)
    First play has a ~3-5s transcode delay; cached plays start in <100ms.
    """
    cache_file = _cache_path_for(audio_url)

    if not os.path.exists(cache_file):
        log.info("cache miss, transcoding to %s", cache_file)
        _prune_disk_cache()
        ok = await _transcode_to_file(audio_url, cache_file)
        if not ok or not os.path.exists(cache_file):
            raise HTTPException(status_code=502, detail="Transcode failed.")
    else:
        log.debug("cache hit %s", cache_file)
        os.utime(cache_file)   # mtime = last play, so _prune_disk_cache keeps tracks in use

    # FastAPI's FileResponse handles Range requests, sets Content-Length,
    # Accept-Ranges, and Last-Modified for us. Browsers/native clients see
    # a normal seekable file response.
    from fastapi.responses import FileResponse
    return FileResponse(cache_file, media_type="audio/mpeg", filename=os.path.basename(cache_file))


@app.api_route("/stream", methods=["GET", "HEAD"])
async def stream(request: Request, artist: str = Query(""), title: str = Query(...), raw: int = Query(0)):
    match = best_match(artist, title)
    if not match or not match.get("videoId"):
        raise HTTPException(status_code=404, detail="No YT Music match.")
    # first candidate yt-dlp can resolve; resolved URLs are cached, so the proxy reuses it
    match["videoId"] = next((v for v in [match["videoId"]] + match["alternates"] if get_audio_url(v)),
                            match["videoId"])
    if raw:
        # _passthrough_audio answers HEAD itself with the real headers.
        return await _proxy_audio_with_retry(match["videoId"], request, raw=True)
    if request.method == "HEAD":
        # Quick HEAD on upstream so client gets content-type / content-length.
        audio_url = get_audio_url(match["videoId"])
        if not audio_url:
            raise HTTPException(status_code=502, detail="yt-dlp could not resolve audio URL.")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            upstream = await client.head(audio_url, headers={"User-Agent": "Mozilla/5.0"})
        out = {}
        for h in ("content-type", "content-length", "accept-ranges"):
            v = upstream.headers.get(h)
            if v: out[h] = v
        if "accept-ranges" not in out:
            out["accept-ranges"] = "bytes"
        return Response(status_code=200, headers=out)

    return await _proxy_audio_with_retry(match["videoId"], request)


@app.api_route("/stream/by-video/{video_id}", methods=["GET", "HEAD"])
async def stream_by_video(video_id: str, request: Request, raw: int = Query(0)):
    if raw:
        return await _proxy_audio_with_retry(video_id, request, raw=True)
    if request.method == "HEAD":
        return Response(status_code=200, headers={"accept-ranges": "bytes"})
    return await _proxy_audio_with_retry(video_id, request)


# =====================================================================
# /search/videos — search YouTube Music for an artist's videos.
# Used by the Jellyfin plugin to populate per-artist Music Video tabs.
# =====================================================================
@app.get("/search/videos")
def search_videos(artist: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=50)):
    videos = find_artist_videos(artist, limit=limit)
    return {"artist": artist, "count": len(videos), "videos": videos}


# =====================================================================
# /video — resolve an artist+title to a YouTube music-video URL and
# 302-redirect the client to YouTube's CDN. No proxying through the Pi
# — saves bandwidth, and YouTube's edge caches handle range requests
# better than we ever could. The signed URL is good for ~6h, which is
# fine since the player connects once at start of playback.
# =====================================================================
@app.api_route("/video", methods=["GET", "HEAD"])
async def video(request: Request, artist: str = Query(""), title: str = Query(...)):
    match = best_match(artist, title)
    if not match or not match.get("videoId"):
        # Fallback: search videos directly (catches things YT Music's "songs"
        # filter excludes — concert footage, vlogs that are still music-video-
        # shaped uploads, etc.)
        videos = find_artist_videos(f"{artist} {title}", limit=1)
        if not videos:
            raise HTTPException(status_code=404, detail="no video match")
        video_id = videos[0].get("videoId")
    else:
        video_id = match["videoId"]
    return await _video_redirect(video_id, request)


@app.api_route("/video/by-id/{video_id}", methods=["GET", "HEAD"])
async def video_by_id(video_id: str, request: Request):
    return await _video_redirect(video_id, request)


def _video_cache_path(video_id: str) -> str:
    return os.path.join(CACHE_DIR, f"video-{video_id}.mp4")


async def _video_redirect(video_id: str, request: Request):
    """
    Stream a fragmented MP4 directly from ffmpeg's stdout. ffmpeg copies
    DASH video+audio streams (no re-encode) into fragmented MP4 fragments
    that browsers can play as they arrive. First-byte latency is ~1-3s
    rather than the ~2 minutes a full-disk-mux would take to complete.

    Trade-offs vs. the disk-cache approach:
      ✗ no seek bar — fragmented MP4 served as a stream isn't seekable in
        most browsers (the moov is at the start but byte ranges into a
        live producer don't work)
      ✗ no cache — subsequent plays re-mux from scratch
      ✓ playback starts almost immediately

    `frag_keyframe+empty_moov` makes ffmpeg write a streamable MP4 (moov
    upfront, video data in fragments) instead of the default "moov at end"
    layout that forces a full-file write before the client sees any bytes.
    """
    if request.method == "HEAD":
        return Response(status_code=200, headers={"accept-ranges": "none", "content-type": "video/mp4"})

    urls = get_video_urls(video_id)
    if urls is None:
        raise HTTPException(status_code=502, detail="yt-dlp could not resolve video URL")
    v_url, a_url = urls
    log.info("/video stream vid=%s dash=%s", video_id, a_url is not None)

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if a_url:
        cmd += ["-i", v_url, "-i", a_url, "-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-i", v_url]
    cmd += [
        "-c", "copy",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def stream_bytes():
        try:
            while True:
                chunk = await proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                try: proc.kill()
                except ProcessLookupError: pass
            try:
                err = (await proc.stderr.read()).decode(errors="replace")[:500]
                if err:
                    log.debug("ffmpeg stderr for %s: %s", video_id, err)
            except Exception: pass

    return StreamingResponse(stream_bytes(), media_type="video/mp4",
                             headers={"accept-ranges": "none"})


# =====================================================================
# /discover/playlists — curated playlists for the Jellyfin plugin's
# DiscoveryPlaylistFeed. Cached in memory for ~6 hours; refresh is
# triggered by the plugin via a cache-bust query param.
# =====================================================================

_discover_cache: dict = {"sections": [], "expires": 0.0}
_DISCOVER_TTL_SEC = 6 * 60 * 60


def _normalize_thumbnail(t: dict) -> Optional[str]:
    """Pull the largest thumbnail URL from a YT Music item."""
    thumbs = t.get("thumbnails") or []
    if not thumbs:
        return None
    return thumbs[-1].get("url")


def _normalize_artists(item: dict) -> str:
    """Join YT Music artist list ['name'] entries with comma."""
    artists = item.get("artists") or []
    names = [a.get("name") for a in artists if a.get("name")]
    return ", ".join(names)


def _track_payload(t: dict) -> Optional[dict]:
    """Convert a YT Music track-shaped dict into our discovery-track JSON.
    Wrapped in try/except so a single malformed entry doesn't kill the
    whole section (some chart entries from non-US regions have unusual
    shapes that confuse ytmusicapi's parser)."""
    try:
        vid = t.get("videoId")
        title = t.get("title")
        if not vid or not title:
            return None
        album = t.get("album")
        album_name = album.get("name") if isinstance(album, dict) else None
        return {
            "videoId": vid,
            "title": title,
            "artist": _normalize_artists(t),
            "album": album_name,
            "durationSeconds": t.get("duration_seconds"),
            "thumbnail": _normalize_thumbnail(t),
        }
    except Exception as ex:
        log.debug("_track_payload skipped malformed entry: %s", ex)
        return None


def _normalize_playlist_tracks(playlist: dict, limit: int = 100) -> list:
    out = []
    for t in (playlist.get("tracks") or [])[:limit]:
        p = _track_payload(t)
        if p:
            out.append(p)
    return out


def _normalize_chart_tracks(items: list, limit: int = 50) -> list:
    out = []
    for t in items[:limit]:
        p = _track_payload(t)
        if p:
            out.append(p)
    return out


# Spec: each entry is (section_key, display_title, sub_label, mood_keyword).
# We match mood_keyword case-insensitively against YT Music's mood category
# titles, then take the first playlist in that mood as the section's content.
# Note: YT Music's actual mood-category names (verified via get_mood_categories):
#   Chill, Commute, Energize, Feel good, Focus, Gaming, Party, Romance,
#   Sad, Sleep, Workout, African, Arabic, ..., J-Pop, K-Pop, Pop, Rock, ...
_MOOD_PICKS = [
    ("mood-workout",         "YT 🏋️ Workout",          "Pumped-up YT Music mix",   "workout"),
    ("mood-party",           "YT 🎉 Party",             "Crowd-pleasers",            "party"),
    ("mood-commute",         "YT 🚗 Commute",           "Tunes for the drive",       "commute"),
    # "Energy Boosters" in the user's request → YT Music's category is "Energize".
    ("mood-energy",          "YT ⚡ Energy Boosters",    "High-energy picks",         "energize"),
    ("mood-feelgood",        "YT 😊 Feel Good",          "Upbeat & cheery",           "feel good"),
    # J-Pop is a YT Music mood category, but ytmusicapi 1.8.2 has a parser
    # bug ('musicTwoRowItemRenderer') for genre-mood playlists. Pulled via
    # search instead — see _SEARCH_PICKS below.
]

# Hot Hits genre playlists — fetched via YT Music search for the exact phrase.
# YT Music has dedicated "Hot Hits {genre}" curated playlists that update weekly.
_HOT_HITS = [
    ("hothits-pop",        "YT 🎤 Hot Hits Pop",         "Hot Hits Pop"),
    ("hothits-rock",       "YT 🎸 Hot Hits Rock",        "Hot Hits Rock"),
    ("hothits-emo",        "YT 🖤 Hot Hits Emo",         "Hot Hits Emo"),
    ("hothits-electronic", "YT 🎧 Hot Hits Electronic",  "Hot Hits Electronic"),
]


async def _yt_chart_section(section_key: str, title: str, sub_label: str, country: str, limit: int = 50) -> Optional[dict]:
    """Pull country-specific top songs. JP and other non-US regions sometimes
    return a slightly different shape from the US chart — we walk known
    fallbacks rather than assuming `songs.items`."""
    try:
        charts = await asyncio.to_thread(yt().get_charts, country=country)
    except Exception as ex:
        log.warning("get_charts(country=%s) raised: %s", country, ex)
        return None
    if not charts:
        return None

    # Try several shapes ytmusicapi has used historically.
    candidates = []
    songs = charts.get("songs")
    if isinstance(songs, dict):
        candidates.append(songs.get("items"))
    elif isinstance(songs, list):
        candidates.append(songs)
    # Some regions surface only 'trending' or 'videos' instead of 'songs'.
    for k in ("trending", "videos", "topVideos"):
        v = charts.get(k)
        if isinstance(v, dict):
            candidates.append(v.get("items"))
        elif isinstance(v, list):
            candidates.append(v)

    items = next((c for c in candidates if c), None)
    if not items:
        log.warning("chart %s: no items found in any known shape (keys=%s)",
                    country, list(charts.keys()))
        return None

    tracks = _normalize_chart_tracks(items, limit)
    if not tracks:
        return None
    return {"section": section_key, "title": title, "subLabel": sub_label, "tracks": tracks}


async def _yt_search_playlist_section(section_key: str, title: str, query: str, limit: int = 100) -> Optional[dict]:
    """Search YT Music for a curated playlist by name, return its tracks."""
    try:
        results = await asyncio.to_thread(yt().search, query, filter="playlists", limit=5)
        if not results:
            return None
        # Pick the first playlist result. Some results have browseId, some
        # have playlistId — accept either.
        first = results[0]
        pid = first.get("browseId") or first.get("playlistId")
        if not pid:
            return None
        # browseId comes prefixed with 'VL' for playlists; strip if present.
        if pid.startswith("VL"):
            pid = pid[2:]
        playlist = await asyncio.to_thread(yt().get_playlist, pid, limit)
        tracks = _normalize_playlist_tracks(playlist, limit)
        if not tracks:
            return None
        return {
            "section": section_key,
            "title": title,
            "subLabel": playlist.get("title", query),
            "tracks": tracks,
        }
    except Exception as ex:
        log.warning("search-playlist '%s' failed: %s", query, ex)
        return None


async def _yt_mood_section(section_key: str, title: str, sub_label: str, mood_keyword: str, limit: int = 80) -> Optional[dict]:
    """Find a YT Music mood category whose title contains `mood_keyword`,
    take the first playlist in it, return its tracks."""
    try:
        mood_cats = await asyncio.to_thread(yt().get_mood_categories)
        target_params = None
        target_title = None
        # mood_cats is a dict like {'Moods & moments': [{'title': 'Workout', 'params': '...'}, ...], ...}
        for group_items in mood_cats.values():
            for item in (group_items or []):
                if mood_keyword.lower() in (item.get("title") or "").lower():
                    target_params = item.get("params")
                    target_title = item.get("title")
                    break
            if target_params:
                break
        if not target_params:
            # Help diagnose missing matches by dumping what categories ARE there.
            available = []
            for items in mood_cats.values():
                for it in (items or []):
                    if it.get("title"):
                        available.append(it["title"])
            log.warning("mood %s: no category matched keyword '%s'. Available: %s",
                        section_key, mood_keyword, available)
            return None
        log.info("mood %s: matched '%s'", section_key, target_title)

        mood_pls = await asyncio.to_thread(yt().get_mood_playlists, target_params)
        if not mood_pls:
            return None
        pid = mood_pls[0].get("playlistId")
        if not pid:
            return None
        playlist = await asyncio.to_thread(yt().get_playlist, pid, limit)
        tracks = _normalize_playlist_tracks(playlist, limit)
        if not tracks:
            return None
        return {
            "section": section_key,
            "title": title,
            "subLabel": f"{sub_label} — {mood_pls[0].get('title','')}",
            "tracks": tracks,
        }
    except Exception as ex:
        log.warning("mood %s failed: %s", section_key, ex)
        return None


async def _build_discover() -> dict:
    """Fetch all sections, ignoring failures so partial successes still ship."""
    log.info("[/discover/playlists] building fresh snapshot")

    coros = []
    # Mood-based picks (J-Pop now comes from the mood "J-Pop" category —
    # ytmusicapi 1.8.2's get_charts(country='JP') is broken with
    # "list index out of range").
    for key, title, sub, mood_kw in _MOOD_PICKS:
        coros.append(_yt_mood_section(key, title, sub, mood_kw, 80))
    # 3. Hot Hits genre playlists
    for key, title, query in _HOT_HITS:
        coros.append(_yt_search_playlist_section(key, title, query, 100))
    # 4. Forgotten Favorites
    coros.append(_yt_search_playlist_section(
        "forgotten-favorites", "YT 💭 Forgotten Favorites", "Forgotten Favorites", 100))
    # 5. New Releases
    coros.append(_yt_search_playlist_section(
        "new-releases-yt", "YT 🆕 New Releases", "New Releases", 100))
    # 6. J-Pop (via search since the mood path is broken in ytmusicapi)
    coros.append(_yt_search_playlist_section(
        "jpop-yt", "YT 🇯🇵 J-Pop", "J-Pop Hits", 100))

    results = await asyncio.gather(*coros, return_exceptions=False)
    sections = [r for r in results if r is not None]
    log.info("[/discover/playlists] built %d sections", len(sections))
    return {"sections": sections}


@app.get("/discover/playlists")
async def discover_playlists(refresh: bool = Query(False)):
    now = time.time()
    if refresh or now > _discover_cache["expires"] or not _discover_cache["sections"]:
        snap = await _build_discover()
        _discover_cache["sections"] = snap["sections"]
        _discover_cache["expires"] = now + _DISCOVER_TTL_SEC
    return {"sections": _discover_cache["sections"]}


# =====================================================================
# SoundCloud — a third source for the slskd guest portal (CT 101 :8083).
# Additive: nothing above uses these, and the Jellyfin plugin never calls them.
#
#   GET /sc/search?q=&limit=   -> {tracks:[{id,title,artist,durationSeconds,thumbnail}]}
#   GET /sc/stream/{trackId}   -> MP3 (cached on disk like /stream, same pruning)
#
# SoundCloud serves HLS AAC 160k now (no progressive MP3), so this transcodes
# to MP3 192k like the YouTube path; the portal adds ID3 tags + cover on top.
# Go+ tracks give non-subscribers only a 30 s preview — yt-dlp marks those
# formats "_preview", and we refuse them rather than serve a clip.
# =====================================================================
SC_OPTS = {"quiet": True, "no_warnings": True, "skip_download": True}


def _sc_thumb(entry: dict) -> Optional[str]:
    thumbs = entry.get("thumbnails") or []
    for t in thumbs:
        if t.get("id") == "t500x500":
            return t.get("url")
    return thumbs[-1].get("url") if thumbs else None


@app.get("/sc/search")
def sc_search(q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=30)):
    try:
        with yt_dlp.YoutubeDL({**SC_OPTS, "extract_flat": "in_playlist"}) as ydl:
            res = ydl.extract_info(f"scsearch{limit}:{q}", download=False)
    except Exception as ex:
        log.warning("soundcloud search failed for %r: %s", q, ex)
        raise HTTPException(status_code=502, detail="soundcloud search failed")
    tracks = []
    for e in (res or {}).get("entries") or []:
        tid = str((e or {}).get("id") or "")
        if not tid.isdigit():
            continue
        dur = e.get("duration")
        tracks.append({
            "id": tid,
            "title": e.get("title"),
            "artist": e.get("uploader"),
            "durationSeconds": int(dur) if dur else None,
            "thumbnail": _sc_thumb(e),
        })
    return {"tracks": tracks}


def _sc_audio_url(track_id: str) -> str:
    with yt_dlp.YoutubeDL({**SC_OPTS, "format": "bestaudio"}) as ydl:
        info = ydl.extract_info(f"https://api.soundcloud.com/tracks/{track_id}", download=False)
    fmt = (info or {}).get("format_id") or ""
    if "preview" in fmt:
        raise HTTPException(status_code=403, detail="SoundCloud Go+ track: only a 30-second preview is available")
    url = (info or {}).get("url")
    if not url:
        raise HTTPException(status_code=502, detail="yt-dlp could not resolve the SoundCloud stream")
    return url


@app.get("/sc/stream/{track_id}")
async def sc_stream(track_id: str):
    """MP3 for one SoundCloud track. Cached: served as a file. Uncached: ffmpeg's
    output is streamed to the client AND written to the cache as it goes, so a
    72-minute DJ set starts in ~1 s instead of after a full transcode (which
    ran past NPM's 60 s proxy timeout). Only the portal calls this, and it
    doesn't need Content-Length, unlike the Jellyfin clients on /stream."""
    if not track_id.isdigit():
        raise HTTPException(status_code=404, detail="not a SoundCloud track id")
    cache_file = os.path.join(CACHE_DIR, f"sc-{track_id}.mp3")
    from fastapi.responses import FileResponse
    if os.path.exists(cache_file):
        os.utime(cache_file)  # keep it out of the 7-day prune while it's in use
        return FileResponse(cache_file, media_type="audio/mpeg")
    try:
        url = await asyncio.to_thread(_sc_audio_url, track_id)
    except HTTPException:
        raise
    except Exception as ex:
        log.warning("soundcloud resolve failed for %s: %s", track_id, ex)
        raise HTTPException(status_code=502, detail="SoundCloud stream unavailable")
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", url, "-vn",
        "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    first = await proc.stdout.read(65536)
    if not first:
        await proc.wait()
        raise HTTPException(status_code=502, detail="Transcode failed.")

    async def body():
        # Per-request temp name: two guests fetching the same set don't share
        # a .part. Only a complete, clean ffmpeg run becomes the cache file;
        # a client that leaves mid-set kills ffmpeg and leaves nothing behind.
        tmp = f"{cache_file}.{id(proc)}.part"
        ok = False
        try:
            with open(tmp, "wb") as fh:
                chunk = first
                while chunk:
                    fh.write(chunk)
                    yield chunk
                    chunk = await proc.stdout.read(65536)
            ok = await proc.wait() == 0
        finally:
            # Synchronous work first: when the client leaves, this runs under
            # cancellation and the first await raises again, so anything after
            # an await here would never happen (that left orphan .part files).
            if proc.returncode is None:
                proc.kill()
            try:
                if ok:
                    os.replace(tmp, cache_file)
                else:
                    os.remove(tmp)
            except OSError:
                pass
            try:
                await proc.wait()  # reap; may be cancelled, which is fine now
            except BaseException:
                pass

    return StreamingResponse(body(), media_type="audio/mpeg")


# =====================================================================
# Playlist import — for the slskd guest portal. Additive, like /sc/*.
#
#   GET /playlist?url=  -> {name, source, tracks:[{artist,title,album}]}
#
# Spotify and Apple Music are read from their public web pages (no API keys):
# Spotify's embed page carries the track list in __NEXT_DATA__, Apple's
# playlist page in serialized-server-data. Both are undocumented page shapes,
# so a parse failure is a 502 that names the source, never an empty list.
# YouTube / YouTube Music go through ytmusicapi; SoundCloud sets through yt-dlp.
# Spotify's embed lists at most ~100 tracks; the Web API path below has no cap.
# =====================================================================
import re as _re
import json as _json
import urllib.parse as _up
import httpx as _httpx

_PAGE_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}
PLAYLIST_MAX = 300


def _page_json(url: str, script_id: str) -> dict:
    r = _httpx.get(url, headers=_PAGE_UA, timeout=20, follow_redirects=True)
    r.raise_for_status()
    m = _re.search(r'<script[^>]*id="' + script_id + r'"[^>]*>(.*?)</script>', r.text, _re.S)
    if not m:
        raise ValueError(f"no {script_id} on the page")
    return _json.loads(m.group(1))


# Spotify Web API (client credentials) when SPOTIFY_CLIENT_ID/SECRET are set:
# no 100-track cap. Spotify blocks client-credentials apps from its own
# editorial/algorithmic playlists (ids starting 37i9dQZF, since Nov 2024), so
# any API failure falls back to the embed page below rather than failing.
_SP_ID, _SP_SECRET = os.environ.get("SPOTIFY_CLIENT_ID", ""), os.environ.get("SPOTIFY_CLIENT_SECRET", "")
_sp_token: dict = {"value": "", "expires": 0.0}


def _sp_get(path: str, params: Optional[dict] = None) -> dict:
    if time.time() > _sp_token["expires"] - 60:
        r = _httpx.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                        auth=(_SP_ID, _SP_SECRET), timeout=15)
        r.raise_for_status()
        tok = r.json()
        _sp_token["value"], _sp_token["expires"] = tok["access_token"], time.time() + tok.get("expires_in", 3600)
    r = _httpx.get("https://api.spotify.com/v1" + path, params=params,
                   headers={"Authorization": "Bearer " + _sp_token["value"]}, timeout=20)
    r.raise_for_status()
    return r.json()


def _spotify_api(kind: str, sid: str) -> dict:
    meta = _sp_get(f"/{kind}s/{sid}", {"fields": "name"} if kind == "playlist" else None)
    tracks, offset = [], 0
    while len(tracks) < PLAYLIST_MAX:
        page = _sp_get(f"/{kind}s/{sid}/tracks", {"limit": 100 if kind == "playlist" else 50, "offset": offset})
        items = page.get("items") or []
        for it in items:
            t = it.get("track") if kind == "playlist" else it
            if not t or not t.get("name"):
                continue  # removed/local tracks come back as null
            album = meta.get("name") if kind == "album" else (t.get("album") or {}).get("name")
            tracks.append({"artist": ", ".join(a.get("name", "") for a in t.get("artists") or []),
                           "title": t["name"], "album": album})
        if not page.get("next") or not items:
            break
        offset += len(items)
    return {"name": meta.get("name") or "Spotify " + kind, "tracks": tracks}


def _spotify(kind: str, sid: str) -> dict:
    if _SP_ID and _SP_SECRET:
        try:
            return _spotify_api(kind, sid)
        except Exception as ex:
            log.info("spotify api failed for %s/%s (%s); using the embed page", kind, sid, ex)
    return _spotify_embed(kind, sid)


def _spotify_embed(kind: str, sid: str) -> dict:
    ent = _page_json(f"https://open.spotify.com/embed/{kind}/{sid}", "__NEXT_DATA__")
    ent = ent["props"]["pageProps"]["state"]["data"]["entity"]
    album = ent.get("name") if kind == "album" else None
    tracks = [{"artist": t.get("subtitle") or "", "title": t.get("title") or "", "album": album}
              for t in ent.get("trackList") or []]
    return {"name": ent.get("name") or "Spotify " + kind, "tracks": tracks}


def _apple(url: str) -> dict:
    data = _page_json(url, "serialized-server-data")
    name, tracks = None, []
    def walk(o):
        nonlocal name
        if isinstance(o, dict):
            if o.get("itemKind") == "containerDetailHeaderLockup" and o.get("items"):
                name = name or o["items"][0].get("title")
            if isinstance(o.get("title"), str) and "artistName" in o and "trackNumber" in o:
                album = ((o.get("tertiaryLinks") or [{}])[0] or {}).get("title")
                tracks.append({"artist": o.get("artistName") or "", "title": o["title"], "album": album})
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    return {"name": name or "Apple Music playlist", "tracks": tracks}


def _youtube(list_id: str) -> dict:
    pl = yt().get_playlist(list_id, limit=PLAYLIST_MAX)
    tracks = [{"artist": ", ".join(a.get("name") for a in (t.get("artists") or []) if a.get("name")),
               "title": t.get("title") or "",
               "album": (t.get("album") or {}).get("name")}
              for t in pl.get("tracks") or [] if t.get("title")]
    return {"name": pl.get("title") or "YouTube playlist", "tracks": tracks}


def _soundcloud_set(url: str) -> dict:
    with yt_dlp.YoutubeDL({**SC_OPTS, "extract_flat": "in_playlist"}) as ydl:
        info = ydl.extract_info(url, download=False)
    tracks = []
    for e in (info or {}).get("entries") or []:
        e = e or {}
        # Flat set entries carry no title, only the track URL; its slug is close
        # enough for matching ("memory-signal" -> "memory signal") and costs
        # nothing, where resolving each track would be ~0.5 s apiece.
        slug = _up.urlparse(e.get("url") or "").path.rstrip("/").rsplit("/", 1)[-1]
        slug = _re.sub(r"-\d+$", "", slug)  # SoundCloud's duplicate-slug suffix
        title = e.get("title") or slug.replace("-", " ").strip()
        artist = e.get("uploader") or e.get("album_artist") or ""
        if " - " in title:
            artist, title = [x.strip() for x in title.split(" - ", 1)]
        if title:
            tracks.append({"artist": artist, "title": title, "album": None})
    return {"name": (info or {}).get("title") or "SoundCloud set", "tracks": tracks}


@app.get("/playlist")
def playlist(url: str = Query(..., min_length=8, max_length=500)):
    u = _up.urlparse(url.strip())
    host = (u.hostname or "").lower()
    try:
        if host.endswith("spotify.com"):
            m = _re.search(r"/(playlist|album)/([A-Za-z0-9]+)", u.path)
            if not m:
                raise HTTPException(status_code=400, detail="Spotify link must be a playlist or album")
            out, source = _spotify(m.group(1), m.group(2)), "Spotify"
        elif host.endswith("music.apple.com"):
            out, source = _apple(url), "Apple Music"
        elif host.endswith("youtube.com") or host == "youtu.be":
            lid = _up.parse_qs(u.query).get("list", [None])[0]
            if not lid:
                raise HTTPException(status_code=400, detail="YouTube link has no list= playlist id")
            out, source = _youtube(lid), "YouTube Music"
        elif host.endswith("soundcloud.com"):
            out, source = _soundcloud_set(url), "SoundCloud"
        else:
            raise HTTPException(status_code=400, detail="Supported: Spotify, Apple Music, YouTube / YouTube Music, SoundCloud links")
    except HTTPException:
        raise
    except Exception as ex:
        log.warning("playlist import failed for %s: %s", url, ex)
        raise HTTPException(status_code=502, detail=f"Couldn't read that {host} page — it may be private, or the site changed")
    out["tracks"] = [t for t in out["tracks"] if t["title"]][:PLAYLIST_MAX]
    if not out["tracks"]:
        raise HTTPException(status_code=502, detail="Found the playlist but no tracks in it — it may be private or empty")
    out["source"] = source
    return out
