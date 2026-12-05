"""Keeps album art in a small local cache so the renderer can read its pixels.

Art is served from Aurora's own HTTP origin, which keeps the canvas untainted,
so the palette extractor can call getImageData on it.
"""
import threading
from pathlib import Path

from . import config

_lock = threading.Lock()


def _ext(data: bytes) -> str:
    if data[:4] == b"\x89PNG":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:3] == b"GIF":
        return ".gif"
    if data[:2] == b"BM":
        return ".bmp"
    return ".jpg"


def store_bytes(data: bytes, digest: str) -> str:
    """Save image bytes (once) and return their path under our server."""
    if not data or not digest.isalnum():
        return ""
    with _lock:
        config.ART_DIR.mkdir(parents=True, exist_ok=True)
        path = config.ART_DIR / (digest + _ext(data))
        if not path.exists():
            try:
                tmp = path.with_suffix(path.suffix + ".part")
                tmp.write_bytes(data)
                tmp.replace(path)
            except Exception:
                return ""
            _prune()
    return "/art/" + path.name


def _prune(keep: int = 60):
    """Keep the art cache small - drop the least recently used files."""
    try:
        files = sorted(
            (p for p in config.ART_DIR.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep:]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass


def path_for(name: str) -> Path | None:
    """Resolve a /art/<name> request to a file inside the cache directory.

    The check is done on the name rather than by resolving and comparing paths:
    under MSIX/packaged launches Windows redirects %APPDATA% into the package
    LocalCache, and Path.resolve() follows that redirection, so a resolved path
    no longer matches a resolved ART_DIR. Requiring a bare filename component
    is both redirection-proof and enough to stop traversal.
    """
    if (not name or name in (".", "..")
            or "/" in name or "\\" in name or ":" in name):
        return None
    candidate = config.ART_DIR / name
    return candidate if candidate.is_file() else None
