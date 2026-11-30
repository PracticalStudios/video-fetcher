#!/usr/bin/env python3
"""Local web UI for find_m3u8_diag.

Serves a single-page UI plus a small JSON API:

    GET    /                          the UI
    GET    /api/state                 settings + jobs + counts
    GET    /api/jobs                  job list
    POST   /api/jobs                  {"links": "..."} add one or many links
    POST   /api/jobs/<id>/cancel      ask a running job to stop
    POST   /api/jobs/<id>/retry       put a failed/cancelled job back in line
    POST   /api/jobs/clear            drop finished job records
    DELETE /api/jobs/<id>             remove a job record (and its files)
    GET    /api/jobs/<id>/log         the job's diagnostic log
    GET    /api/media                 finished mp4 files in the output folder
    DELETE /api/media/<name>          delete a file
    POST   /api/settings              update settings
    GET    /media/<name>              stream an mp4 (HTTP range aware)

Nothing leaves the machine: the server binds to 127.0.0.1 by default.

Usage:
    python webui.py
    python webui.py --port 9000 --open
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import shutil
import threading
import time
import traceback
import types
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import find_m3u8_diag as engine

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DATA_DIR = BASE_DIR / "webui_data"

DEFAULT_SETTINGS = {
    "mode": "concurrent",       # "queue" (one at a time) or "concurrent"
    "max_jobs": 3,              # jobs at once in concurrent mode
    "workers": 12,              # segment files fetched at once, all jobs together
    "out_dir": "out",           # relative to this folder
    "delete_segments": True,    # remove temp segment files once the mp4 exists
    "ffmpeg_timeout": 600,
    "android": False,
    "skip_nocookie": False,
}

STAGE_LABELS = {
    "": "waiting",
    "gate": "checking gate",
    "page": "loading page",
    "parse": "reading page",
    "playlist": "finding playlist",
    "download": "downloading",
    "mux": "building mp4",
    "cancelling": "cancelling",
}

ACTIVE_STATUSES = ("queued", "running")


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def sanitize_settings(raw: object, base: dict | None = None) -> dict:
    settings = dict(base if base is not None else DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return settings
    if raw.get("mode") in ("queue", "concurrent"):
        settings["mode"] = raw["mode"]
    for key, low, high in (("max_jobs", 1, 16), ("workers", 1, 64), ("ffmpeg_timeout", 10, 7200)):
        try:
            settings[key] = clamp(int(raw[key]), low, high)
        except (KeyError, TypeError, ValueError):
            pass
    value = raw.get("out_dir")
    if isinstance(value, str) and value.strip():
        settings["out_dir"] = value.strip()
    for key in ("delete_segments", "android", "skip_nocookie"):
        if key in raw:
            settings[key] = bool(raw[key])
    return settings


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


class Job:
    """One link and everything known about its run."""

    def __init__(self, job_id: str, link: str, stem: str, log_path: Path) -> None:
        self.id = job_id
        self.link = link
        self.stem = stem
        self.title = ""
        self.status = "queued"
        self.stage = ""
        self.done = 0
        self.total = 0
        self.bytes = 0
        self.speed = 0.0
        self.eta: float | None = None
        self.error = ""
        self.m3u8 = ""
        self.mp4 = ""
        self.segments_deleted = False
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = None
        self.log_path = log_path
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self._started_progress: float | None = None

    def set_status(self, status: str) -> None:
        with self._lock:
            self.status = status

    def set_stage(self, stage: str) -> None:
        with self._lock:
            self.stage = stage
            if stage == "download" and self._started_progress is None:
                self._started_progress = time.time()

    def on_progress(self, done: int, total: int, bytes_done: int) -> None:
        with self._lock:
            now = time.time()
            self.done = done
            self.total = total
            self.bytes = max(self.bytes, bytes_done)
            if self._started_progress is None:
                self._started_progress = now
            elapsed = now - self._started_progress
            if elapsed > 0.5 and done > 0:
                self.speed = self.bytes / elapsed
                remaining = max(0, total - done)
                self.eta = remaining / (done / elapsed) if done else None

    def reset(self) -> None:
        with self._lock:
            self.status = "queued"
            self.stage = ""
            self.done = 0
            self.total = 0
            self.bytes = 0
            self.speed = 0.0
            self.eta = None
            self.error = ""
            self.m3u8 = ""
            self.mp4 = ""
            self.segments_deleted = False
            self.started = None
            self.finished = None
            self._started_progress = None
            self.cancel = threading.Event()

    def finish(self, status: str, error: str = "") -> None:
        with self._lock:
            self.status = status
            self.error = error
            self.finished = time.time()
            self.speed = 0.0
            self.eta = None

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "link": self.link,
                "stem": self.stem,
                "title": self.title,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "done": self.done,
                "total": self.total,
                "bytes": self.bytes,
                "speed": round(self.speed),
                "eta": round(self.eta) if self.eta is not None else None,
                "error": self.error,
                "m3u8": self.m3u8,
                "mp4": self.mp4,
                "file": Path(self.mp4).name if self.mp4 else "",
                "segments_deleted": self.segments_deleted,
                "created": self.created,
                "started": self.started,
                "finished": self.finished,
                "log": self.log_path.name,
            }

    def to_persist(self) -> dict:
        data = self.to_dict()
        data.pop("stage_label", None)
        return data

    @classmethod
    def from_persist(cls, raw: dict, log_path: Path) -> "Job":
        job = cls(raw["id"], raw["link"], raw.get("stem") or engine.item_stem(raw["link"]), log_path)
        job.title = raw.get("title", "")
        job.stage = raw.get("stage", "")
        job.done = int(raw.get("done") or 0)
        job.total = int(raw.get("total") or 0)
        job.bytes = int(raw.get("bytes") or 0)
        job.error = raw.get("error", "")
        job.m3u8 = raw.get("m3u8", "")
        job.mp4 = raw.get("mp4", "")
        job.segments_deleted = bool(raw.get("segments_deleted"))
        job.created = float(raw.get("created") or time.time())
        job.started = raw.get("started")
        job.finished = raw.get("finished")
        status = raw.get("status", "queued")
        if status in ACTIVE_STATUSES:
            job.status = "interrupted"
            job.error = "server restarted while this job was active"
        else:
            job.status = status
        return job


class JobReporter:
    """Receives the engine's log lines and progress for one job."""

    def __init__(self, job: Job) -> None:
        self.job = job
        self._lock = threading.Lock()
        self._fp = job.log_path.open("a", encoding="utf-8", buffering=1)

    def __call__(self, text: object = "") -> None:
        line = text if isinstance(text, str) else repr(text)
        with self._lock:
            if not self._fp.closed:
                self._fp.write(line + "\n")

    def hr(self, title: str) -> None:
        self("\n" + "=" * 72)
        self(title)
        self("=" * 72)

    def update(self, label: str, done: int, total: int, bytes_done: int = 0) -> None:
        self.job.on_progress(done, total, bytes_done)

    def finish(self, label: str) -> None:
        return None

    def stage(self, name: str) -> None:
        self.job.set_stage(name)

    def close(self) -> None:
        with self._lock:
            if not self._fp.closed:
                self._fp.flush()
                self._fp.close()


class JobManager:
    """Owns the job list and decides what runs when."""

    def __init__(self, base_dir: Path, settings: dict) -> None:
        self.base_dir = Path(base_dir)
        self.data_dir = self.base_dir / "webui_data"
        self.log_dir = self.data_dir / "logs"
        self.settings_file = self.data_dir / "settings.json"
        self.jobs_file = self.data_dir / "jobs.json"
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.settings = settings
        self.jobs: list[Job] = []
        self.running: set[str] = set()
        self.stopped = False
        self.downloader = engine.Downloader(int(settings["workers"]))
        self._pending_workers: int | None = None
        self._dirty = False
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._load()
        self._scheduler = threading.Thread(target=self._loop, daemon=True, name="scheduler")
        self._scheduler.start()

    # ---- paths -----------------------------------------------------------

    def out_dir(self) -> Path:
        return (self.base_dir / self.settings["out_dir"]).resolve()

    def media_path(self, name: str) -> Path | None:
        if not name or name in (".", "..") or name.startswith("."):
            return None
        if "/" in name or "\\" in name or "\x00" in name:
            return None
        out = self.out_dir().resolve()
        try:
            resolved = (out / name).resolve()
        except OSError:
            return None
        if resolved.parent != out or not resolved.is_file():
            return None
        return resolved

    # ---- persistence -----------------------------------------------------

    def _load(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.settings_file.exists():
            try:
                self.settings = sanitize_settings(
                    json.loads(self.settings_file.read_text(encoding="utf-8")), self.settings
                )
            except Exception:
                pass
        if self.jobs_file.exists():
            try:
                raw = json.loads(self.jobs_file.read_text(encoding="utf-8"))
                for item in raw:
                    job = Job.from_persist(item, self.log_dir / f"{item['id']}.log")
                    self.jobs.append(job)
            except Exception:
                pass
        self._save_settings()

    def _save_settings(self) -> None:
        atomic_write(self.settings_file, json.dumps(self.settings, indent=2))

    def _save_locked(self) -> None:
        atomic_write(self.jobs_file, json.dumps([j.to_persist() for j in self.jobs], indent=2))
        self._dirty = False

    # ---- job list --------------------------------------------------------

    def add_links(self, values: list[str]) -> tuple[list[Job], list[str]]:
        created: list[Job] = []
        skipped: list[str] = []
        with self.cv:
            active = {j.link for j in self.jobs if j.status in ACTIVE_STATUSES}
            for value in values:
                link = engine.normalize_link(value)
                if not link:
                    continue
                if link in active:
                    skipped.append(link)
                    continue
                job_id = uuid.uuid4().hex[:12]
                job = Job(job_id, link, engine.item_stem(link), self.log_dir / f"{job_id}.log")
                self.jobs.append(job)
                created.append(job)
                active.add(link)
            if created:
                self._save_locked()
                self.cv.notify_all()
        return created, skipped

    def find(self, job_id: str) -> Job | None:
        with self.lock:
            for job in self.jobs:
                if job.id == job_id:
                    return job
        return None

    def list(self) -> list[Job]:
        with self.lock:
            return list(self.jobs)

    def cancel(self, job_id: str) -> tuple[bool, str]:
        with self.cv:
            job = self.find(job_id)
            if job is None:
                return False, "no such job"
            if job.status == "queued":
                job.finish("cancelled")
                self._save_locked()
                self.cv.notify_all()
                return True, ""
            if job.status == "running":
                job.cancel.set()
                job.set_stage("cancelling")
                return True, ""
            return False, f"job is {job.status}"

    def retry(self, job_id: str) -> tuple[bool, str]:
        with self.cv:
            job = self.find(job_id)
            if job is None:
                return False, "no such job"
            if job.status in ACTIVE_STATUSES:
                return False, "job is already active"
            job.reset()
            self._save_locked()
            self.cv.notify_all()
            return True, ""

    def remove(self, job_id: str, delete_files: bool) -> tuple[bool, str]:
        with self.cv:
            job = self.find(job_id)
            if job is None:
                return False, "no such job"
            if job.status == "running":
                return False, "cancel the job first"
            self.jobs.remove(job)
            self._save_locked()
        if delete_files:
            self._delete_job_files(job)
        return True, ""

    def clear_finished(self) -> int:
        with self.cv:
            keep = [j for j in self.jobs if j.status in ACTIVE_STATUSES]
            removed = len(self.jobs) - len(keep)
            self.jobs = keep
            self._save_locked()
        return removed

    def _delete_job_files(self, job: Job) -> None:
        out = self.out_dir()
        for raw in (job.mp4, job.m3u8):
            if not raw:
                continue
            path = Path(raw)
            try:
                if path.resolve().parent == out and path.exists():
                    path.unlink()
            except OSError:
                pass
        seg_dir = out / f"{job.stem}_segments"
        if seg_dir.exists():
            shutil.rmtree(seg_dir, ignore_errors=True)
        for key_path in out.glob(f"{job.stem}*.key"):
            try:
                key_path.unlink()
            except OSError:
                pass
        try:
            job.log_path.unlink()
        except OSError:
            pass

    # ---- settings --------------------------------------------------------

    def set_settings(self, raw: object) -> dict:
        incoming = raw if isinstance(raw, dict) else {}
        with self.cv:
            new = sanitize_settings(incoming, self.settings)
            workers_changed = new["workers"] != self.settings["workers"]
            self.settings = new
            self._save_settings()
            if workers_changed:
                if not self.running:
                    self._swap_downloader_locked(new["workers"])
                else:
                    self._pending_workers = new["workers"]
            self.cv.notify_all()
        return self.settings

    def _swap_downloader_locked(self, workers: int) -> None:
        old = self.downloader
        self.downloader = engine.Downloader(workers)
        older = old

        def _close() -> None:
            try:
                older.close()
            except Exception:
                pass

        threading.Thread(target=_close, daemon=True, name="dl-close").start()

    # ---- scheduling ------------------------------------------------------

    def _limit(self) -> int:
        if self.settings["mode"] == "queue":
            return 1
        return clamp(int(self.settings["max_jobs"]), 1, 16)

    def _loop(self) -> None:
        while True:
            job: Job | None = None
            with self.cv:
                if self.stopped:
                    return
                if self._pending_workers is not None and not self.running:
                    self._swap_downloader_locked(self._pending_workers)
                    self._pending_workers = None
                if len(self.running) < self._limit():
                    for candidate in self.jobs:
                        if candidate.status == "queued":
                            job = candidate
                            break
                if job is None:
                    self.cv.wait(timeout=1.0)
                    continue
                job.status = "running"
                job.started = time.time()
                self.running.add(job.id)
                self._save_locked()
            threading.Thread(target=self._run, args=(job,), daemon=True, name=f"job-{job.id}").start()

    def _build_args(self) -> types.SimpleNamespace:
        settings = self.settings
        return types.SimpleNamespace(
            android=bool(settings["android"]),
            save_dir=None,
            skip_nocookie=bool(settings["skip_nocookie"]),
            out_dir=self.out_dir(),
            no_mp4=False,
            ffmpeg_timeout=int(settings["ffmpeg_timeout"]),
            delete_segments=bool(settings["delete_segments"]),
        )

    def _run(self, job: Job) -> None:
        reporter = JobReporter(job)
        try:
            reporter(f"=== job {job.id} ===")
            reporter(f"=== link {job.link} ===")
            args = self._build_args()
            downloader = self.downloader
            result = engine.run_probe(
                args,
                job.link,
                reporter,
                downloader,
                progress=reporter,
                stage=reporter.stage,
                cancel=job.cancel,
            )
            with job._lock:
                job.title = result.get("title") or job.title
                job.m3u8 = result.get("m3u8") or ""
                job.mp4 = result.get("mp4") or ""
                job.segments_deleted = bool(result.get("segments_deleted"))
            error = result.get("error") or ""
            if result.get("cancelled"):
                job.finish("cancelled")
            elif result.get("mp4"):
                job.finish("done")
            else:
                job.finish("failed", error or "no mp4 produced")
        except Exception as exc:
            reporter(f"UNHANDLED {type(exc).__name__}: {exc}")
            reporter(traceback.format_exc())
            job.finish("failed", f"{type(exc).__name__}: {exc}")
        finally:
            reporter.close()
            with self.cv:
                self.running.discard(job.id)
                self._save_locked()
                self.cv.notify_all()

    def shutdown(self) -> None:
        with self.cv:
            self.stopped = True
            self.cv.notify_all()
        for job in self.list():
            if job.status == "running":
                job.cancel.set()
        self._scheduler.join(timeout=2.0)
        try:
            self.downloader.close()
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "VideoFetcher/1.0"

    # -- helpers -----------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:
        if self.path.startswith("/api/") or self.path.startswith("/media/") or self.path == "/":
            return
        super().log_message(fmt, *args)

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    @property
    def manager(self) -> JobManager:
        return self.server.manager  # type: ignore[attr-defined]

    def _send_json(self, payload: object, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status)

    def _read_json(self) -> object:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _send_static(self, relative: str, head_only: bool = False) -> None:
        path = (WEB_DIR / relative).resolve()
        if WEB_DIR.resolve() not in path.parents or not path.is_file():
            self._send_error_json(404, "not found")
            return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def _stream_media(self, name: str, head_only: bool = False) -> None:
        path = self.manager.media_path(name)
        if path is None or not path.is_file():
            self._send_error_json(404, "no such file")
            return
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            span = range_header[len("bytes="):].split(",")[0].strip()
            first, _, last = span.partition("-")
            try:
                if first:
                    start = int(first)
                    end = int(last) if last else size - 1
                elif last:
                    start = max(0, size - int(last))
                    end = size - 1
            except ValueError:
                start, end = 0, size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        try:
            with path.open("rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fp.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- routing -----------------------------------------------------------

    def _route(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        parts = [p for p in path.split("/") if p]

        if method == "GET" and path in ("/", "/index.html"):
            self._send_static("index.html")
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if len(parts) == 2 and parts[0] == "static":
            self._send_static(f"{parts[1]}", head_only=(method == "HEAD"))
            return
        if len(parts) == 2 and parts[0] == "media":
            self._stream_media(parts[1], head_only=(method == "HEAD"))
            return
        if parts and parts[0] == "api":
            self._route_api(method, parts[1:], parse_qs(parsed.query))
            return
        self._send_error_json(404, "not found")

    def _route_api(self, method: str, parts: list[str], query: dict) -> None:
        manager = self.manager

        if method == "GET" and parts == ["state"]:
            self._send_json(self._state())
            return
        if method == "GET" and parts == ["jobs"]:
            self._send_json({"jobs": [j.to_dict() for j in manager.list()]})
            return
        if method == "POST" and parts == ["jobs"]:
            body = self._read_json()
            values = body.get("links") if isinstance(body, dict) else None
            if isinstance(values, str):
                values = values.splitlines()
            if not isinstance(values, list):
                self._send_error_json(400, "links must be a string or list")
                return
            created, skipped = manager.add_links([str(v) for v in values])
            self._send_json({"created": [j.to_dict() for j in created], "skipped": skipped})
            return
        if method == "POST" and parts == ["jobs", "clear"]:
            removed = manager.clear_finished()
            self._send_json({"removed": removed})
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel" and method == "POST":
            ok, message = manager.cancel(parts[1])
            self._send_json({"ok": ok, "message": message}, 200 if ok else 409)
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "retry" and method == "POST":
            ok, message = manager.retry(parts[1])
            self._send_json({"ok": ok, "message": message}, 200 if ok else 409)
            return
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "log" and method == "GET":
            job = manager.find(parts[1])
            if job is None:
                self._send_error_json(404, "no such job")
                return
            try:
                limit = clamp(int(query.get("max", ["300000"])[0]), 1000, 5_000_000)
            except ValueError:
                limit = 300000
            text = ""
            if job.log_path.exists():
                data = job.log_path.read_bytes()
                if len(data) > limit:
                    data = data[-limit:]
                text = data.decode("utf-8", "replace")
            self._send_json({"id": job.id, "log": text})
            return
        if len(parts) == 2 and parts[0] == "jobs" and method == "DELETE":
            delete_files = query.get("files", ["0"])[0] in ("1", "true", "yes")
            ok, message = manager.remove(parts[1], delete_files)
            self._send_json({"ok": ok, "message": message}, 200 if ok else 409)
            return
        if method == "GET" and parts == ["media"]:
            self._send_json({"dir": str(manager.out_dir()), "files": self._media_list()})
            return
        if len(parts) == 2 and parts[0] == "media" and method == "DELETE":
            path = manager.media_path(parts[1])
            if path is None or not path.is_file():
                self._send_error_json(404, "no such file")
                return
            try:
                path.unlink()
            except OSError as exc:
                self._send_error_json(500, str(exc))
                return
            self._send_json({"ok": True})
            return
        if method == "POST" and parts == ["settings"]:
            self._send_json({"settings": manager.set_settings(self._read_json())})
            return
        if method == "GET" and parts == ["settings"]:
            self._send_json({"settings": manager.settings})
            return

        self._send_error_json(404, "unknown endpoint")

    def _state(self) -> dict:
        jobs = [j.to_dict() for j in self.manager.list()]
        counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "cancelled": 0, "interrupted": 0}
        for job in jobs:
            counts[job["status"]] = counts.get(job["status"], 0) + 1
        return {
            "settings": self.manager.settings,
            "jobs": jobs,
            "counts": counts,
            "out_dir": str(self.manager.out_dir()),
        }

    def _media_list(self) -> list[dict]:
        out = self.manager.out_dir()
        if not out.is_dir():
            return []
        files = []
        for path in sorted(out.glob("*.mp4")):
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append({
                "name": path.name,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "url": f"/media/{path.name}",
            })
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files

    # -- verbs -------------------------------------------------------------

    def do_GET(self) -> None:
        try:
            self._route("GET")
        except Exception as exc:
            traceback.print_exc()
            self._send_error_json(500, f"{type(exc).__name__}: {exc}")

    def do_HEAD(self) -> None:
        try:
            self._route("HEAD")
        except Exception as exc:
            traceback.print_exc()
            self._send_error_json(500, f"{type(exc).__name__}: {exc}")

    def do_POST(self) -> None:
        try:
            self._route("POST")
        except Exception as exc:
            traceback.print_exc()
            self._send_error_json(500, f"{type(exc).__name__}: {exc}")

    def do_DELETE(self) -> None:
        try:
            self._route("DELETE")
        except Exception as exc:
            traceback.print_exc()
            self._send_error_json(500, f"{type(exc).__name__}: {exc}")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Local web UI for find_m3u8_diag")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    parser.add_argument("--open", action="store_true", help="Open the UI in a browser")
    args = parser.parse_args()

    if not (WEB_DIR / "index.html").is_file():
        print(f"web UI files not found in {WEB_DIR}")
        return 2

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    settings_path = DATA_DIR / "settings.json"
    settings = sanitize_settings(
        json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    )
    manager = JobManager(BASE_DIR, settings)

    try:
        server = Server((args.host, args.port), Handler)
    except OSError as exc:
        print(f"could not bind {args.host}:{args.port} -> {exc}")
        print("is another copy already running? try --port 8766")
        manager.shutdown()
        return 1

    server.manager = manager  # type: ignore[attr-defined]
    url = f"http://{args.host}:{args.port}/"
    print(f"Video Fetcher web UI: {url}")
    print(f"output folder:        {manager.out_dir()}")
    print("press Ctrl+C to stop")

    if args.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nstopping...")
    finally:
        server.shutdown()
        server.server_close()
        manager.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
