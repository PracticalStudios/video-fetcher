# Video Fetcher

A local command-line tool and web UI for downloading HLS (`.m3u8`) video streams.

## What it does

- Takes a page URL, finds the playlist or media URL hidden in the HTML, and
  reports each step of the way in a per-link log.
- Downloads every segment with Python's TLS stack, several files at a time and
  over persistent connections.
- Remuxes the downloaded segments into an MP4 with `ffmpeg`, then removes the
  temporary playlist and segment files by default.
- Accepts many links at once, from arguments or a text file, and runs several
  links in parallel.

## Requirements

- Python 3.10 or newer
- `ffmpeg` available on `PATH`

No third-party Python packages are needed.

## Command line

```bash
python find_m3u8_diag.py "https://example.com/watch/12345"
python find_m3u8_diag.py --input-file links.txt
python find_m3u8_diag.py --input-file links.txt --workers 16 --items 4
python find_m3u8_diag.py URL --out-dir ./out --no-mp4
```

Each link writes its own log file. The terminal prints one line per link plus a
final tally.

## Web UI

```bash
python webui.py
python webui.py --port 9000 --open
```

On Windows, double-click `webui.bat` or run it from a terminal:

```bat
webui.bat
webui.bat --port 9000
```

The launcher finds Python, starts `webui.py`, opens the browser, and passes any
extra arguments through.

The server binds to `127.0.0.1` by default. It serves a single-page UI plus a
small JSON API for adding links, watching jobs, reading logs, and playing or
deleting finished files.

Runtime state lives in `webui_data/` and output defaults to `out/`; both are
ignored by git.

## Tests

```bash
python tests/selftest_offline.py
```

The test builds a fake site on `127.0.0.1` and exercises both the CLI engine and
the web API. It requires `ffmpeg` but no network access beyond localhost.

## Use

Only download media you have the rights to access and save.
