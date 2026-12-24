"""Jellyfin-compatible naming and filing of finished rips.

A track match is a self-contained dict: `kind` (episode, movie or extra),
`name`, `year` and `tag` of the show/movie, plus the `season`, `episodes` and
`title` of episodes.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

MOVIES_DIR = "movies"
SHOWS_DIR = "shows"
MAX_NAME_BYTES = 150
# Jellyfin files anything with a name ending like this as an extra.
EXTRA_SUFFIX = re.compile(
    r"(?:[-._ ](?:trailer|sample)|-(?:scene|clip|interview|behindthescenes|deleted|deletedscene|"
    r"featurette|short|other|extra))$", re.I)


def safe_name(text: object) -> str:
    """Make `text` safe to use as one path component on any filesystem."""
    value = re.sub(r"[\x00-\x1f]", " ", str(text))
    value = re.sub(r":\s+", " - ", value)
    value = re.sub(r"[:/\\|]", "-", value)
    value = re.sub(r'[<>"?*]', "", value)
    value = " ".join(value.split())
    value = value.encode()[:MAX_NAME_BYTES].decode(errors="ignore")
    return value.strip(" .")


def work_folder(match: dict) -> str:
    name = safe_name(match.get("name") or "Unknown") or "Unknown"
    year = str(match.get("year") or "")
    if year.isdigit() and not name.endswith(f"({year})"):
        name += f" ({year})"
    tag = safe_name(match.get("tag") or "")
    return f"{name} [{tag}]" if tag else name


def episode_code(match: dict) -> str:
    episodes = match.get("episodes") or []
    code = f"S{int(match.get('season') or 0):02d}E{int(episodes[0]):02d}"
    if len(episodes) > 1:
        code += f"-E{int(episodes[-1]):02d}"
    return code


def library_path(match: dict, track_id: int, suffix: str = ".mkv") -> Path:
    """Path of a matched track, relative to the output directory."""
    work = work_folder(match)
    series = match.get("work_kind") == "series"
    if match["kind"] == "movie":
        return Path(MOVIES_DIR, work, work + suffix)
    base = Path(SHOWS_DIR if series else MOVIES_DIR, work)
    if series:
        base /= f"Season {int(match.get('season') or 0):02d}"
    if match["kind"] == "episode":
        show = safe_name(match.get("name") or "Unknown") or "Unknown"
        title = safe_name(match.get("title") or "")
        name = f"{show} {episode_code(match)}"
        if title and not EXTRA_SUFFIX.search(f" {title}"):
            name += f" {title}"
        return base / (name + suffix)
    disc = f"Disc {int(match['disc'])} " if match.get("disc") else ""
    return base / "extras" / f"{disc}Title {track_id:02d}{suffix}"


def move_into_place(source: Path, target: Path) -> Path:
    """Move `source` to `target` without ever replacing an existing file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target
    version = 2
    while candidate.exists():
        # Jellyfin groups "<name> - <label>" files as versions of one item.
        candidate = target.with_name(
            f"{target.stem} - version {version}{target.suffix}")
        version += 1
    shutil.move(str(source), str(candidate))
    return candidate
