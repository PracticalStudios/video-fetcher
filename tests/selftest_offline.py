#!/usr/bin/env python3
"""Offline end-to-end test.

Builds a tiny fake site that behaves like the real one (cookie gate, item
page with an h1 title and data-video-url, an HLS playlist of .jpg-named TS
segments), then drives it through both the CLI engine and the web UI API.

No network beyond 127.0.0.1 and no real site is touched.

Run:  python tests/selftest_offline.py
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import find_m3u8_diag as engine  # noqa: E402
import webui  # noqa: E402

try:
    from cryptography.hazmat.primitives import hashes, padding, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    HAVE_CRYPTO = True
except ImportError:  # the legacy tests do not need it
    HAVE_CRYPTO = False

FAKE = {"segment_count": 4, "segment_delay": 0.02}
TS_BYTES = b""
VFY = "0123456789abcdef" * 2 + "." + "fedcba9876543210"

GATE_HTML = (
    "<!DOCTYPE html><html><head><title>checking</title></head><body>"
    '<div>잠시만 기다려주세요</div>'
    '<script>fetch("/drm-key?issue=1",{headers:{"X-Requested-With":"XMLHttpRequest"}})'
    ".then(function(r){return r.text()}).then(function(v){"
    'document.cookie="vfy="+v+";path=/";});</script></body></html>'
)


def item_html(base: str, item_id: str) -> str:
    name = f"Sample Video {item_id}"
    return (
        "<!DOCTYPE html><html><head>"
        f"<title>Site Brand | Best Clips - {name}</title></head><body>"
        f"<h1>{name}</h1>"
        '<div class="flowplayer player_3" data-video-url="' + base + "/video_" + item_id + '.shtml"></div>'
        "</body></html>"
    )


def playlist_text(base: str, item_id: str) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6", "#EXT-X-MEDIA-SEQUENCE:0"]
    for i in range(FAKE["segment_count"]):
        lines.append("#EXTINF:1.000000,")
        lines.append(f"{base}/seg_{item_id}/segment_{i:04d}.jpg")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


# --- the newer /__kx/ envelope handshake -----------------------------------

ENVELOPE_ITEM = "60"
ENVELOPE_TOKEN = VFY
ENVELOPE_PLAYLIST_ID = "0123456789ABCDEF0123456789ABCDEF"
ENVELOPE_KEY = bytes.fromhex("00112233445566778899aabbccddeeff")
ENVELOPE_IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
ENVELOPE_SEGMENTS = 4


def envelope_item_html() -> str:
    name = "Envelope Video"
    return (
        "<!DOCTYPE html><html><head>"
        f"<title>Site Brand - {name}</title></head><body>"
        f"<h1>{name}</h1>"
        '<div class="flowplayer player_3" '
        f'data-video-url="/hls/{ENVELOPE_PLAYLIST_ID}.m3u8"></div>'
        "</body></html>"
    )


def encrypted_segment(data: bytes) -> bytes:
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    encryptor = Cipher(algorithms.AES(ENVELOPE_KEY), modes.CBC(ENVELOPE_IV)).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def envelope_playlist(base: str) -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-TARGETDURATION:2",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f'#EXT-X-KEY:METHOD=AES-128,URI="{base}/__k/{ENVELOPE_PLAYLIST_ID}",'
        f"IV=0x{ENVELOPE_IV.hex()}",
    ]
    for index in range(ENVELOPE_SEGMENTS):
        lines.append("#EXTINF:1.000000,")
        lines.append(f"{base}/eseg_{index}.jpg")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


class FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def do_GET(self):
        parsed = urlparse(self.path)
        base = f"http://{self.headers.get('Host')}"
        query = parse_qs(parsed.query)
        cookie = self.headers.get("Cookie") or ""

        if parsed.path == "/drm-key":
            self._send(VFY.encode(), "text/plain; charset=UTF-8")
            return

        if parsed.path == "/item":
            item_id = (query.get("items_id") or ["0"])[0]
            if f"vfy={VFY}" in cookie:
                self._send(item_html(base, item_id).encode(), "text/html; charset=UTF-8")
            else:
                self._send(GATE_HTML.encode(), "text/html")
            return

        if parsed.path.startswith("/video_") and parsed.path.endswith(".shtml"):
            if f"vfy={VFY}" not in cookie:
                self._send(GATE_HTML.encode(), "text/html")
                return
            item_id = parsed.path[len("/video_"):-len(".shtml")]
            self._send(playlist_text(base, item_id).encode(), "application/octet-stream")
            return

        if parsed.path.startswith("/seg_"):
            if FAKE["segment_delay"]:
                time.sleep(FAKE["segment_delay"])
            self._send(TS_BYTES, "image/jpeg")
            return

        self._send(b"not found", "text/plain", 404)


class FakeSite:
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    def item_url(self, item_id):
        return f"http://127.0.0.1:{self.port}/item?_Action=items&items_id={item_id}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class EnvelopeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    segments: list[bytes] = []

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def do_GET(self):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        cookie = self.headers.get("Cookie") or ""

        if parsed.path == "/drm-key" and query.get("issue") == ["1"]:
            self._send(ENVELOPE_TOKEN.encode(), "text/plain; charset=utf-8")
            return

        if parsed.path == "/item":
            if f"vfy={ENVELOPE_TOKEN}" in cookie:
                self._send(envelope_item_html().encode(), "text/html; charset=UTF-8")
            else:
                self._send(GATE_HTML.encode(), "text/html; charset=UTF-8")
            return

        # Direct access is forbidden; only the envelope carries the playlist.
        if parsed.path == f"/hls/{ENVELOPE_PLAYLIST_ID}.m3u8":
            self._send(b"forbidden", "text/plain", 403)
            return

        if parsed.path.startswith("/eseg_"):
            try:
                index = int(parsed.path[len("/eseg_"):-len(".jpg")])
                body = self.segments[index]
            except (ValueError, IndexError):
                self._send(b"not found", "text/plain", 404)
                return
            self._send(body, "image/jpeg")
            return

        if parsed.path == f"/__k/{ENVELOPE_PLAYLIST_ID}":
            self._send(b"forbidden", "text/plain", 403)
            return

        self._send(b"not found", "text/plain", 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/__kx/":
            self._send(b"not found", "text/plain", 404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            request = json.loads(self.rfile.read(length))
            ids = [str(value).upper() for value in request["i"]]
            client_key = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), base64.b64decode(request["p"])
            )
            server_key = ec.generate_private_key(ec.SECP256R1())
            shared = server_key.exchange(ec.ECDH(), client_key)
            salt = os.urandom(16)
            key = HKDF(
                algorithm=hashes.SHA256(), length=32, salt=salt, info=b"ykk3|batch"
            ).derive(shared)
            playlist = envelope_playlist(f"http://{self.headers.get('Host')}")
            items = {}
            for playlist_id in ids:
                if playlist_id == ENVELOPE_PLAYLIST_ID:
                    items[playlist_id] = {
                        "m": playlist,
                        "k": base64.b64encode(ENVELOPE_KEY).decode(),
                    }
            plain = json.dumps({"items": items}).encode()
            iv = os.urandom(12)
            sealed = AESGCM(key).encrypt(iv, plain, ",".join(ids).encode())
            public = base64.b64encode(
                server_key.public_key().public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint,
                )
            ).decode()
            body = json.dumps({
                "s": public,
                "a": base64.b64encode(salt).decode(),
                "n": base64.b64encode(iv).decode(),
                "c": base64.b64encode(sealed).decode(),
            }).encode()
        except Exception:
            self._send(b'{"e":"bad"}', "application/json", 400)
            return
        self._send(body, "application/json")


class EnvelopeSite:
    def __init__(self):
        EnvelopeHandler.segments = [
            encrypted_segment(TS_BYTES) for _ in range(ENVELOPE_SEGMENTS)
        ]
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), EnvelopeHandler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def item_url(self):
        return f"{self.base}/item?_Action=items&items_id={ENVELOPE_ITEM}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class WebApi:
    def __init__(self, base):
        self.base = base

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def json(self, method, path, body=None):
        status, _headers, raw = self.request(method, path, body)
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, {}

    def state(self):
        return self.json("GET", "/api/state")[1]


def wait_for(predicate, timeout=60.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


def make_ts(path: Path) -> bytes:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg is required for this test")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-f", "mpegts", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"ffmpeg could not build the test segment:\n{proc.stderr}")
    return path.read_bytes()


class Sampler(threading.Thread):
    def __init__(self, manager):
        super().__init__(daemon=True)
        self.manager = manager
        self.stop = threading.Event()
        self.max_running = 0

    def run(self):
        while not self.stop.is_set():
            running = sum(1 for j in self.manager.list() if j.status == "running")
            self.max_running = max(self.max_running, running)
            time.sleep(0.02)


def check(label, condition, detail=""):
    mark = "ok  " if condition else "FAIL"
    print(f"  [{mark}] {label}{('  ' + detail) if detail and not condition else ''}")
    if not condition:
        raise AssertionError(label)


def test_name_extraction():
    page = item_html("http://x", "7")
    check("h1 preferred over title", engine.extract_video_name(page) == "Sample Video 7")
    og = '<html><head><meta property="og:title" content="OG Name"></head><body></body></html>'
    check("og:title fallback", engine.extract_video_name(og) == "OG Name")
    titled = "<html><head><title>Brand | Tagline - Trailing Name</title></head><body></body></html>"
    check("title suffix fallback", engine.extract_video_name(titled) == "Trailing Name")
    check("empty page returns fallback", engine.extract_video_name("<html></html>", "fb") == "fb")
    check("filename strips bad chars", engine.sanitize_filename('a/b:c*d?e"f<g>h|i') == "a b c d e f g h i")
    check("filename caps length", len(engine.sanitize_filename("x" * 400)) == 100)
    check("filename reserved name", engine.sanitize_filename("CON") == "_CON")
    check("mp4 name keeps stem", engine.mp4_filename("My Clip", "items_9") == "My Clip [items_9].mp4")
    check("mp4 name empty falls back", engine.mp4_filename("", "items_9") == "items_9.mp4")


def test_link_parsing():
    check("absolute URL kept", engine.normalize_link("https://example.com/x") == "https://example.com/x")
    check("protocol-relative URL fixed", engine.normalize_link("//example.com/x") == "https://example.com/x")
    check("UI text ignored", engine.normalize_link("failed Retry") is None)
    check("button text ignored", engine.normalize_link("Copy link") is None)
    check("relative path ignored", engine.normalize_link("/hls/abc.m3u8") is None)
    check("comment ignored", engine.normalize_link("# note") is None)
    check("script URL ignored", engine.normalize_link("https://st.example.com/main.js") is None)
    check("image URL ignored", engine.normalize_link("https://example.com/poster.png") is None)
    check("playlist URL kept", engine.normalize_link("https://example.com/a.m3u8") is not None)


def test_cli(fake, tmp):
    out = tmp / "cli_out"
    args = [
        sys.executable, str(ROOT / "find_m3u8_diag.py"), fake.item_url("1"),
        "--out-dir", str(out), "--delete-segments", "--workers", "4",
    ]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=180, cwd=str(tmp))
    mp4 = out / "Sample Video 1 [items_1].mp4"
    check("cli exit code 0", proc.returncode == 0, proc.stdout + proc.stderr)
    check("cli named mp4 after the video", mp4.is_file() and mp4.stat().st_size > 0, proc.stdout)
    check("cli prints the name", "Sample Video 1" in proc.stdout, proc.stdout)
    check("cli removed temp segments", not (out / "items_1_segments").exists())
    check("cli removed remote playlist", not (out / "items_1.m3u8").exists())
    check("cli finds named mp4 for skip-existing", engine.find_existing_mp4(out, "items_1") == mp4)

    again = subprocess.run(args + ["--skip-existing"], capture_output=True, text=True, timeout=180, cwd=str(tmp))
    check("cli skip-existing skips the named file", "skip" in again.stdout, again.stdout)

    # without --delete-segments the playlist and segments must be kept
    keep_out = tmp / "cli_keep"
    keep = subprocess.run(
        [sys.executable, str(ROOT / "find_m3u8_diag.py"), fake.item_url("2"),
         "--out-dir", str(keep_out), "--workers", "4"],
        capture_output=True, text=True, timeout=180, cwd=str(tmp),
    )
    check("keep run exit code 0", keep.returncode == 0, keep.stdout + keep.stderr)
    check("keep run keeps playlist", (keep_out / "items_2.m3u8").is_file())
    check("keep run keeps segments", (keep_out / "items_2_segments").is_dir())
    check("keep run still makes mp4", (keep_out / "Sample Video 2 [items_2].mp4").is_file())


def test_envelope(site, tmp):
    env = dict(os.environ)
    env["YASY_ENVELOPE_ORIGIN"] = site.base

    log = tmp / "envelope.log"
    out = tmp / "env_out"
    args = [
        sys.executable, str(ROOT / "find_m3u8_diag.py"), site.item_url(),
        "--out-dir", str(out), "--delete-segments", "--workers", "4",
        "--log", str(log),
    ]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=240, cwd=str(tmp), env=env)
    mp4 = out / "Envelope Video [items_60].mp4"
    check("envelope cli exit code 0", proc.returncode == 0, proc.stdout + proc.stderr)
    check("envelope mp4 produced", mp4.is_file() and mp4.stat().st_size > 10_000, proc.stdout)
    check("envelope temp segments removed", not (out / "items_60_segments").exists())
    check("envelope playlist removed", not (out / "items_60.m3u8").exists())
    check("envelope key removed", not list(out.glob("items_60*.key")))

    text = log.read_text(encoding="utf-8")
    check("log used the drm-key token", "issued by /drm-key" in text)
    check("log names the envelope", "PLAYLIST ENVELOPE" in text)
    check("log found the AES key", "AES-128 key           yes (16 bytes)" in text)

    keep_out = tmp / "env_keep"
    keep = subprocess.run(
        [sys.executable, str(ROOT / "find_m3u8_diag.py"), site.item_url(),
         "--out-dir", str(keep_out), "--no-mp4", "--log", str(tmp / "env_keep.log")],
        capture_output=True, text=True, timeout=240, cwd=str(tmp), env=env,
    )
    playlist = keep_out / "items_60.m3u8"
    key = keep_out / "items_60.key"
    check("no-mp4 run exit code 0", keep.returncode == 0, keep.stdout + keep.stderr)
    check("no-mp4 saved the playlist", playlist.is_file())
    check("no-mp4 saved the local key", key.is_file() and key.read_bytes() == ENVELOPE_KEY)
    body = playlist.read_text(encoding="utf-8") if playlist.is_file() else ""
    check("saved playlist points at the local key", 'URI="items_60.key"' in body, body[:300])
    check("saved playlist keeps remote segments", "/eseg_0.jpg" in body)


def test_web_api(fake, tmp):
    settings = webui.sanitize_settings({"out_dir": "out", "workers": 4, "delete_segments": True, "mode": "queue"})
    manager = webui.JobManager(tmp, settings)
    server = webui.Server(("127.0.0.1", 0), webui.Handler)
    server.manager = manager
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api = WebApi(f"http://127.0.0.1:{server.server_address[1]}")

    try:
        # --- non-link lines are ignored ---
        status, payload = api.json(
            "POST",
            "/api/jobs",
            {"links": "failed Retry\nCopy link\nDelete\n/hls/abc.m3u8"},
        )
        check("junk lines create no jobs", status == 200 and len(payload.get("created", [])) == 0, str(payload))

        # --- single job through the API ---
        status, payload = api.json("POST", "/api/jobs", {"links": fake.item_url("10")})
        check("create job returns 200", status == 200, str(payload))
        check("job created", len(payload.get("created", [])) == 1)

        job = wait_for(lambda: next((j for j in api.state()["jobs"] if j["link"] == fake.item_url("10") and j["status"] in ("done", "failed")), None), timeout=120)
        check("job finished", job is not None)
        check("job done", job and job["status"] == "done", job and job.get("error", ""))
        check("job title is the video name", job and job["title"] == "Sample Video 10", job and job.get("title"))
        check("job file named after the video", job and job["file"] == "Sample Video 10 [items_10].mp4", job and job.get("file"))
        mp4 = tmp / "out" / "Sample Video 10 [items_10].mp4"
        check("mp4 exists", mp4.is_file() and mp4.stat().st_size > 0)
        check("temp segments deleted", not (tmp / "out" / "items_10_segments").exists())
        check("remote playlist deleted", not (tmp / "out" / "items_10.m3u8").exists())
        check("job has no leftover playlist path", job and not job.get("m3u8"), job and job.get("m3u8"))

        # --- log endpoint ---
        status, log_payload = api.json("GET", f"/api/jobs/{job['id']}/log")
        check("log endpoint 200", status == 200)
        check("log has content", "STEP 5" in log_payload.get("log", ""))
        check("log records the name", "video name" in log_payload.get("log", ""))

        # --- media listing ---
        status, media = api.json("GET", "/api/media")
        check("media lists the named mp4", any(f["name"] == mp4.name for f in media.get("files", [])))

        # --- range streaming (unicode + spaces + brackets in the name) ---
        size = mp4.stat().st_size
        media_url = api.base + "/media/" + urllib.parse.quote(mp4.name)
        req = urllib.request.Request(media_url, headers={"Range": "bytes=0-99"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            check("range status 206", resp.status == 206, str(resp.status))
            check("range length 100", len(body) == 100, str(len(body)))
            check("content-range header", resp.headers.get("Content-Range") == f"bytes 0-99/{size}", resp.headers.get("Content-Range"))
        with urllib.request.urlopen(urllib.request.Request(media_url), timeout=30) as resp:
            full = resp.read()
            check("full length matches", len(full) == size and resp.status == 200)
        bad = urllib.request.Request(api.base + "/media/..%2f..%2ffind_m3u8_diag.py")
        try:
            with urllib.request.urlopen(bad, timeout=30) as resp:
                check("traversal blocked", False, str(resp.status))
        except urllib.error.HTTPError as exc:
            check("traversal blocked", exc.code == 404, str(exc.code))

        # --- settings round trip ---
        status, updated = api.json("POST", "/api/settings", {"mode": "concurrent", "max_jobs": 3, "workers": 6})
        check("settings saved", updated.get("settings", {}).get("workers") == 6)
        status, partial = api.json("POST", "/api/settings", {"max_jobs": 5})
        merged = partial.get("settings", {})
        check("partial settings keep mode", merged.get("mode") == "concurrent", str(merged))
        check("partial settings keep workers", merged.get("workers") == 6, str(merged))
        check("partial settings applied", merged.get("max_jobs") == 5, str(merged))

        # --- duplicate link is skipped while active ---
        FAKE["segment_count"] = 4
        FAKE["segment_delay"] = 0.15
        api.json("POST", "/api/settings", {"mode": "queue", "workers": 4})
        status, payload = api.json("POST", "/api/jobs", {"links": [fake.item_url("20"), fake.item_url("20")]})
        check("duplicate skipped", len(payload.get("created", [])) == 1 and len(payload.get("skipped", [])) == 1, str(payload))
        wait_for(lambda: all(j["status"] in ("done", "failed") for j in api.state()["jobs"] if "items_id=20" in j["link"]), timeout=120)

        # --- queue mode: one at a time ---
        api.json("POST", "/api/jobs/clear")
        api.json("POST", "/api/settings", {"mode": "queue", "max_jobs": 4})
        sampler = Sampler(manager)
        sampler.start()
        api.json("POST", "/api/jobs", {"links": [fake.item_url(str(n)) for n in (21, 22, 23)]})
        wait_for(lambda: len([j for j in manager.list() if j.status in ("done", "failed")]) >= 3, timeout=180)
        sampler.stop.set()
        sampler.join(timeout=2)
        check("queue runs one at a time", sampler.max_running == 1, f"max={sampler.max_running}")

        # --- concurrent mode: two at a time ---
        api.json("POST", "/api/jobs/clear")
        api.json("POST", "/api/settings", {"mode": "concurrent", "max_jobs": 2, "workers": 8})
        sampler = Sampler(manager)
        sampler.start()
        api.json("POST", "/api/jobs", {"links": [fake.item_url(str(n)) for n in (31, 32, 33)]})
        wait_for(lambda: len([j for j in manager.list() if j.status in ("done", "failed")]) >= 3, timeout=180)
        sampler.stop.set()
        sampler.join(timeout=2)
        check("concurrent reached 2", sampler.max_running >= 2, f"max={sampler.max_running}")
        check("concurrent never exceeded 2", sampler.max_running <= 2, f"max={sampler.max_running}")

        # --- cancel a running job ---
        api.json("POST", "/api/jobs/clear")
        FAKE["segment_count"] = 60
        FAKE["segment_delay"] = 0.1
        api.json("POST", "/api/settings", {"mode": "queue", "max_jobs": 1, "workers": 4})
        status, payload = api.json("POST", "/api/jobs", {"links": [fake.item_url("40")]})
        job_id = payload["created"][0]["id"]
        wait_for(lambda: next((j for j in manager.list() if j.id == job_id and j.status == "running" and j.done >= 1), None), timeout=60)
        status, res = api.json("POST", f"/api/jobs/{job_id}/cancel")
        check("cancel accepted", status == 200 and res.get("ok"))
        cancelled = wait_for(lambda: next((j for j in manager.list() if j.id == job_id and j.status == "cancelled"), None), timeout=60)
        check("job cancelled", cancelled is not None)
        check("cancelled job has no mp4", engine.find_existing_mp4(tmp / "out", "items_40") is None)

        # --- retry the cancelled job ---
        status, res = api.json("POST", f"/api/jobs/{job_id}/retry")
        check("retry accepted", status == 200 and res.get("ok"))
        retried = wait_for(lambda: next((j for j in manager.list() if j.id == job_id and j.status in ("done", "failed")), None), timeout=180)
        check("retry finished", retried is not None)
        check("retry produced mp4", (tmp / "out" / "Sample Video 40 [items_40].mp4").is_file())

        # --- delete job record and files ---
        status, res = api.json("DELETE", f"/api/jobs/{job_id}?files=1")
        check("delete job", status == 200 and res.get("ok"))
        check("delete removed mp4", not (tmp / "out" / "Sample Video 40 [items_40].mp4").exists())

        return manager, api, server
    finally:
        FAKE["segment_count"] = 4
        FAKE["segment_delay"] = 0.02


def test_persistence(fake, manager, tmp):
    FAKE["segment_count"] = 4
    FAKE["segment_delay"] = 0.02
    created, _ = manager.add_links([fake.item_url("50")])
    job_id = created[0].id
    wait_for(lambda: next((j for j in manager.list() if j.id == job_id and j.status in ("done", "failed")), None), timeout=120)
    manager.shutdown()

    jobs_file = tmp / "webui_data" / "jobs.json"
    data = json.loads(jobs_file.read_text(encoding="utf-8"))
    check("jobs file written", len(data) >= 1, f"{len(data)} records")
    done_job = next(d for d in data if d["stem"] == "items_50")
    check("persisted done job", done_job["status"] == "done", done_job["status"])
    check("persisted name", done_job["title"] == "Sample Video 50", done_job["title"])

    done_job["status"] = "running"
    jobs_file.write_text(json.dumps(data), encoding="utf-8")
    settings = webui.sanitize_settings({"out_dir": "out"})
    fresh = webui.JobManager(tmp, settings)
    try:
        reloaded = fresh.find(job_id)
        check("job reloaded", reloaded is not None)
        check("running job becomes interrupted", reloaded.status == "interrupted", reloaded.status)
    finally:
        fresh.shutdown()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="vfwtest_"))
    global TS_BYTES
    TS_BYTES = make_ts(tmp / "sample.ts")
    fake = FakeSite()
    envelope = EnvelopeSite() if HAVE_CRYPTO else None
    print(f"fake site on port {fake.port}, work dir {tmp}")
    if envelope:
        print(f"envelope site on port {envelope.port}")
    try:
        print("Name extraction")
        test_name_extraction()
        print("Link parsing")
        test_link_parsing()
        print("CLI engine")
        test_cli(fake, tmp)
        if envelope:
            print("New /__kx/ envelope + AES-128")
            test_envelope(envelope, tmp)
        else:
            print("Envelope tests skipped: cryptography is not installed")
        print("Web API, scheduler, cancel/retry, media")
        manager, api, server = test_web_api(fake, tmp)
        print("Persistence")
        test_persistence(fake, manager, tmp)
        server.shutdown()
        server.server_close()
        print("\nALL OFFLINE TESTS PASSED")
        return 0
    except AssertionError as exc:
        print(f"\nTEST FAILED: {exc}")
        return 1
    finally:
        if envelope:
            envelope.close()
        fake.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
