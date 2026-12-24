from __future__ import annotations

import os
import json
import logging
import subprocess
import tempfile
import threading
import unicodedata
import xml.etree.ElementTree as ET
from csv import reader
from datetime import datetime
from pathlib import Path
from typing import Mapping
from urllib import request

from .config import Config
from .identify import identify_disc
from .library import library_path, move_into_place, safe_name
from .store import StateStore
from .tvdb import TvdbClient

VIDEO_TRACK_SCAN_SOURCE = "video-track-scan"
LOGGER = logging.getLogger(__name__)


def classify_disc(env: Mapping[str, str]) -> str:
    audio_tracks = int(env.get("ID_CDROM_MEDIA_TRACK_COUNT_AUDIO") or "0")
    if audio_tracks > 0:
        return "audio"
    return "video"


def _run(command: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return completed.stdout


def find_mountpoint(device: str) -> Path | None:
    output = _run(["findmnt", "--json", device])
    if not output:
        return None
    try:
        data = json.loads(output)
    except json.JSONDecodeError:
        return None
    for mount in data.get("filesystems", []):
        target = str(mount.get("target") or "").strip()
        if not target:
            continue
        mountpoint = Path(target)
        if mountpoint.is_dir():
            return mountpoint
    return None


def _clean_video_title(title: str) -> str:
    value = unicodedata.normalize("NFKD", title).encode(
        "ascii", "ignore").decode().strip()
    for fragment in (" - Blu-rayTM", " Blu-rayTM", " - BLU-RAYTM", " - BLU-RAY", " - Blu-ray"):
        value = value.replace(fragment, "")
    return " ".join(value.split())


def _bluray_title(mountpoint: Path) -> tuple[str, str] | None:
    xml_file = mountpoint / "BDMV" / "META" / "DL" / "bdmt_eng.xml"
    if not xml_file.exists():
        return None
    try:
        root = ET.parse(xml_file).getroot()
    except ET.ParseError:
        return None
    title = ""
    for node in root.iter():
        if node.tag.endswith("name") and node.text:
            title = node.text
            break
    if not title:
        return None
    year = datetime.fromtimestamp(xml_file.stat().st_mtime).strftime("%Y")
    return (_clean_video_title(title), year)


def _dvd_label(device: str, env: Mapping[str, str]) -> str | None:
    for key in ("ID_FS_LABEL", "ID_FS_LABEL_ENC"):
        value = str(env.get(key) or "").strip()
        if value:
            return value.replace("_", " ").strip()
    output = _run(["blkid", "-o", "value", "-s", "LABEL", device])
    if output:
        return output.strip().replace("_", " ").strip()
    return None


def identify_video_metadata(device: str, env: Mapping[str, str]) -> dict[str, str]:
    mounted = find_mountpoint(device)
    mounted_here = False
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if mounted is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="jack-mount-")
        target = Path(temp_dir.name)
        if _run(["mount", "--source", device, "--target", str(target), "-o", "ro"]) is None:
            temp_dir.cleanup()
            return {}
        mounted = target
        mounted_here = True
    if mounted is None:
        return {}
    try:
        metadata: dict[str, str] = {}
        if (mounted / "BDMV").is_dir():
            bluray = _bluray_title(mounted)
            if bluray:
                title, year = bluray
                if title:
                    metadata["title"] = title
                metadata["disctype"] = "bluray"
                metadata["year"] = year
            else:
                metadata["disctype"] = "bluray"
            # The label often names the season and disc when the title does not.
            label = _dvd_label(device, env)
            if label:
                metadata.setdefault("title", _clean_video_title(label))
                metadata["disc_label"] = label
        elif (mounted / "VIDEO_TS").is_dir():
            metadata["disctype"] = "dvd"
            label = _dvd_label(device, env)
            if label:
                metadata["title"] = _clean_video_title(label)
        return metadata
    finally:
        if mounted_here:
            _run(["umount", str(mounted)])
        if temp_dir is not None:
            temp_dir.cleanup()


def build_output_dir(base: Path, disc_type: str, title: str) -> Path:
    if disc_type == "audio":
        return base / disc_type
    return base / disc_type / (safe_name(title) or "UNKNOWN")


def build_command(job: Mapping[str, object], output_dir: Path, chapter: str = "") -> list[str]:
    device = str(job["device"])
    disc_type = str(job["disc_type"])
    if disc_type == "audio":
        return [
            "whipper",
            "cd",
            "--device",
            device,
            "rip",
            "--output-directory",
            str(output_dir),
            "--cover-art",
            "complete",
            "--keep-going"
        ]
    target = "all"
    if chapter:
        target = chapter

    return ["makemkvcon", "--robot", "--messages=-stdout", "mkv", f"dev:{device}", target, str(output_dir)]


def _parse_metadata_json(text: object) -> dict[str, object]:
    try:
        data = json.loads(str(text or "{}"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def discover_makemkv_tracks(device: str) -> list[dict[str, object]]:
    try:
        completed = subprocess.run(
            ["makemkvcon", "--robot", "--messages=-stdout",
                "info", f"dev:{device}"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    by_title: dict[int, dict[str, object]] = {}
    for line in completed.stdout.splitlines():
        if not line.startswith("TINFO:"):
            continue
        fields = list(
            reader([line.removeprefix("TINFO:")], skipinitialspace=False))[0]
        if len(fields) < 4:
            continue
        try:
            title_id = int(fields[0])
            info_id = int(fields[1])
        except ValueError:
            continue
        value = fields[3].strip()
        track = by_title.setdefault(
            title_id, {"id": title_id, "name": f"Title {title_id}"})
        if info_id == 27 and value:
            track["name"] = value
        elif info_id == 9 and value:
            track["duration"] = value
        elif info_id == 8 and value.isdigit():
            track["chapters"] = int(value)
        elif info_id == 11 and value.isdigit():
            track["filesize_bytes"] = int(value)
    return [by_title[key] for key in sorted(by_title)]


MANUAL_JOB_SOURCES = ("web", "restart", "manual")
RESTART_MESSAGE = "Restart requested from web UI"


class JobRunner:
    def __init__(self, config: Config, store: StateStore):
        self.config = config
        self.store = store
        self.lock = threading.Lock()
        self.processes: dict[str, tuple[int, subprocess.Popen[str]]] = {}
        self.starting: set[str] = set()
        self.cancelled: set[int] = set()
        self.filing_lock = threading.Lock()
        api_key = getattr(config, "tvdb_api_key", None)
        self.tvdb = TvdbClient(
            api_key, config.tvdb_pin, config.tvdb_language) if api_key else None

    def identify_drive(self, device: str, override: Mapping[str, object] | None = None) -> dict[str, object]:
        """Match the disc in `device` against TVDB and save the result."""
        if self.tvdb is None:
            raise ValueError("Set JACK_TVDB_API_KEY to look up metadata")
        drive = self.store.get_drive(device)
        if drive is None:
            raise ValueError(f"Unknown drive {device}")
        original = str(drive["metadata_json"])
        metadata = _parse_metadata_json(original)
        jobs = [_parse_metadata_json(job["metadata_json"])
                for job in self.store.list_video_rips()]
        metadata.update(identify_disc(self.tvdb, metadata, jobs, override))
        if not self.store.replace_drive_metadata(
                device, original, json.dumps(metadata, indent=2, sort_keys=True)):
            raise RuntimeError(f"Metadata for {device} changed during the lookup; try again")
        return metadata

    def is_busy(self, device: str) -> bool:
        with self.lock:
            return device in self.processes or device in self.starting

    def restart_drive(self, device: str) -> int | None:
        latest = self.store.latest_job_for_drive(device)
        if latest is None:
            return None
        with self.lock:
            running = self.processes.get(device)
            if running:
                self.cancelled.add(running[0])
        if running:
            job_id, process = running
            # Mark the job as cancelled before killing it so the worker thread
            # does not start the next selected track or overwrite the status.
            self.store.set_job_error(job_id, RESTART_MESSAGE)
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        return self.store.restart_job(int(latest["id"]))

    def eject(self, device: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["eject", device], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def dispatch(self) -> None:
        auto_rip = self.store.get_setting("auto_rip_enabled", "true") != "false"
        for job in self.store.claim_queued_jobs():
            # Jobs explicitly requested by the user always run; auto-rip only
            # gates jobs queued automatically from disc insertion.
            if not auto_rip and str(job["source"]) not in MANUAL_JOB_SOURCES:
                continue
            device = str(job["device"])
            with self.lock:
                if device in self.processes or device in self.starting:
                    continue
                self.starting.add(device)
            thread = threading.Thread(
                target=self._run_job, args=(int(job["id"]),), daemon=True)
            thread.start()

    def _is_cancelled(self, job_id: int) -> bool:
        with self.lock:
            return job_id in self.cancelled

    def _run_process(self, job_id: int, device: str, command: list[str]) -> None:
        with self.lock:
            if job_id in self.cancelled:
                raise RuntimeError(RESTART_MESSAGE)
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.starting.discard(device)
            self.processes[device] = (job_id, process)
        stdout, _ = process.communicate()
        if process.returncode != 0:
            raise RuntimeError(stdout.strip() or f"Command failed with exit code {
                               process.returncode}")

    def _run_job(self, job_id: int) -> None:
        job = self.store.get_job(job_id)
        if job is None:
            return
        device = str(job["device"])
        output_dir: Path | None = None
        chown_paths: list[Path] = []
        try:
            # The job may have been superseded by a restart between being
            # listed by the dispatcher and this thread starting.
            if str(job["status"]) != "queued":
                return
            if (
                str(job["disc_type"]) == "video"
                and str(job["source"]) == VIDEO_TRACK_SCAN_SOURCE
            ):
                self._run_track_discovery_job(job_id, job)
                return
            try:
                metadata_json = job["metadata_json"] if "metadata_json" in job.keys(
                ) else "{}"
                metadata = json.loads(str(metadata_json or "{}"))
            except json.JSONDecodeError:
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            title = str(metadata.get("title") or f"UNKNOWN {job_id}")
            if (
                str(job["disc_type"]) == "video"
                and metadata.get("track_matches")
                and isinstance(metadata.get("selected_tracks"), list)
            ):
                output_dir = self.config.output_dir / \
                    "incomplete" / f"job-{job_id}"
                filed = self._rip_matched_tracks(
                    job_id, job, metadata, output_dir)
                chown_paths = filed
                finished = self.store.finish_job(
                    job_id, "done", output_path=", ".join(map(str, filed)))
                self.send_webhook("completed", finished)
                return
            output_dir = build_output_dir(
                self.config.output_dir, str(job["disc_type"]), title)
            output_dir.mkdir(parents=True, exist_ok=True)
            selected = metadata.get("selected_tracks")
            if str(job["disc_type"]) == "video" and isinstance(selected, list):
                tracks = [str(track)
                          for track in selected if str(track).isdigit()]
                if not tracks:
                    raise RuntimeError("No tracks selected")
                job = self.store.mark_job_running(
                    job_id, f"Running makemkvcon for {len(tracks)} tracks")
                for track in tracks:
                    self._run_process(
                        job_id, device, build_command(job, output_dir, track))
            else:
                command = build_command(job, output_dir)
                job = self.store.mark_job_running(job_id, " ".join(command))
                self._run_process(job_id, device, command)
            finished = self.store.finish_job(
                job_id, "done", output_path=str(output_dir))
            self.send_webhook("completed", finished)
        except Exception as exc:  # noqa: BLE001
            if self._is_cancelled(job_id):
                return
            finished = self.store.finish_job(
                job_id, "error", output_path=str(output_dir) if output_dir else None, error=str(exc))
            self.send_webhook("error", finished)
        finally:
            try:
                if output_dir is not None and self.config.chown_user and self.config.chown_group:
                    subprocess.run(
                        ["chown", "-R", self.config.chown_user + ":" +
                            self.config.chown_group,
                         *map(str, chown_paths or [output_dir])],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
                    if chown_paths:
                        # Moving a folder out also needs a writable parent.
                        subprocess.run(
                            ["chown", self.config.chown_user + ":" + self.config.chown_group,
                             *sorted({str(path.parent) for path in chown_paths})],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
            except Exception:  # noqa: BLE001
                LOGGER.exception("chown failed for %s", output_dir)
            finally:
                with self.lock:
                    self.starting.discard(device)
                    current = self.processes.get(device)
                    if current is not None and current[0] == job_id:
                        self.processes.pop(device, None)
                    self.cancelled.discard(job_id)

    def _rip_matched_tracks(
        self, job_id: int, job: Mapping[str, object], metadata: dict[str, object], staging: Path,
    ) -> list[Path]:
        """Rip each title to its own staging folder, then file them all.

        Separate folders tie every file to its title regardless of how MakeMKV
        names it, and nothing half-finished ever shows up in the library.
        Returns the show, movie or fallback folders that received files.
        """
        device = str(job["device"])
        tracks = [int(str(track)) for track in metadata["selected_tracks"]  # type: ignore[union-attr]
                  if str(track).isdigit()]
        if not tracks:
            raise RuntimeError("No tracks selected")
        self.store.mark_job_running(
            job_id, f"Running makemkvcon for {len(tracks)} tracks")
        ripped: list[tuple[int, list[Path]]] = []
        for track in tracks:
            track_dir = staging / str(track)
            track_dir.mkdir(parents=True, exist_ok=True)
            self._run_process(job_id, device, build_command(
                job, track_dir, str(track)))
            files = sorted(path for path in track_dir.iterdir()
                           if path.is_file())
            if not files:
                # makemkvcon can exit successfully without saving anything.
                raise RuntimeError(f"MakeMKV saved no file for title {track}")
            ripped.append((track, files))
        if self._is_cancelled(job_id):
            raise RuntimeError(RESTART_MESSAGE)

        metadata = self._latest_matches(job_id, device, metadata)
        self.store.set_job_metadata(
            job_id, json.dumps(metadata, indent=2, sort_keys=True))
        matches = metadata.get("track_matches")
        matches = matches if isinstance(matches, dict) else {}
        fallback = build_output_dir(self.config.output_dir, "video", str(
            metadata.get("title") or f"UNKNOWN {job_id}"))
        folders: list[Path] = []
        with self.filing_lock:
            for track, files in ripped:
                match = matches.get(str(track))
                for source in files:
                    if match:
                        relative = library_path(match, track, source.suffix)
                        target = self.config.output_dir / relative
                        folder = self.config.output_dir / \
                            Path(*relative.parts[:2])
                    else:
                        target = fallback / source.name
                        folder = fallback
                    move_into_place(source, target)
                    if folder not in folders:
                        folders.append(folder)
                (staging / str(track)).rmdir()
        staging.rmdir()
        return folders

    def _latest_matches(self, job_id: int, device: str, metadata: dict[str, object]) -> dict[str, object]:
        """Pick up matches corrected in the web UI while the rip was running."""
        drive = self.store.get_drive(device)
        if drive is None or drive["active_job_id"] != job_id:
            return metadata
        current = _parse_metadata_json(drive["metadata_json"])
        if current.get("makemkv_tracks") != metadata.get("makemkv_tracks"):
            return metadata
        return {**metadata, **{key: current[key] for key in ("title", "tvdb", "track_matches") if key in current}}

    def _run_track_discovery_job(self, job_id: int, job: Mapping[str, object]) -> None:
        device = str(job["device"])
        command = ["makemkvcon", "--robot",
                   "--messages=-stdout", "info", f"dev:{device}"]
        self.store.mark_job_running(job_id, " ".join(command))
        try:
            tracks = discover_makemkv_tracks(device)
            if not tracks:
                raise RuntimeError("No MakeMKV titles detected for video disc")
            drive = self.store.get_drive(device)
            metadata = _parse_metadata_json(
                drive["metadata_json"] if drive is not None else job.get("metadata_json"))
            metadata["makemkv_tracks"] = tracks
            metadata["selected_tracks"] = [track["id"]
                                           for track in tracks if isinstance(track, dict) and "id" in track]
            self.store.set_drive_metadata(
                device, json.dumps(metadata, indent=2, sort_keys=True))
            if self.tvdb is not None:
                self._identify_scanned_disc(device)
            finished = self.store.finish_job(job_id, "done")
            self.send_webhook("completed", finished)
        except Exception as exc:  # noqa: BLE001
            finished = self.store.finish_job(job_id, "error", error=str(exc))
            self.send_webhook("error", finished)

    def _identify_scanned_disc(self, device: str) -> None:
        """Best effort: a failed lookup must not block ripping the disc."""
        try:
            self.identify_drive(device)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("TVDB lookup failed for %s: %s", device, exc)
            drive = self.store.get_drive(device)
            if drive is None:
                return
            original = str(drive["metadata_json"])
            metadata = _parse_metadata_json(original)
            previous = metadata.get("tvdb")
            metadata["tvdb"] = {
                **(previous if isinstance(previous, dict) else {}), "error": str(exc)}
            self.store.replace_drive_metadata(
                device, original, json.dumps(metadata, indent=2, sort_keys=True))

    def send_webhook(self, event: str, job: Mapping[str, object]) -> None:
        url = self.config.webhook_url
        if event == "completed":
            url = self.config.webhook_success_url or url
        elif event == "error":
            url = self.config.webhook_error_url or url
        if not url:
            LOGGER.info(
                "Skipping webhook: no URL configured for event=%s job_id=%s",
                event,
                job,
            )
            return
        LOGGER.info(
            "Sending webhook event=%s job_id=%s url=%s",
            event,
            job,
            url,
        )
        payload = json.dumps({"event": event, "job": dict(job)}).encode()
        headers = {"Content-Type": "application/json"}
        webhook_header = str(
            getattr(self.config, "webhook_header", "") or "").strip()
        if webhook_header:
            name, separator, value = webhook_header.partition(":")
            if separator and name and value:
                headers[name] = value
            else:
                LOGGER.warning(
                    "Ignoring JACK_WEBHOOK_HEADER because it is not in 'Header-Name: value' format",
                )
        req = request.Request(
            url, data=payload, headers=headers, method="POST")
        try:
            request.urlopen(req, timeout=10).read()
            LOGGER.info(
                "Webhook sent event=%s job_id=%s url=%s",
                event,
                job,
                url,
            )
        except Exception:
            LOGGER.exception(
                "Webhook failed event=%s job_id=%s url=%s",
                event,
                job,
                url,
            )
            return
