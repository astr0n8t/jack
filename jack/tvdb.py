"""Minimal client for the TheTVDB v4 API."""
from __future__ import annotations

import json
import threading
from urllib import error, parse, request

BASE_URL = "https://api4.thetvdb.com/v4"
TIMEOUT = 15
MAX_EPISODE_PAGES = 20


class TvdbError(RuntimeError):
    pass


class TvdbNotFound(TvdbError):
    pass


def _runtime(record: dict) -> int:
    value = record.get("runtime")
    return value if isinstance(value, int) and value > 0 else 0


class TvdbClient:
    def __init__(self, api_key: str, pin: str | None = None, language: str = "eng"):
        self.api_key = api_key
        self.pin = pin
        self.language = language
        self._token: str | None = None
        self._lock = threading.Lock()

    def _request(self, path: str, *, token: str | None = None, body: dict | None = None) -> dict:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = request.Request(BASE_URL + path, data=data, headers=headers)
        with request.urlopen(req, timeout=TIMEOUT) as response:
            payload = json.loads(response.read())
        return payload if isinstance(payload, dict) else {}

    def _login(self) -> str:
        body = {"apikey": self.api_key}
        if self.pin:
            body["pin"] = self.pin
        token = (self._request("/login", body=body).get("data") or {}).get("token")
        if not token:
            raise TvdbError("TVDB login did not return a token")
        return str(token)

    def _get(self, path: str, **query: object) -> dict:
        if query:
            path += "?" + parse.urlencode(query)
        try:
            for attempt in range(2):
                with self._lock:
                    if self._token is None:
                        self._token = self._login()
                    token = self._token
                try:
                    return self._request(path, token=token)
                except error.HTTPError as exc:
                    if exc.code != 401 or attempt:
                        raise
                    # Tokens expire after a month; log in again once.
                    with self._lock:
                        if self._token == token:
                            self._token = None
        except error.HTTPError as exc:
            if exc.code == 404:
                raise TvdbNotFound(f"TVDB has no record for {path}") from exc
            if exc.code == 401:
                raise TvdbError("TVDB rejected the API key or PIN") from exc
            raise TvdbError(f"TVDB request failed: HTTP {exc.code}") from exc
        except (OSError, ValueError) as exc:
            raise TvdbError(f"TVDB request failed: {exc}") from exc
        raise AssertionError("unreachable")

    def search(self, query: str, kind: str) -> list[dict]:
        """Search for `kind` ("series" or "movie"), best match first."""
        results = []
        for item in self._get("/search", query=query, type=kind, limit=10).get("data") or []:
            if not str(item.get("tvdb_id") or "").isdigit():
                continue
            translated = (item.get("translations") or {}).get(self.language)
            name = translated or item.get("name") or ""
            results.append({
                "kind": kind,
                "id": int(item["tvdb_id"]),
                "name": str(name),
                "year": str(item.get("year") or ""),
                "aliases": [str(alias) for alias in [item.get("name"), *(item.get("aliases") or [])] if alias],
            })
        return results

    def id_from_slug(self, kind: str, slug: str) -> int:
        path = "movies" if kind == "movie" else "series"
        data = self._get(f"/{path}/slug/{parse.quote(slug, safe='')}").get("data") or {}
        if not data.get("id"):
            raise TvdbNotFound(f"TVDB has no {kind} called {slug}")
        return int(data["id"])

    def _translated_name(self, path: str, fallback: object) -> str:
        try:
            data = self._get(f"{path}/translations/{self.language}").get("data") or {}
        except TvdbNotFound:
            data = {}
        return str(data.get("name") or fallback or "")

    def movie(self, movie_id: int) -> dict:
        data = self._get(f"/movies/{movie_id}/extended").get("data") or {}
        tag = f"tvdbid-{movie_id}"
        # Jellyfin identifies movies with TMDB/IMDb out of the box but needs a
        # plugin for TVDB, so prefer those IDs when TVDB knows them.
        remote = {str(item.get("sourceName") or "").lower(): str(item.get("id") or "")
                  for item in data.get("remoteIds") or []}
        for source, value in remote.items():
            if "imdb" in source and value.startswith("tt") and value.isalnum():
                tag = f"imdbid-{value}"
        for source, value in remote.items():
            if "moviedb" in source and value.isdigit():
                tag = f"tmdbid-{value}"
        return {
            "kind": "movie",
            "id": movie_id,
            "name": self._translated_name(f"/movies/{movie_id}", data.get("name")),
            "year": str(data.get("year") or ""),
            "tag": tag,
            "runtime": _runtime(data),
        }

    def series(self, series_id: int) -> dict:
        data = self._get(f"/series/{series_id}").get("data") or {}
        year = str(data.get("year") or data.get("firstAired") or "")[:4]
        return {
            "kind": "series",
            "id": series_id,
            "name": self._translated_name(f"/series/{series_id}", data.get("name")),
            "year": year,
            "tag": f"tvdbid-{series_id}",
        }

    def _episode_pages(self, path: str) -> list[dict]:
        episodes: list[dict] = []
        for page in range(MAX_EPISODE_PAGES):
            payload = self._get(path, page=page)
            data = payload.get("data") or {}
            # The API docs list the translated variant under `series`.
            episodes.extend(data.get("episodes") or (data.get("series") or {}).get("episodes") or [])
            if not (payload.get("links") or {}).get("next"):
                break
        return episodes

    def episodes(self, series_id: int, order: str = "official") -> list[dict]:
        """All episodes of a series, sorted, numbered using `order`.

        "official" is aired order. TVDB's "default" is whatever order the
        series prefers, which is not always how Jellyfin numbers it.
        """
        path = f"/series/{series_id}/episodes/{order}"
        try:
            names = {item.get("id"): item.get("name")
                     for item in self._episode_pages(f"{path}/{self.language}")}
        except TvdbNotFound:
            names = {}
        result = []
        for item in self._episode_pages(path):
            if item.get("seasonNumber") is None or item.get("number") is None:
                continue
            result.append({
                "id": int(item["id"]),
                "season": int(item["seasonNumber"]),
                "number": int(item["number"]),
                "name": str(names.get(item["id"]) or item.get("name") or ""),
                "runtime": _runtime(item),
            })
        return sorted(result, key=lambda item: (item["season"], item["number"]))

    def episode_series_id(self, episode_id: int) -> int:
        data = self._get(f"/episodes/{episode_id}").get("data") or {}
        if not data.get("seriesId"):
            raise TvdbNotFound(f"TVDB has no episode {episode_id}")
        return int(data["seriesId"])
