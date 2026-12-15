"""A song's full artist credits, looked up on YouTube Music.

Windows only knows what the player hands it, and most players (the Spotify
app included) hand over just the main artist. So the featured artists come
from the song's own listing rather than from its title, which often does not
mention them at all ("Die With A Smile" is Lady Gaga and Bruno Mars).
"""
import re
import threading

from . import lyrics

# Listings whose match is this much worse than the best one are left out.
MAX_EXTRA_COST = 3.0

# Now and then YouTube Music answers with the songs' upload channels
# ("Queen - Topic") instead of their credits, and such an answer leaves out
# the featured artists.
_TOPIC = re.compile(r"\s*-\s*Topic$", re.I)

_lock = threading.Lock()
_memo: dict[tuple, str] = {}


def _squash(name: str) -> str:
    return re.sub(r"\W+", "", lyrics._fold(name))


def _names(song: dict) -> list[str]:
    """A listing's artists, without any " - Topic" channel suffix."""
    return [_TOPIC.sub("", a.get("name") or "").strip() for a in song.get("artists") or []]


def _channel_answer(scored: list) -> bool:
    return any(_TOPIC.search(a.get("name") or "")
               for _, song in scored for a in song.get("artists") or [])


def lookup(track: dict) -> str:
    """The full artist line ("A, B, C"), or "" when the song cannot be found.

    The same song is often listed more than once - an album version crediting
    "Queen" alone, a single crediting "Queen, David Bowie" - so the artists of
    every listing that matches the track are merged, closest listing first.
    Network errors propagate, so the caller can try again later.
    """
    key = (track.get("title") or "", track.get("artist") or "",
           round((track.get("duration_ms") or 0) / 2000))
    with _lock:
        if key in _memo:
            return _memo[key]

    q = lyrics._query(track)
    names: list[str] = []
    complete = True
    if q["title"] and q["artists"]:
        scored = lyrics.ytm_songs(q)
        if _channel_answer(scored):
            # Ask once more, as a new visitor; if the answer is still channels,
            # use it for now but look again next time the song plays.
            lyrics.drop_client()
            scored = lyrics.ytm_songs(q)
            complete = not _channel_answer(scored)
        # Only listings that credit an artist the player reported, by exactly
        # that name: a tribute act whose name merely contains it ("QUEENWAYS"
        # for "Queen") is a different artist.
        reported = {_squash(a) for a in q["artists"] + q["artist"].split(", ") + [q["artist"]]}
        reported.discard("")
        scored = [(cost, song) for cost, song in scored
                  if any(_squash(n) in reported for n in _names(song))]
        if scored:
            best = scored[0][0]
            seen = set()
            for cost, song in scored:
                if cost > best + MAX_EXTRA_COST:
                    break
                # Without a length, a solo version and a remix with guests
                # look alike: trust only the closest listing then.
                if names and not q["duration_s"]:
                    break
                for name in _names(song):
                    if name and name.casefold() not in seen:
                        seen.add(name.casefold())
                        names.append(name)

    if names:
        # Never lose an artist the player did report, unless it is the same
        # name spelt differently ("TheWeekndVEVO" is "The Weeknd").
        have = [_squash(n) for n in names]
        for reported in q["artist"].split(", "):
            r = _squash(reported)
            if r and not any(r == h or (min(len(r), len(h)) >= 3 and (r in h or h in r)) for h in have):
                names.append(reported.strip())
                have.append(r)

    result = ", ".join(names)
    if complete:
        with _lock:
            if len(_memo) > 500:
                _memo.clear()
            _memo[key] = result
    return result
