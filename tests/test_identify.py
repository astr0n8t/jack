from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import error, parse

from jack.config import Config
from jack.identify import identify_disc, match_code, parse_disc_title, parse_match_code, parse_work_reference
from jack.library import library_path, safe_name
from jack.ripper import VIDEO_TRACK_SCAN_SOURCE, JobRunner
from jack.store import StateStore, parse_metadata
from jack.tvdb import TvdbClient, TvdbError
from jack.web import _apply_match_edits, _tvdb_override, render_page

SHOW = 100
OTHER_SHOW = 200
DUNE_1984, DUNE_2021 = 1984, 2021


def _episodes(series: int, order: str) -> list[dict]:
    rows = [
        {"id": series * 1000 + season * 100 + number, "seasonNumber": season, "number": number,
         "name": f"Episode {season}x{number}", "runtime": 45}
        for season in (0, 1, 2) for number in range(1, 9)
    ]
    if order not in ("official", "dvd", "eng"):
        raise AssertionError(f"unexpected episode order {order}")
    if order == "dvd":  # The disc has the first two episodes swapped.
        for row in rows:
            if row["number"] in (1, 2):
                row["number"] = 3 - row["number"]
    return rows


class FakeTvdb(TvdbClient):
    """TvdbClient answering from canned API payloads."""

    def __init__(self) -> None:
        super().__init__("key", "pin")
        self.requests: list[str] = []

    def _request(self, path, *, token=None, body=None):
        self.requests.append(path)
        if path == "/login":
            assert body == {"apikey": "key", "pin": "pin"}
            return {"data": {"token": "t"}}
        assert token == "t"
        url = parse.urlparse(path)
        query = dict(parse.parse_qsl(url.query))
        parts = url.path.strip("/").split("/")
        data = self._data(parts, query)
        if data is None:
            raise error.HTTPError(path, 404, "missing", {}, io.BytesIO())
        return {"data": data, "links": {"next": None}}

    def _data(self, parts, query):
        works = {
            ("series", SHOW): {"id": SHOW, "name": "Beispiel: Show", "year": "2008"},
            ("series", OTHER_SHOW): {"id": OTHER_SHOW, "name": "Other Show", "year": "1999"},
            ("movies", DUNE_1984): {"id": DUNE_1984, "name": "Dune", "year": "1984", "runtime": 137,
                                    "remoteIds": [{"id": "tt0087182", "sourceName": "IMDB"},
                                                  {"id": "841", "sourceName": "TheMovieDB.com"}]},
            ("movies", DUNE_2021): {"id": DUNE_2021, "name": "Dune", "year": "2021", "runtime": 155},
        }
        if parts == ["search"]:
            key = "movies" if query["type"] == "movie" else "series"
            return [{"tvdb_id": str(work["id"]), "name": work["name"], "year": work["year"],
                     "translations": {"eng": "Example: Show"} if work["id"] == SHOW else None}
                    for (kind, _), work in works.items() if kind == key]
        if parts[1] == "slug":
            return {"id": SHOW} if parts[2] == "example-show" else None
        if parts[0] == "episodes":
            return {"id": int(parts[1]), "seriesId": int(parts[1]) // 1000}
        work = works.get((parts[0], int(parts[1])))
        if work is None or parts[2:] in ([], ["extended"]):
            return work
        if parts[2] == "translations":
            return {"name": "Example: Show"} if work["id"] == SHOW else None
        if parts[2] == "episodes" and len(parts) == 4:
            return {"episodes": _episodes(work["id"], parts[3])}
        return None


def track(track_id: int, minutes: int, size: int | None = None) -> dict:
    return {"id": track_id, "name": f"Title_t{track_id:02d}.mkv",
            "duration": f"{minutes // 60}:{minutes % 60:02d}:0{track_id % 10}",
            "filesize_bytes": size or minutes * 1000 + track_id}


def codes(result: dict) -> dict[str, str]:
    return {key: match_code(match, result["tvdb"]) for key, match in result["track_matches"].items()}


class TitleParsingTests(unittest.TestCase):
    def check(self, text, query, season=None, disc=None, year=""):
        self.assertEqual(parse_disc_title(text), {"query": query, "season": season, "disc": disc, "year": year})

    def test_common_labels(self) -> None:
        self.check("BREAKING_BAD_S1_D2", "BREAKING BAD", 1, 2)
        self.check("BREAKING BAD S01D02", "BREAKING BAD", 1, 2)
        self.check("The Wire: The Complete Third Season Disc 4", "The Wire", 3, 4)
        self.check("Breaking Bad: Season 2 - Disc 1", "Breaking Bad", 2, 1)
        self.check("FRIENDS_SEASON10_DISC1", "FRIENDS", 10, 1)
        self.check("Dune (1984)", "Dune", year="1984")
        self.check("DVD_VIDEO", "")

    def test_title_words_are_not_mistaken_for_markers(self) -> None:
        self.check("D2 THE MIGHTY DUCKS", "D2 THE MIGHTY DUCKS")
        self.check("A Complete Unknown", "A Complete Unknown")
        self.check("APOLLO 13", "APOLLO 13")
        self.check("2001 A SPACE ODYSSEY", "2001 A SPACE ODYSSEY")


class IdentifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = FakeTvdb()

    def identify(self, title, tracks, jobs=(), override=None, **extra):
        return identify_disc(self.client, {"title": title, "makemkv_tracks": tracks, **extra}, list(jobs), override)

    def test_episodes_extras_play_all_and_duplicates(self) -> None:
        tracks = [track(0, 135), track(1, 44), track(2, 45), track(3, 46), track(4, 8)]
        tracks.append(dict(tracks[1], id=5))
        result = self.identify("EXAMPLE_SHOW_S2_D1", tracks)
        self.assertEqual(codes(result), {"1": "S02E01", "2": "S02E02", "3": "S02E03", "4": "extra"})
        self.assertEqual(result["selected_tracks"], [1, 2, 3, 4])
        self.assertEqual(result["tvdb"]["id"], SHOW)

    def test_double_length_episode(self) -> None:
        result = self.identify("EXAMPLE SHOW S1 D1", [track(0, 88), track(1, 44), track(2, 43), track(3, 44)])
        self.assertEqual(codes(result), {"0": "S01E01-E02", "1": "S01E03", "2": "S01E04", "3": "S01E05"})

    def test_second_disc_continues_after_first(self) -> None:
        first = [track(0, 44), track(1, 45), track(2, 46)]
        done = {"makemkv_tracks": first} | self.identify("EXAMPLE SHOW S1 D1", first)
        done["selected_tracks"] = [0, 1]
        second = [track(0, 41), track(1, 42), track(2, 43)]
        result = self.identify("EXAMPLE SHOW S1 D2", second, [done])
        self.assertEqual(codes(result)["0"], "S01E03")
        estimated = self.identify("EXAMPLE SHOW S1 D2", second)
        self.assertEqual(codes(estimated)["0"], "S01E04")
        self.assertIn("estimated", estimated["tvdb"]["note"])
        # Putting the first disc back in finds the same episodes again.
        again = self.identify("EXAMPLE SHOW S1 D1", first, [done])
        self.assertEqual(codes(again)["0"], "S01E01")

    def test_dvd_order_is_named_in_aired_order(self) -> None:
        result = self.identify("EXAMPLE SHOW S1 D1", [track(0, 44), track(1, 45), track(2, 46)],
                               override={"order": "dvd"})
        self.assertEqual(codes(result), {"0": "S01E02", "1": "S01E01", "2": "S01E03"})

    def test_runtime_tells_remakes_apart(self) -> None:
        for minutes, year in ((136, "1984"), (155, "2021")):
            result = self.identify("DUNE", [track(0, minutes), track(1, 12)])
            self.assertEqual(result["tvdb"]["year"], year)
            self.assertEqual(codes(result), {"0": "movie", "1": "extra"})

    def test_override_by_id_with_start(self) -> None:
        tracks = [track(0, 44), track(1, 45)]
        result = self.identify("GARBAGE", tracks, override={"kind": "series", "id": OTHER_SHOW, "season": 2, "start": 5})
        self.assertEqual(codes(result), {"0": "S02E05", "1": "S02E06"})
        # A rescan of the disc keeps the override.
        rescanned = self.identify("GARBAGE", tracks, tvdb=result["tvdb"])
        self.assertEqual(codes(rescanned), codes(result))
        with self.assertRaises(ValueError):
            self.identify("X", tracks, override={"kind": "series", "id": SHOW, "season": 1, "start": 99})

    def test_poor_match_is_not_used(self) -> None:
        result = self.identify("QWERTYUIOP", [track(0, 100)])
        self.assertIn("No TVDB match", result["tvdb"]["error"])
        self.assertEqual(result["track_matches"], {})
        self.assertEqual(result["selected_tracks"], [0])

    def test_match_codes(self) -> None:
        tvdb = self.client.series(SHOW)
        for code in ("S01E03", "S01E03-E04", "extra", f"movie:{DUNE_1984}", f"series:{OTHER_SHOW} S02E01"):
            self.assertEqual(match_code(parse_match_code(self.client, code, tvdb), tvdb), code)
        for text in (str(SHOW * 1000 + 203), f"https://thetvdb.com/series/example-show/episodes/{SHOW * 1000 + 203}"):
            self.assertEqual(match_code(parse_match_code(self.client, text, tvdb), tvdb), "S02E03")
        for text in ("nonsense", "S01E99", "movie"):
            with self.assertRaises(ValueError):
                parse_match_code(self.client, text, tvdb)

    def test_work_references(self) -> None:
        read = lambda text, kind="": parse_work_reference(self.client, text, kind)  # noqa: E731
        self.assertEqual(read("series:5"), ("series", 5))
        self.assertEqual(read("5", "movie"), ("movie", 5))
        self.assertEqual(read("https://thetvdb.com/series/example-show"), ("series", SHOW))
        for text in ("5", "https://example.com/series/example-show"):
            with self.assertRaises(ValueError):
                read(text)


class ClientTests(unittest.TestCase):
    def test_expired_token_logs_in_again_once(self) -> None:
        client = TvdbClient("key")
        expired = error.HTTPError("", 401, "", {}, io.BytesIO())
        with mock.patch.object(client, "_request", side_effect=[
                {"data": {"token": "a"}}, expired, {"data": {"token": "b"}}, {"data": {"id": 1}}]):
            self.assertEqual(client._get("/series/1"), {"data": {"id": 1}})
        with mock.patch.object(client, "_request", side_effect=OSError("down")):
            with self.assertRaises(TvdbError):
                client._get("/series/1")


class NamingTests(unittest.TestCase):
    def test_paths(self) -> None:
        client = FakeTvdb()
        show, movie = client.series(SHOW), client.movie(DUNE_1984)
        folder = "Example - Show (2008) [tvdbid-100]"
        path = lambda text, work, number=1: str(library_path(parse_match_code(client, text, work), number))  # noqa: E731
        self.assertEqual(path("S01E03", show), f"shows/{folder}/Season 01/Example - Show S01E03 Episode 1x3.mkv")
        self.assertEqual(path("S00E01", show), f"shows/{folder}/Season 00/Example - Show S00E01 Episode 0x1.mkv")
        self.assertEqual(path("movie", movie), "movies/Dune (1984) [tmdbid-841]/Dune (1984) [tmdbid-841].mkv")
        self.assertEqual(path("extra", movie, 4), "movies/Dune (1984) [tmdbid-841]/extras/Title 04.mkv")

    def test_titles_that_jellyfin_would_treat_as_extras_are_left_out(self) -> None:
        match = {"kind": "episode", "work_kind": "series", "name": "Show", "season": 1, "episodes": [2]}
        for title, name in (("The Trailer", "Show S01E02.mkv"), ("Sample", "Show S01E02.mkv"),
                            ("Each-Other", "Show S01E02.mkv"), ("The Other", "Show S01E02 The Other.mkv"),
                            ("Trailer Park", "Show S01E02 Trailer Park.mkv")):
            self.assertEqual(library_path(match | {"title": title}, 0).name, name)

    def test_safe_name(self) -> None:
        self.assertEqual(safe_name("Mission: Impossible"), "Mission - Impossible")
        self.assertEqual(safe_name("Face/Off?"), "Face-Off")
        self.assertNotIn("/", safe_name("../../etc"))
        self.assertEqual(safe_name(".."), "")
        self.assertLessEqual(len(safe_name("é" * 300).encode()), 150)


class RipTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.output = self.base / "output"
        self.store = StateStore(self.base / "jack.db")
        self.runner = JobRunner(Config(
            state_dir=self.base, output_dir=self.output, host="", port=0, webhook_url=None,
            webhook_success_url=None, webhook_error_url=None, poll_interval=1), self.store)
        self.runner.tvdb = FakeTvdb()
        self.store.upsert_drive("/dev/sr0", "video", metadata_json='{"title": "EXAMPLE SHOW S1 D1"}')
        self.on_rip = lambda track_id: None
        self.saves = True

    def scan(self) -> None:
        job = self.store.enqueue_job("/dev/sr0", "video", source=VIDEO_TRACK_SCAN_SOURCE)
        with mock.patch("jack.ripper.discover_makemkv_tracks",
                        return_value=[track(0, 44), track(1, 45), track(2, 8)]):
            self.runner._run_job(job)
        self.assertEqual(self.store.get_job(job)["status"], "done")

    def metadata(self) -> dict:
        return json.loads(self.store.get_drive("/dev/sr0")["metadata_json"])

    def rip(self):
        def popen(command, **_kwargs):
            if self.saves:
                Path(command[-1], f"B1_t{command[-2]}.mkv").write_text(command[-2])
            self.on_rip(command[-2])
            process = mock.Mock(returncode=0)
            process.communicate.return_value = ("", None)
            return process

        job = self.store.enqueue_job("/dev/sr0", "video", json.dumps(self.metadata()), source="web")
        with mock.patch("subprocess.Popen", side_effect=popen):
            self.runner._run_job(job)
        return self.store.get_job(job)

    def files(self) -> dict[str, str]:
        return {str(path.relative_to(self.output)): path.read_text()
                for path in self.output.rglob("*") if path.is_file()}

    def test_scan_then_rip_files_for_jellyfin(self) -> None:
        self.scan()
        job = self.rip()
        self.assertEqual(job["status"], "done", job["error"])
        show = "shows/Example - Show (2008) [tvdbid-100]"
        self.assertEqual(job["output_path"], str(self.output / show))
        self.assertEqual(self.files(), {
            f"{show}/Season 01/Example - Show S01E01 Episode 1x1.mkv": "0",
            f"{show}/Season 01/Example - Show S01E02 Episode 1x2.mkv": "1",
            f"{show}/Season 01/extras/Disc 1 Title 02.mkv": "2",
        })
        self.assertEqual(list((self.output / "incomplete").iterdir()), [])
        # Ripping again keeps the existing files.
        self.rip()
        self.assertIn(f"{show}/Season 01/Example - Show S01E01 Episode 1x1 - version 2.mkv", self.files())

    def test_corrections_during_rip_and_unmatched_titles(self) -> None:
        self.scan()

        def correct(track_id: str) -> None:
            if track_id == "1":
                metadata = self.metadata()
                _apply_match_edits(self.runner, metadata, {"match-0": ["S02E07"], "match-1": [""]})
                self.store.set_drive_metadata("/dev/sr0", json.dumps(metadata))

        self.on_rip = correct
        self.rip()
        files = self.files()
        self.assertEqual(files["video/EXAMPLE SHOW S1 D1/B1_t1.mkv"], "1")
        self.assertTrue(any("S02E07" in name for name in files))

    def test_missing_output_is_an_error(self) -> None:
        self.scan()
        self.saves = False
        job = self.rip()
        self.assertEqual(job["status"], "error")
        self.assertIn("saved no file for title 0", job["error"])
        self.assertFalse((self.output / "shows").exists())

    def test_lookup_failure_does_not_fail_scan(self) -> None:
        with mock.patch.object(self.runner.tvdb, "search", side_effect=TvdbError("down")):
            self.scan()
        self.assertEqual(self.metadata()["tvdb"], {"error": "down"})
        self.assertEqual(self.metadata()["selected_tracks"], [0, 1, 2])
        self.assertEqual(self.rip()["status"], "done")
        self.assertIn("video/EXAMPLE SHOW S1 D1/B1_t0.mkv", self.files())

    def test_lookup_does_not_overwrite_changed_disc(self) -> None:
        self.scan()

        def swap(*_args):
            self.store.set_drive_metadata("/dev/sr0", '{"title": "NEW"}')
            return {"tvdb": {}}

        with mock.patch("jack.ripper.identify_disc", side_effect=swap):
            with self.assertRaises(RuntimeError):
                self.runner.identify_drive("/dev/sr0", {})
        self.assertEqual(self.metadata(), {"title": "NEW"})

    def test_web_override_and_page(self) -> None:
        self.scan()
        override = _tvdb_override(self.runner, {"tvdb": [f"movie:{DUNE_2021}"], "season": [""], "start": [""]})
        self.runner.identify_drive("/dev/sr0", override)
        self.assertEqual(self.metadata()["tvdb"]["source"], "override")
        page = render_page(self.store, tvdb_enabled=True).decode()
        self.assertIn(f"value='movie:{DUNE_2021}'", page)
        self.assertIn("name='match-0'", page)
        with self.assertRaises(ValueError):
            _tvdb_override(self.runner, {"season": ["x"]})

    def test_saving_metadata_json_keeps_matches(self) -> None:
        self.scan()
        self.assertEqual(parse_metadata(json.dumps(self.metadata())), self.metadata())


if __name__ == "__main__":
    unittest.main()
