# jack

note: *partially* vibecoded using copilot

jack is a minimal multi-drive autoripper built in Python 3. It uses udev to queue discs, MakeMKV for video, whipper for audio, and a lightweight web UI to monitor and control jobs.

![jack web UI showing three drives and the recent jobs table](docs/screenshots/desktop.png)

<details>
<summary>Mobile view</summary>

<img src="docs/screenshots/mobile.png" alt="jack web UI on a phone-width screen" width="320">

</details>

## Features
- Ubuntu 24.04 Docker image
- udev-triggered disc detection
- MakeMKV video ripping
- whipper audio ripping to FLAC
- Simple web UI for status, errors, eject, restart, manual metadata JSON, and MakeMKV track selection before video ripping
- TVDB lookup that guesses which title is which episode or movie, with overrides in the UI
- Jellyfin-ready folder and file names once a rip completes
- Multiple drive support
- Optional success and error webhooks

## Build
```bash
docker build -t jack .
```

## Run
```bash
docker run --rm -it \
  --privileged \
  -p 8080:8080 \
  -v jack-state:/var/lib/jack \
  -v "$PWD/output:/data/output" \
  --device /dev/sr0 \
  --device /dev/sr1 \
  jack
```

The container should run privileged so udev can observe optical drive media changes. Visit `http://localhost:8080` to see jobs, eject drives, retry work, or update metadata for the next queued audio rip.

## Metadata and Jellyfin naming
Set `JACK_TVDB_API_KEY` (e.g. `-e JACK_TVDB_API_KEY=...`) to a [TVDB v4 API key](https://thetvdb.com/api-information) to turn this on. Without it, video rips keep MakeMKV's names in `video/<disc title>/`. The disc's title is sent to TVDB as a search query.

- `JACK_TVDB_PIN`: subscriber PIN, only needed for user-supported keys
- `JACK_TVDB_LANGUAGE`: three-letter language for titles (default `eng`)

After a disc is scanned, jack looks up its title and compares title lengths with TVDB runtimes to match each one. Duplicates and "play all" titles are unticked, and everything else becomes an episode, the movie or an extra. The planned file name is shown under each title. For later discs of a season, jack continues after the episodes ripped from the previous disc, or estimates the first episode from the disc number.

Always check the matches before ripping. To correct them:

- **tvdb override** changes the whole disc: enter a TVDB ID, a thetvdb.com URL or another search, and optionally the season and first episode. Choose `dvd` disc order if the disc does not follow aired order; files are still numbered in aired order, as Jellyfin expects.
- The **match** field changes one title: `S01E02`, `S01E02-E03`, `movie`, `extra`, a TVDB episode ID or URL, `movie:<id>` or `series:<id> S01E02`. Leave it blank to keep MakeMKV's name.

Corrections made while a rip is running still apply. Titles are ripped to `incomplete/job-<id>/` and moved once all of them succeed:

```
output/
  movies/Dune (1984) [tmdbid-841]/Dune (1984) [tmdbid-841].mkv
  movies/Dune (1984) [tmdbid-841]/extras/Title 04.mkv
  shows/Breaking Bad (2008) [tvdbid-81189]/Season 01/Breaking Bad S01E01 Pilot.mkv
```

The folders inside `movies` and `shows` can be moved straight into the matching Jellyfin libraries. Existing files are never overwritten; a second copy gets a ` - version 2` suffix. If a rip fails, finished titles stay in `incomplete/` for you to keep or delete.

## Manual queueing
```bash
python3 -m jack scan --device /dev/sr0 --disc-type audio --metadata '{"artist":"Example","album":"Example Album"}'
```

## Webhooks
Set any of the following environment variables:
- `JACK_WEBHOOK_URL`
- `JACK_WEBHOOK_SUCCESS_URL`
- `JACK_WEBHOOK_ERROR_URL`
- `JACK_WEBHOOK_HEADER` (optional, format: `Header-Name: value`)
