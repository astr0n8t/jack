"""Guess which show, movie and episodes the titles of a video disc are."""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from statistics import median
from typing import Iterable, Mapping
from urllib.parse import urlparse

from .library import episode_code
from .tvdb import TvdbClient, TvdbError

MIN_SIMILARITY = 0.6
MAX_MOVIE_LOOKUPS = 5
ORDERS = ("official", "dvd")
ORDINALS = {word: number for number, word in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(), 1)}

SEASON_PATTERNS = (
    re.compile(r"\b(?:season|series|saison|staffel)[\s._-]*0*(\d{1,2})(?!\d)", re.I),
    re.compile(r"\b(?:the\s+)?(?:complete\s+)?(" + "|".join(ORDINALS) + r")\s+(?:season|series)\b", re.I),
    re.compile(r"\bs0*(\d{1,2})(?=\b|d(?:isc|isk|vd)?[\s._-]*\d)", re.I),
)
DISC_PATTERN = re.compile(r"(?:\b|(?<=\d))(?:disc|disk|dvd|cd|d)[\s._-]*0*(\d{1,2})\b", re.I)
NOISE_PATTERN = re.compile(
    r"\b(?:widescreen|fullscreen|full screen|16x9|4x3|ntsc|bluray|blu-ray|uhd|4k|dvd|"
    r"special edition|the complete series|the complete collection|complete series|(?:the )?complete$)",
    re.I)
GENERIC_TITLES = {"", "dvd video", "dvdvideo", "dvd", "bluray", "logical volume id", "video", "disc", "bdrom", "bd rom"}


def parse_disc_title(text: object) -> dict[str, object]:
    """Split a disc label into a search query, season, disc and year."""
    value = " ".join(re.sub(r"[_\t]+", " ", str(text or "")).split())
    info: dict[str, object] = {"query": "", "season": None, "disc": None, "year": ""}
    cuts = [len(value)]
    for pattern in SEASON_PATTERNS:
        found = pattern.search(value)
        # A marker at the very start is part of the title ("Series 7").
        if found and found.start() > 0:
            raw = found.group(1).lower()
            info["season"] = ORDINALS.get(raw) or int(raw)
            cuts.append(found.start())
            break
    for found in DISC_PATTERN.finditer(value):
        if found.start() > 0:
            info["disc"] = int(found.group(1))
            cuts.append(found.start())
            break
    query = value[:min(cuts)]
    year = re.search(r"\((\d{4})\)", query)
    if year and year.start() > 0:
        info["year"] = year.group(1)
        query = query[:year.start()]
    for found in reversed(list(NOISE_PATTERN.finditer(query.rstrip(" -:.,([")))):
        if found.start() > 0:
            query = query[:found.start()] + query[found.end():]
    query = " ".join(query.split()).strip(" -:.,([")
    info["query"] = "" if query.lower() in GENERIC_TITLES else query
    return info


def track_seconds(track: Mapping[str, object]) -> int:
    parts = str(track.get("duration") or "").split(":")
    if not parts or not all(part.isdigit() for part in parts):
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def fingerprint(tracks: object) -> list[tuple]:
    if not isinstance(tracks, list):
        return []
    return [(track.get("id"), track.get("duration"), track.get("filesize_bytes"))
            for track in tracks if isinstance(track, dict)]


def _similarity(query: str, names: Iterable[str]) -> float:
    def squash(text: str) -> str:
        text = re.sub(r"\(\d{4}\)", "", text.lower()).replace("&", "and")
        return re.sub(r"^the(?=.)", "", re.sub(r"[\W_]+", "", text))

    wanted = squash(query)
    return max((SequenceMatcher(None, wanted, squash(name)).ratio() for name in names if squash(name)), default=0.0)


def redundant_tracks(tracks: list[dict]) -> set[int]:
    """IDs of exact duplicates and "play all" titles."""
    redundant: set[int] = set()
    seen: set[tuple] = set()
    for track in tracks:
        size = track.get("filesize_bytes")
        key = (track_seconds(track), size)
        if size and key in seen:
            redundant.add(track["id"])
        seen.add(key)
    remaining = [track for track in tracks if track["id"] not in redundant]
    if len(remaining) >= 3:
        longest = max(remaining, key=track_seconds)
        others = [track_seconds(track) for track in remaining if track is not longest]
        # Only titles of episode-like, comparable length can make up a "play
        # all"; a movie is not the sum of its bonus features.
        parts = [length for length in others if length >= 0.5 * max(others)]
        if len(parts) >= 2 and max(others) > 0 and abs(track_seconds(longest) - sum(parts)) <= 0.05 * sum(parts):
            redundant.add(longest["id"])
    return redundant


def looks_like_series(tracks: list[dict]) -> bool:
    lengths = sorted((track_seconds(track) for track in tracks), reverse=True)
    lengths = [length for length in lengths if length >= 15 * 60]
    if len(lengths) < 2:
        return False
    similar = [length for length in lengths if length >= 0.7 * lengths[0]]
    if len(similar) >= 3:
        return lengths[0] < 80 * 60
    return len(similar) == 2 and lengths[0] < 65 * 60


def _pick_movie(client: TvdbClient, candidates: list[dict], tracks: list[dict], year: str) -> dict:
    """Use the length of the main title to tell remakes apart."""
    longest = max((track_seconds(track) for track in tracks), default=0) / 60
    best, best_score = None, 0.0
    for candidate in candidates[:MAX_MOVIE_LOOKUPS]:
        movie = client.movie(candidate["id"])
        score = candidate["score"]
        if movie["runtime"] and longest:
            score -= min(abs(movie["runtime"] - longest) / longest, 1.0) * 0.5
        else:
            score -= 0.1
        if year and movie["year"] == year:
            score += 0.2
        if best is None or score > best_score:
            best, best_score = movie, score
    assert best is not None
    return best


def _match_base(work: dict) -> dict:
    return {key: work[key] for key in ("id", "name", "year", "tag")} | {"work_kind": work["kind"]}


def episode_match(work: dict, episodes: list[dict]) -> dict:
    return _match_base(work) | {
        "kind": "episode",
        "season": episodes[0]["season"],
        "episodes": [episode["number"] for episode in episodes],
        "episode_ids": [episode["id"] for episode in episodes],
        "title": " + ".join(episode["name"] for episode in episodes if episode["name"]),
    }


def movie_match(work: dict) -> dict:
    return _match_base(work) | {"kind": "movie"}


def extra_match(work: dict, season: object = None, disc: object = None) -> dict:
    match = _match_base(work) | {"kind": "extra"}
    if work["kind"] == "series":
        match["season"] = int(season or 0)
    if disc:
        match["disc"] = disc
    return match


def match_code(match: object, tvdb: object) -> str:
    """The editable text shown for a match; `parse_match_code` reverses it."""
    if not isinstance(match, dict) or not match.get("kind"):
        return ""
    same = isinstance(tvdb, dict) and match.get("id") == tvdb.get("id") and match.get("work_kind") == tvdb.get("kind")
    if match["kind"] == "episode":
        return ("" if same else f"series:{match['id']} ") + episode_code(match)
    if match["kind"] == "movie":
        return "movie" if same else f"movie:{match['id']}"
    return "extra"


def parse_match_code(client: TvdbClient, text: str, tvdb: object) -> dict | None:
    """Turn a per-track override into a match. Returns None for no match."""
    text = text.strip()
    if not text:
        return None
    tvdb = tvdb if isinstance(tvdb, dict) and tvdb.get("id") else None
    lowered = text.lower()
    if lowered == "extra":
        if tvdb is None:
            raise ValueError("Set the show or movie before marking tracks as extras")
        return extra_match(tvdb, tvdb.get("season"), tvdb.get("disc"))
    if lowered == "movie":
        if tvdb is None or tvdb["kind"] != "movie":
            raise ValueError("The disc is not matched to a movie; use movie:<tvdb id>")
        return movie_match(tvdb)
    found = re.fullmatch(r"movie:\s*(\d+)", lowered)
    if found:
        return movie_match(client.movie(int(found.group(1))))
    found = re.fullmatch(r"(?:episode:\s*)?(\d+)", lowered)
    episode_url = re.search(r"thetvdb\.com/series/[^/]+/episodes/(\d+)", lowered)
    if found or episode_url:
        episode_id = int((found or episode_url).group(1))
        series_id = client.episode_series_id(episode_id)
        chosen = [episode for episode in client.episodes(series_id) if episode["id"] == episode_id]
        if not chosen:
            raise ValueError(f"TVDB episode {episode_id} has no aired season/episode number")
        return episode_match(client.series(series_id), chosen)
    if "thetvdb.com/movies/" in lowered:
        kind, work_id = parse_work_reference(client, text, "")
        return movie_match(client.movie(work_id))
    found = re.fullmatch(r"(?:series:\s*(\d+)\s+)?s(\d+)\s*e(\d+)(?:\s*-?\s*e(\d+))?", lowered)
    if not found:
        raise ValueError(
            f"Cannot read match '{text}'; use S01E02, S01E02-E03, movie, extra, a TVDB episode id, "
            "movie:<id> or series:<id> S01E02")
    if found.group(1):
        work = client.series(int(found.group(1)))
    elif tvdb is not None and tvdb["kind"] == "series":
        work = tvdb
    else:
        raise ValueError("The disc is not matched to a show; use series:<tvdb id> S01E02")
    season, first = int(found.group(2)), int(found.group(3))
    last = int(found.group(4) or first)
    chosen = [episode for episode in client.episodes(work["id"])
              if episode["season"] == season and first <= episode["number"] <= last]
    if last < first or len(chosen) != last - first + 1:
        raise ValueError(f"TVDB has no {text.upper()} for {work['name']}")
    return episode_match(work, chosen)


def parse_work_reference(client: TvdbClient, text: str, kind: str) -> tuple[str, int]:
    """Read a TVDB id, `series:<id>`, `movie:<id>` or thetvdb.com URL."""
    text = text.strip()
    found = re.fullmatch(r"(?:(series|movie):\s*)?(\d+)", text, re.I)
    if found:
        kind = (found.group(1) or kind).lower()
        if not kind:
            raise ValueError("Choose show or movie for this TVDB id")
        return kind, int(found.group(2))
    url = urlparse(text if "//" in text else f"https://{text}")
    parts = [part for part in url.path.split("/") if part]
    if (url.hostname or "").endswith("thetvdb.com") and len(parts) >= 2 and parts[0] in ("series", "movies"):
        kind = "movie" if parts[0] == "movies" else "series"
        return kind, client.id_from_slug(kind, parts[1])
    raise ValueError(f"'{text}' is not a TVDB id or thetvdb.com series/movie URL")


def _find_work(client: TvdbClient, query: str, kind: str, forced: bool, tracks: list[dict],
               year: str) -> tuple[dict, list[dict]]:
    found: list[dict] = []
    other = "movie" if kind == "series" else "series"
    for search_kind in (kind,) if forced else (kind, other):
        for item in client.search(query, search_kind):
            item["score"] = _similarity(query, [item["name"], *item["aliases"]])
            if year and item["year"] == year:
                item["score"] += 0.1
            if search_kind != kind:
                item["score"] -= 0.15
            found.append(item)
    # The sort is stable, so TVDB's own relevance order breaks ties.
    found.sort(key=lambda item: -item["score"])
    candidates = [{key: item[key] for key in ("kind", "id", "name", "year")} for item in found[:10]]
    good = [item for item in found if item["score"] >= MIN_SIMILARITY]
    if not good:
        return {}, candidates
    if good[0]["kind"] == "series":
        return client.series(good[0]["id"]), candidates
    # Only titles about as similar as the best one compete on length.
    close = [item for item in good if item["kind"] == "movie" and item["score"] >= good[0]["score"] - 0.1]
    return _pick_movie(client, close, tracks, year), candidates


def _match_movie(work: dict, tracks: list[dict], disc: object) -> dict[str, dict]:
    usable = [track for track in tracks if track_seconds(track)] or tracks
    runtime = (work.get("runtime") or 0) * 60
    longest = max(usable, key=track_seconds)
    main = min(usable, key=lambda track: abs(track_seconds(track) - runtime)) if runtime else longest
    if runtime and abs(track_seconds(main) - runtime) > 0.15 * runtime:
        main = longest
    length = track_seconds(main)
    # A bonus disc has nothing that is long enough to be the movie.
    has_main = not runtime or not length or length >= 0.6 * runtime
    matches = {}
    for track in tracks:
        is_movie = has_main and (track is main or (length and track_seconds(track) >= 0.8 * length))
        matches[str(track["id"])] = movie_match(work) if is_movie else extra_match(work, disc=disc)
    return matches


def _episode_tracks(tracks: list[dict], expected: float) -> list[dict]:
    lengths = [track_seconds(track) for track in tracks]
    if not any(lengths):
        return tracks
    if not expected:
        expected = median([length for length in lengths if length >= 10 * 60] or lengths)
    # Listed runtimes often include ads, so allow for much shorter titles.
    chosen = [track for track in tracks if 0.55 * expected <= track_seconds(track) <= 2.4 * expected]
    if chosen:
        typical = median(track_seconds(track) for track in chosen)
        chosen = [track for track in chosen if track_seconds(track) >= 0.7 * typical]
    return chosen


def _group_episodes(tracks: list[dict], sequence: list[dict]) -> list[tuple[dict, list[dict]]]:
    """Walk titles and episodes in order, spotting double-length episodes."""
    runtimes = [episode["runtime"] * 60 for episode in sequence if episode["runtime"]]
    expected = median(runtimes) if runtimes else 0
    typical = median(track_seconds(track) for track in tracks) if tracks else 0
    scale = typical / expected if expected and typical else 1.0
    if not 0.6 <= scale <= 1.15:
        scale = 1.0
    position = 0
    result = []
    for track in tracks:
        pair = sequence[position:position + 2]
        if not pair:
            break
        length = track_seconds(track)
        single, double = ((pair[0]["runtime"] * 60 or expected or typical) * scale,
                          sum(ep["runtime"] * 60 or expected or typical for ep in pair) * scale)
        consecutive = len(pair) == 2 and (pair[0]["season"], pair[0]["number"] + 1) == (pair[1]["season"], pair[1]["number"])
        count = 2 if consecutive and length and abs(length - double) < abs(length - single) else 1
        result.append((track, pair[:count]))
        position += count
    return result


def _start_position(sequence: list[dict], count: int, disc: int | None, series_id: int,
                    jobs: list[dict]) -> tuple[int, str]:
    """Where in the season this disc starts, and an explanation if unsure."""
    if disc == 1:
        return 0, ""
    index = {episode["id"]: position for position, episode in enumerate(sequence)}
    ripped = []
    for metadata in jobs:
        tvdb = metadata.get("tvdb")
        if disc and not (isinstance(tvdb, dict) and tvdb.get("disc") == disc - 1):
            continue
        selected = {str(track) for track in metadata.get("selected_tracks") or []}
        for track_id, match in (metadata.get("track_matches") or {}).items():
            if track_id in selected and isinstance(match, dict) and match.get("id") == series_id:
                ripped.extend(index[episode] for episode in match.get("episode_ids") or [] if episode in index)
    if ripped and max(ripped) + 1 < len(sequence):
        return max(ripped) + 1, "continues from previously ripped episodes"
    if disc:
        start = min((disc - 1) * count, max(len(sequence) - count, 0))
        return start, "first episode estimated from the disc number"
    return 0, ""


def _match_series(client: TvdbClient, work: dict, tracks: list[dict], season: int, disc: int | None,
                  start: int | None, order: str, jobs: list[dict]) -> tuple[dict[str, dict], str]:
    aired = client.episodes(work["id"])
    ordered = aired if order == "official" else client.episodes(work["id"], order)
    sequence = [episode for episode in ordered if episode["season"] == season]
    if not sequence:
        listed = "season" if order == "official" else f"{order} order for season"
        raise TvdbError(f"TVDB has no {listed} {season} for {work['name']}")
    numbers = [episode["number"] for episode in sequence]
    if order != "official":
        # Jellyfin numbers episodes in aired order, so the disc order only
        # decides which episode comes next and never how it is named.
        by_id = {episode["id"]: episode for episode in aired}
        pairs = [(number, by_id[episode["id"]]) for number, episode in zip(numbers, sequence) if episode["id"] in by_id]
        numbers = [number for number, _ in pairs]
        sequence = [episode for _, episode in pairs]
    runtimes = [episode["runtime"] * 60 for episode in sequence if episode["runtime"]]
    chosen = _episode_tracks(tracks, median(runtimes) if runtimes else 0)
    note = ""
    if start is not None:
        if start not in numbers:
            raise ValueError(f"{work['name']} season {season} has no episode {start}")
        position = numbers.index(start)
    else:
        position, note = _start_position(sequence, len(chosen), disc, work["id"], jobs)
    matches = {str(track["id"]): episode_match(work, episodes)
               for track, episodes in _group_episodes(chosen, sequence[position:])}
    chosen_ids = {track["id"] for track in chosen}
    for track in tracks:
        # Episode-length titles beyond the end of the season stay unmatched.
        if track["id"] not in chosen_ids:
            matches[str(track["id"])] = extra_match(work, season, disc)
    return matches, note


def identify_disc(client: TvdbClient, metadata: Mapping[str, object], jobs: list[dict],
                  override: Mapping[str, object] | None = None) -> dict[str, object]:
    """Return the `tvdb`, `track_matches` and `selected_tracks` metadata.

    `jobs` is the metadata of earlier rips, newest first. `override` may hold
    kind, id, query, season, start and order as chosen by the user.
    """
    tracks = [track for track in metadata.get("makemkv_tracks") or []
              if isinstance(track, dict) and isinstance(track.get("id"), int)]
    if not tracks:
        raise ValueError("No titles have been scanned for this disc yet")
    if override is None:
        disc_print = fingerprint(tracks)
        for job in jobs:
            if job.get("track_matches") and fingerprint(job.get("makemkv_tracks")) == disc_print:
                return {key: job[key] for key in ("tvdb", "track_matches", "selected_tracks") if key in job}
        previous = metadata.get("tvdb")
        if isinstance(previous, dict) and previous.get("source") == "override":
            override = previous
    choice = dict(override or {})
    # An earlier rip of this very disc must not count as "previous episodes".
    jobs = [job for job in jobs if fingerprint(job.get("makemkv_tracks")) != fingerprint(tracks)]

    parsed = parse_disc_title(choice.get("query") or metadata.get("title"))
    from_title = parse_disc_title(metadata.get("title"))
    label = parse_disc_title(metadata.get("disc_label"))
    season = next((value for value in (choice.get("season"), parsed["season"], from_title["season"], label["season"])
                   if value is not None), None)
    disc = parsed["disc"] or from_title["disc"] or label["disc"]
    query = str(choice.get("query") or parsed["query"] or label["query"])
    # The Blu-ray year is the date the disc was authored, not released.
    year = str(parsed["year"] or ("" if metadata.get("disctype") == "bluray" else metadata.get("year") or ""))
    redundant = redundant_tracks(tracks)
    usable = [track for track in tracks if track["id"] not in redundant]
    forced_kind = str(choice.get("kind") or "")
    kind = forced_kind or ("series" if season is not None or looks_like_series(usable) else "movie")
    order = str(choice.get("order") or "official")

    candidates: list[dict] = list(choice.get("candidates") or [])
    if choice.get("id"):
        work_id = int(str(choice["id"]))
        work = client.movie(work_id) if kind == "movie" else client.series(work_id)
    elif query:
        work, candidates = _find_work(client, query, kind, bool(forced_kind), usable, year)
    else:
        work = {}
    if not work:
        return {
            "tvdb": {"error": f"No TVDB match for '{query}'" if query else "The disc has no usable title",
                     "candidates": candidates},
            "track_matches": {},
            "selected_tracks": [track["id"] for track in tracks],
        }

    tvdb = dict(work) | {"source": "override" if override else "guess", "order": order, "candidates": candidates}
    if disc:
        tvdb["disc"] = disc
    if work["kind"] == "movie":
        matches = _match_movie(work, usable, disc)
    else:
        season = 1 if season is None else int(str(season))
        start = int(str(choice["start"])) if choice.get("start") else None
        tvdb["season"] = season
        if start:
            tvdb["start"] = start
        matches, note = _match_series(client, work, usable, season, disc, start, order, jobs)
        if note:
            tvdb["note"] = note
    return {
        "tvdb": tvdb,
        "track_matches": matches,
        "selected_tracks": [track["id"] for track in usable],
    }
