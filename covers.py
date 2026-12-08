"""Save playlist covers as image files. YouTube Music has no way for apps to set them."""
import re

import requests

import config
from common import bar, say
from store import Store

_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)", re.I)  # names Windows does not allow


def file_name(name: str, taken: set[str]) -> str:
    """A name Windows accepts, different from those in `taken` (lower case)."""
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:100].strip(" .") or "playlist"
    if _RESERVED.match(base):
        base = f"_{base}"
    result, n = base, 1
    while result.lower() in taken:
        n += 1
        result = f"{base} ({n})"
    return result


def save_covers(store: Store, playlists: list[dict], full: bool = False) -> None:
    """Download covers that are not in the covers folder yet. A failed one is tried again next run."""
    saved = store.covers()
    todo = []
    for p in playlists:
        have = saved.get(p["id"])
        if p.get("images") and (full or not have or not (config.COVERS / have).exists()):
            todo.append(p)
    if not todo:
        return
    config.COVERS.mkdir(exist_ok=True)
    failed = 0
    for p in bar(todo, "Saving covers"):
        try:
            reply = requests.get(p["images"][0]["url"], timeout=30)  # Spotify lists the largest first
            reply.raise_for_status()
            ending = _TYPES.get(reply.headers.get("Content-Type", "").split(";")[0].strip())
            if not ending:
                raise ValueError("not an image")
            old = saved.pop(p["id"], None)
            taken = {name.rsplit(".", 1)[0].lower() for name in saved.values()}
            name = file_name(p.get("name") or "", taken) + ending
            (config.COVERS / name).write_bytes(reply.content)
            if old and old.lower() != name.lower():
                (config.COVERS / old).unlink(missing_ok=True)
            saved[p["id"]] = name
            store.set_cover(p["id"], name)
        except (requests.RequestException, ValueError, KeyError, OSError):
            failed += 1
    if failed:
        say(f"  {failed} covers could not be saved. They are tried again on the next run.")
