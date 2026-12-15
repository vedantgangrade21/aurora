"""Time-synced lyrics, from several free sources in turn.

1. LRCLIB - free community database with an open API.
2. YouTube Music - timed lyrics for a large catalogue (via ytmusicapi, no account).
3. NetEase Cloud Music - huge catalogue, strong on non-English music.

The first source with a synced version wins. Plain (unsynced) lyrics are only
used when no source has synced ones.
"""
import json
import re
import threading
import time
import unicodedata

import requests

from . import __version__, config

try:
    from ytmusicapi import YTMusic
except Exception:  # not installed yet (old .venv): just skip that source
    YTMusic = None

API = "https://lrclib.net/api"
NETEASE = "https://music.163.com/api"
UA = f"Aurora/{__version__} (local ambient album display)"
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# A miss (or plain-only result) is retried after this long, since sources
# keep gaining lyrics. Synced results are kept for good.
RETRY_MISS_S = 3 * 24 * 3600
# After a source cannot be reached at all, leave it alone for a while so
# every track change does not wait on the same timeout.
DOWN_FOR_S = 10 * 60
# Durations further apart than this are a different recording.
MAX_DURATION_GAP_S = 10

# [mm:ss.xx] or [mm:ss.xxx], possibly several stamps on one line
_STAMP = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")

_lock = threading.Lock()
_memo: dict[str, dict] = {}
_down_until: dict[str, float] = {}
_ytm = None
_ytm_lock = threading.Lock()


def parse_lrc(text: str) -> list[dict]:
    """Turn LRC markup into a sorted [{t: ms, text: str}] list."""
    lines: list[dict] = []
    for raw in (text or "").splitlines():
        stamps = list(_STAMP.finditer(raw))
        if not stamps:
            continue
        body = raw[stamps[-1].end():].strip()
        for stamp in stamps:
            minutes, seconds, frac = stamp.group(1), stamp.group(2), stamp.group(3)
            ms = int(minutes) * 60_000 + int(seconds) * 1000
            if frac:
                ms += int(frac.ljust(3, "0")[:3])
            lines.append({"t": ms, "text": body})
    lines.sort(key=lambda item: item["t"])
    return _collapse_blanks(lines)


def _collapse_blanks(lines: list[dict]) -> list[dict]:
    """Collapse runs of blank lines into a single instrumental marker."""
    cleaned: list[dict] = []
    for line in lines:
        if not line["text"] and cleaned and not cleaned[-1]["text"]:
            continue
        cleaned.append(line)
    return cleaned


def _cache_path(track_id: str):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", track_id)[:80] or "unknown"
    return config.LYRICS_DIR / (safe + ".json")


# Video-site decorations that are never part of the song's real title.
_JUNK = re.compile(r"\s*[(\[][^)\]]*\b(?:official|video|audio|lyrics?|visuali[sz]er|"
                   r"hd|4k|mv|m/v|clip|live performance)\b[^)\]]*[)\]]", re.I)


def clean_query(title: str, artist: str) -> tuple[str, str]:
    """Turn what a player reports into something a lyrics site can match.

    Music apps report clean titles, but a browser tab playing a video reports
    the video's title ("Artist - Song (Official Video)") and the channel as
    the artist ("ArtistVEVO", "Artist - Topic").
    """
    t = _JUNK.sub("", title or "").strip()
    a = re.sub(r"\s*-\s*Topic$|VEVO$", "", artist or "", flags=re.I).strip()
    if " - " in t:
        left, right = (part.strip() for part in t.split(" - ", 1))
        # "Artist - Song": trust it when the channel matches the left half,
        # or when there is no usable artist at all.
        # Compared without spaces, so "TheWeekndVEVO" matches "The Weeknd".
        squash = lambda s: re.sub(r"\W+", "", s.casefold())
        if left and right and (not a or squash(a) in squash(left) or squash(left) in squash(a)):
            a, t = left, right
    return t or title or "", a


# --- matching search results against the real track ---------------------

_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|\band\b|\bx\b|\bfeat\.?|\bft\.?|\bwith\b|/|、)\s*", re.I)
# Words that mean a different recording, and usually different lyrics.
_VERSION = re.compile(r"\b(remix|live|acoustic|instrumental|karaoke|cover|sped up|"
                      r"slowed|nightcore|8d|piano version|reverb)\b", re.I)


def _fold(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse spaces."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^\w]+", " ", text.casefold())
    return " ".join(text.split())


def bare_title(title: str) -> str:
    """The song name without "(feat. X)", "[Remastered]" or "- Radio Edit"."""
    t = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", title or "")
    t = re.split(r"\s+-\s+", t)[0]
    return t.strip() or (title or "").strip()


def _artists(text: str) -> list[str]:
    return [_fold(a) for a in _ARTIST_SPLIT.split(text or "") if _fold(a)]


def _match_cost(q: dict, title: str, artists: list[str], duration_s: float) -> float | None:
    """How far a search result is from the track, or None if it is not it."""
    want, got = _fold(bare_title(q["title"])), _fold(bare_title(title))
    if not want or not got:
        return None
    if want != got and not (len(want) >= 4 and (got.startswith(want) or want.startswith(got))):
        return None
    # A remix or live take the player did not ask for is a different song.
    extra = {w.casefold() for w in _VERSION.findall(title)} - {w.casefold() for w in _VERSION.findall(q["title"])}
    if extra:
        return None
    cost = 0.0 if want == got else 5.0
    if q["artists"]:
        theirs = [a for name in artists for a in _artists(name)]
        def same(a, b):
            return a == b or (min(len(a), len(b)) >= 3 and (a in b or b in a))
        if not any(same(a, b) for a in q["artists"] for b in theirs):
            return None
    if q["duration_s"] and duration_s:
        gap = abs(q["duration_s"] - duration_s)
        if gap > MAX_DURATION_GAP_S:
            return None
        cost += gap
    return cost


# --- the sources ----------------------------------------------------------

def _lrclib(q: dict) -> dict | None:
    params = {k: v for k, v in {
        "artist_name": q["primary"],
        "track_name": q["title"],
        "album_name": q["album"],
        # Some players do not report a length; leave it out then.
        "duration": q["duration_s"] or None,
    }.items() if v}
    found = None
    resp = requests.get(f"{API}/get", timeout=(5, 15), headers={"User-Agent": UA}, params=params)
    if resp.status_code == 200:
        found = resp.json()
    else:
        search = requests.get(f"{API}/search", timeout=(5, 15), headers={"User-Agent": UA},
                              params={"track_name": q["title"], "artist_name": q["primary"]})
        if search.status_code == 200:
            scored = []
            for c in search.json():
                if not (c.get("syncedLyrics") or c.get("plainLyrics")):
                    continue
                cost = _match_cost(q, c.get("trackName") or "", [c.get("artistName") or ""],
                                   float(c.get("duration") or 0))
                if cost is not None:
                    scored.append((cost - (50 if c.get("syncedLyrics") else 0), c))
            if scored:
                found = min(scored, key=lambda pair: pair[0])[1]
    if not found:
        return None
    lines = parse_lrc(found.get("syncedLyrics") or "")
    if lines:
        return {"lines": lines}
    return {"text": found.get("plainLyrics")} if found.get("plainLyrics") else None


class _TimeoutSession(requests.Session):
    """ytmusicapi sets no timeout of its own; never hang a lyrics thread."""

    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", (5, 15))
        return super().request(*args, **kwargs)


def _client():
    """The shared YouTube Music client. Call with _ytm_lock held."""
    global _ytm
    if _ytm is None:
        _ytm = YTMusic(requests_session=_TimeoutSession())
    return _ytm


def drop_client():
    """Start the next search with a new YouTube Music client."""
    global _ytm
    with _ytm_lock:
        _ytm = None


def ytm_songs(q: dict, limit: int = 10) -> list[tuple[float, dict]]:
    """YouTube Music song results that are this track, closest first, as
    (cost, result) pairs. Shared by the lyrics and artist-credit lookups."""
    if YTMusic is None or not q["title"]:
        return []
    query = f"{bare_title(q['title'])} {q['primary']}".strip()
    with _ytm_lock:
        results = _client().search(query, filter="songs", limit=limit)
    scored = []
    for r in results:
        if not r.get("videoId"):
            continue
        cost = _match_cost(q, r.get("title") or "", [a.get("name") or "" for a in r.get("artists") or []],
                           float(r.get("duration_seconds") or 0))
        if cost is not None:
            scored.append((cost, r))
    return sorted(scored, key=lambda pair: pair[0])


def _ytmusic(q: dict) -> dict | None:
    scored = ytm_songs(q)
    if not scored:
        return None
    best = scored[0][1]
    with _ytm_lock:
        client = _client()
        browse_id = client.get_watch_playlist(best["videoId"], limit=1).get("lyrics")
        if not browse_id:
            return None
        got = client.get_lyrics(browse_id, timestamps=True) or {}
    body = got.get("lyrics")
    if got.get("hasTimestamps") and isinstance(body, list):
        lines = []
        for line in body:
            text = (getattr(line, "text", "") or "").strip()
            # YouTube Music marks instrumental gaps with a lone note.
            lines.append({"t": int(getattr(line, "start_time", 0) or 0),
                          "text": "" if text in ("♪", "♫") else text})
        lines = _collapse_blanks(sorted(lines, key=lambda item: item["t"]))
        if lines:
            return {"lines": lines}
    if isinstance(body, str) and body.strip():
        return {"text": body}
    return None


# Credit lines NetEase puts at the top of many lyrics ("作词 : X").
_NETEASE_CREDIT = re.compile(
    r"^\s*(?:作词|作曲|编曲|制作人|监制|混音|母带|录音|和声|吉他|贝斯|鼓|键盘|弦乐|出品|发行|"
    r"lyricist|lyrics by|composer|composed by|music by|written by|arranger|arranged by|"
    r"producer|produced by|mixed by|mastered by|recorded by)\s*[:：]", re.I)


def _netease(q: dict) -> dict | None:
    headers = {"User-Agent": BROWSER_UA, "Referer": "https://music.163.com/"}
    query = f"{bare_title(q['title'])} {q['primary']}".strip()
    resp = requests.post(f"{NETEASE}/search/get", timeout=(4, 12), headers=headers,
                         data={"s": query, "type": 1, "limit": 10, "offset": 0})
    resp.raise_for_status()
    songs = ((resp.json() or {}).get("result") or {}).get("songs") or []
    scored = []
    for s in songs:
        cost = _match_cost(q, s.get("name") or "", [a.get("name") or "" for a in s.get("artists") or []],
                           (s.get("duration") or 0) / 1000)
        if cost is not None:
            scored.append((cost, s))
    if not scored:
        return None
    # The same song is often uploaded several times; try the closest few.
    for _, song in sorted(scored, key=lambda pair: pair[0])[:3]:
        resp = requests.get(f"{NETEASE}/song/lyric", timeout=(4, 12), headers=headers,
                            params={"id": song["id"], "lv": 1})
        resp.raise_for_status()
        data = resp.json() or {}
        if data.get("nolyric") or data.get("pureMusic"):
            return None  # NetEase knows it is instrumental
        raw = (data.get("lrc") or {}).get("lyric") or ""
        lines = [line for line in parse_lrc(raw) if not _NETEASE_CREDIT.match(line["text"])]
        if any("纯音乐" in line["text"] for line in lines[:3]):  # "instrumental, enjoy"
            return None
        if any(line["text"] for line in lines):
            return {"lines": _collapse_blanks(lines)}
    return None


SOURCES = (
    ("LRCLIB", _lrclib),
    ("YouTube Music", _ytmusic),
    ("NetEase", _netease),
)


# --- public entry point ---------------------------------------------------

def _query(track: dict) -> dict:
    title, artist = clean_query(track.get("title") or "", track.get("artist") or "")
    artists = _artists(artist)
    # LRCLIB and the search boxes match best on the main artist alone.
    primary = re.split(r"\s*,\s*|\s+feat\.?\s+|\s+&\s+", artist)[0] if artist else ""
    return {
        "title": title,
        "artist": artist,
        "artists": artists,
        "primary": primary,
        "album": track.get("album") or "",
        "duration_s": round((track.get("duration_ms") or 0) / 1000),
    }


def _fresh(hit: dict) -> bool:
    if hit.get("kind") == "synced":
        return True
    return time.time() - float(hit.get("checked") or 0) < RETRY_MISS_S


def fetch(track: dict) -> dict:
    """Return {'kind': 'synced'|'plain'|'none', 'lines': [...], 'text': str, 'source': str}."""
    track_id = track.get("id") or ""
    with _lock:
        hit = _memo.get(track_id)
    if hit is not None and _fresh(hit):
        return hit

    cache_file = _cache_path(track_id)
    if hit is None and cache_file.exists():
        try:
            hit = json.loads(cache_file.read_text("utf-8"))
            if _fresh(hit):
                with _lock:
                    _memo[track_id] = hit
                return hit
        except Exception:
            pass

    q = _query(track)
    result = {"kind": "none", "lines": [], "text": "", "source": ""}
    plain = None
    failed = False
    for name, source in SOURCES:
        if time.time() < _down_until.get(name, 0):
            continue
        try:
            found = source(q)
        except (requests.ConnectionError, requests.Timeout):
            _down_until[name] = time.time() + DOWN_FOR_S
            failed = True
            continue
        except Exception:
            failed = True
            continue
        if found and found.get("lines"):
            result = {"kind": "synced", "lines": found["lines"], "text": "", "source": name}
            break
        if found and found.get("text") and plain is None:
            plain = {"kind": "plain", "lines": [], "text": found["text"], "source": name}
    if result["kind"] == "none" and plain:
        result = plain
    result["checked"] = time.time()

    # A source that errored might have had synced lyrics: do not remember a
    # lesser result, so the next play tries again.
    if result["kind"] == "synced" or not failed:
        config.LYRICS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            cache_file.write_text(json.dumps(result), "utf-8")
        except Exception:
            pass
        with _lock:
            _memo[track_id] = result
    return result
