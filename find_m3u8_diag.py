#!/usr/bin/env python3
"""Noisy first-pass probe for cookie-gated video pages.

Goal: given a page URL, print enough evidence to see
  - whether the JS cookie gate fired
  - whether the gate will issue a vfy token
  - where the playlist URL is buried
  - whether that URL is actually #EXTM3U

After the playlist is found, STEP 5 writes a local .m3u8 with the remote
URLs, then downloads every segment (and any URI= tag target, e.g. an init
map or key) with Python and rewrites a second local playlist that points
at those files. ffmpeg is then only asked to remux local files.

Once the mp4 exists, the saved playlist and the segment files are temp
artifacts: --delete-segments (and the web UI by default) removes both, so
only the mp4 is left in the output folder. A failed run keeps them.

Newer pages add a second handshake after the vfy cookie. /hls/<32-hex>.m3u8
is not served as plain HLS; the player script (ykk-yd.js) opens an envelope
at https://yavidssgood.com/__kx/ using ECDH P-256 -> HKDF-SHA256 -> AES-GCM.
The decrypted JSON carries the playlist text plus the 16-byte AES-128 key
for its segments. That handshake is repeated here in Python. It needs the
"cryptography" package (pip install cryptography); old-style playlists still
work without it.

Why not let ffmpeg fetch the segments itself: this Windows ffmpeg build
uses the built-in Schannel TLS stack, whose handshake to the video host
behind Cloudflare fails with "Creating security context failed
(0x80090326)". Python's TLS stack reaches the same host, so Python does
the downloading. Segment files on this site are often named .jpg; ffmpeg
still needs -allowed_extensions ALL to read them from disk.

Downloads run several files at once and keep the encrypted connection
open between files. Links can be passed one per line in a text file, and
several links are processed at the same time.

Usage:
    python3 find_m3u8_diag.py "https://site/?_Action=items&items_id=12345"
    python3 find_m3u8_diag.py --input-file links.txt
    python3 find_m3u8_diag.py --input-file links.txt --workers 16 --items 4
    python3 find_m3u8_diag.py URL --out-dir ./out --no-mp4
    python3 find_m3u8_diag.py URL --log /tmp/yas.log

Each link writes its own log file. The terminal prints one line per link
plus a final tally.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit
from urllib.request import Request, urlopen

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.6613.99 Mobile Safari/537.36"
)

GATE_MARKERS = (
    "확인 중",
    "잠시만 기다려주세요",
    "JavaScript와 쿠키를 허용해주세요",
    'document.cookie="vfy=',
    "document.cookie='vfy=",
)

PATTERNS = {
    "data-video-url": re.compile(r"""data-video-url=["']([^"']+)["']""", re.I),
    "data-src": re.compile(r"""data-src=["']([^"']+)["']""", re.I),
    "m3u8_url": re.compile(r"""https?://[^\s"'<>\\]+\.m3u8[^\s"'<>\\]*""", re.I),
    "mp4_url": re.compile(r"""https?://[^\s"'<>\\]+\.mp4[^\s"'<>\\]*""", re.I),
    "shtml_url": re.compile(r"""https?://[^\s"'<>\\]+\.shtml[^\s"'<>\\]*""", re.I),
    "source_src": re.compile(r"""<source[^>]+src=["']([^"']+)["']""", re.I),
    "video_src": re.compile(r"""<video[^>]+src=["']([^"']+)["']""", re.I),
    "iframe_src": re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.I),
    "flowplayer": re.compile(r"flowplayer", re.I),
    "hls.js": re.compile(r"hls\.js", re.I),
}

SEGMENT_TIMEOUT = 120
SEGMENT_RETRIES = 3
URI_ATTR = re.compile(r"""URI=["']([^"']+)["']""", re.I)
VFY_TOKEN = re.compile(r"[a-f0-9]{32}\.[a-f0-9]{16}")

# Playlists that the player script unwraps through the /__kx/ envelope.
HLS_ITEM_RE = re.compile(r"/hls/([0-9A-Fa-f]{32})\.m3u8$")
FOLDER_ITEM_RE = re.compile(r"^/([0-9A-Fa-f]{32})/items1\.(?:m3u8|shtml)$")
KEY_URI_RE = re.compile(r"/__k/([0-9A-Fa-f]{32})$")
RELAY_PATH_RE = re.compile(r"^/media/[A-Za-z0-9_-]{40,7000}(?:\.shtml|/index\.m3u8)?$")

# ykk-yd.js hardcodes this origin. The environment override lets the
# offline self-test point the handshake at its own fake server.
ENVELOPE_ORIGIN = os.environ.get("YASY_ENVELOPE_ORIGIN", "https://yavidssgood.com").rstrip("/")
ENVELOPE_BATCH = 8


class ProbeLog:
    """A line writer shared by the threads working on one link."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fp = path.open("w", encoding="utf-8")
        self._lock = threading.Lock()

    def __call__(self, text: object = "") -> None:
        line = text if isinstance(text, str) else repr(text)
        with self._lock:
            self._fp.write(line + "\n")
            self._fp.flush()

    def hr(self, title: str) -> None:
        self("\n" + "=" * 72)
        self(title)
        self("=" * 72)

    def close(self) -> None:
        with self._lock:
            self._fp.flush()
            self._fp.close()


class Cancelled(Exception):
    """Raised when a running job is asked to stop."""


class Progress:
    """A segment-count progress bar on the terminal.

    With one link the bar is rewritten in place. With several links at once,
    each link gets its own line printed at 5% steps so the lines do not
    overwrite one another.
    """

    BAR_WIDTH = 30

    def __init__(self, single: bool) -> None:
        self.single = bool(single) and sys.stdout.isatty()
        self._lock = threading.Lock()
        self._active: set[str] = set()
        self._last_step: dict[str, int] = {}

    def update(self, label: str, done: int, total: int, bytes_done: int = 0) -> None:
        if total <= 0:
            return
        fraction = done / total
        filled = int(self.BAR_WIDTH * fraction)
        bar = "#" * filled + "-" * (self.BAR_WIDTH - filled)
        line = f"{label} [{bar}] {done}/{total} {int(fraction * 100):3d}%"
        with self._lock:
            if self.single:
                self._active.add(label)
                sys.stdout.write("\r" + line)
                sys.stdout.flush()
                return
            step = min(19, int(fraction * 20))
            if self._last_step.get(label) != step or done == total:
                self._last_step[label] = step
                sys.stdout.write(line + "\n")
                sys.stdout.flush()

    def finish(self, label: str) -> None:
        with self._lock:
            if self.single and label in self._active:
                sys.stdout.write("\n")
                sys.stdout.flush()
                self._active.discard(label)


def snippet(text: str, n: int = 400) -> str:
    compact = re.sub(r"[ \t]+", " ", text)
    compact = re.sub(r"\n{3,}", "\n\n", compact)
    if len(compact) <= n:
        return compact
    return compact[:n] + f"\n  … [{len(text)} bytes total]"


def looks_like_playlist(text: str) -> bool:
    head = text.lstrip("\ufeff \r\n")
    return head.startswith("#EXTM3U") or "#EXTINF:" in head[:800]


def looks_like_gate(text: str) -> bool:
    return any(m in text for m in GATE_MARKERS)


WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_filename(text: str, max_len: int = 100) -> str:
    if not text:
        return ""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    if name.upper() in WINDOWS_RESERVED:
        name = "_" + name
    return name


def extract_video_name(page_html: str, fallback: str | None = None) -> str:
    """Pull the video's own name out of the item page.

    Prefers the page's main heading, then an og:title tag, then the part of
    the browser title after the site's branding (the trailing " - name").
    """
    match = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.I | re.S)
    if match:
        text = clean_text(match.group(1))
        if text:
            return text

    match = re.search(
        r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)""", page_html, re.I
    )
    if match:
        text = clean_text(match.group(1))
        if text:
            return text

    match = re.search(r"<title>(.*?)</title>", page_html, re.I | re.S)
    if match:
        text = clean_text(match.group(1))
        if text:
            for separator in (" - ", " | "):
                if separator in text:
                    tail = [part.strip() for part in text.split(separator) if part.strip()]
                    if tail:
                        return tail[-1]
            return text

    return fallback or ""


def mp4_filename(video_name: str, stem: str) -> str:
    clean = sanitize_filename(video_name)
    return f"{clean} [{stem}].mp4" if clean else f"{stem}.mp4"


def find_existing_mp4(out_dir: Path, stem: str) -> Path | None:
    exact = out_dir / f"{stem}.mp4"
    if exact.is_file():
        return exact
    if out_dir.is_dir():
        suffix = f"[{stem}].mp4"
        for path in out_dir.glob("*.mp4"):
            if path.name.endswith(suffix):
                return path
    return None


class AttrCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag in {"video", "source", "iframe"} or any(k.startswith("data-") for k in ad):
            bits = [f"<{tag}"]
            for k, v in ad.items():
                if k in {
                    "src",
                    "data-src",
                    "data-video-url",
                    "data-url",
                    "data-file",
                    "data-stream",
                    "poster",
                    "class",
                    "id",
                    "type",
                } or "video" in k or "src" in k or "hls" in k or "m3u" in k:
                    bits.append(f'{k}="{v[:180]}"')
            if len(bits) > 1:
                self.found_tags.append(" ".join(bits) + ">")


def build_headers(
    ua: str,
    cookie: str | None = None,
    referer: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/vnd.apple.mpegurl,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
    }
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    return headers


def cookie_for(url: str, cookie: str | None, cookie_host: str | None) -> str | None:
    """Return the minted vfy cookie only for the host that issued it.

    A browser never sends a host-only cookie to another domain, and the
    segment CDNs do not need it.
    """
    if not cookie or not cookie_host:
        return None
    if urlsplit(url).netloc.lower() != cookie_host.lower():
        return None
    return cookie


def http_get(
    url: str,
    ua: str,
    cookie: str | None = None,
    referer: str | None = None,
    extra: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 25,
) -> dict:
    headers = build_headers(ua, cookie=cookie, referer=referer, extra=extra)

    started = time.time()
    result = {
        "url": url,
        "ok": False,
        "status": None,
        "final_url": None,
        "elapsed_s": None,
        "headers": {},
        "set_cookie": [],
        "body": b"",
        "error": None,
        "request_headers": headers,
    }
    try:
        req = Request(url, data=data, headers=headers)
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            result.update(
                {
                    "ok": True,
                    "status": getattr(resp, "status", 200),
                    "final_url": resp.geturl(),
                    "headers": dict(resp.headers.items()),
                    "set_cookie": resp.headers.get_all("Set-Cookie") or [],
                    "body": body,
                }
            )
    except HTTPError as exc:
        result["status"] = exc.code
        result["error"] = f"HTTPError {exc.code} {exc.reason}"
        result["headers"] = dict(exc.headers.items()) if exc.headers else {}
        try:
            result["body"] = exc.read() or b""
        except Exception:
            pass
    except URLError as exc:
        result["error"] = f"URLError {exc.reason}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["elapsed_s"] = round(time.time() - started, 3)
    return result


def mint_vfy(origin: str, ua: str, referer: str, emit: ProbeLog) -> tuple[str, str]:
    """Ask the gate endpoint for the token that belongs in the vfy cookie.

    The gate page fetches /drm-key?issue=1 with X-Requested-With and accepts
    a token shaped like 32 hex chars, a dot, then 16 hex chars. A made-up
    value no longer passes, so call the same endpoint and replay its token.
    Keep the old random value as a fallback for hosts without the endpoint.
    """
    endpoint = urljoin(origin, "/drm-key?issue=1")
    res = http_get(
        endpoint,
        ua,
        referer=referer,
        extra={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest"},
    )
    token = res["body"].decode("utf-8", "replace").strip()
    emit(f"  token endpoint        {endpoint}")
    emit(f"  token response        ok={res['ok']} status={res['status']} bytes={len(res['body'])}")
    if res["error"]:
        emit(f"  token error           {res['error']}")
    if res["ok"] and VFY_TOKEN.fullmatch(token):
        return token, "issued by /drm-key"

    emit(f"  token body            {snippet(token, 200)!r}")
    return secrets.token_hex(16), "random fallback (endpoint unavailable)"


_CRYPTO = None


class EnvelopeError(RuntimeError):
    """The /__kx/ handshake could not produce a playlist."""


def _crypto():
    """Import the ECDH/HKDF/AES-GCM pieces only when they are needed."""
    global _CRYPTO
    if _CRYPTO is None:
        try:
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        except ImportError as exc:
            raise EnvelopeError(
                "the new playlist handshake needs the 'cryptography' package "
                "(pip install cryptography)"
            ) from exc
        _CRYPTO = (ec, serialization, hashes, HKDF, AESGCM)
    return _CRYPTO


def envelope_id_for(url: str) -> str | None:
    """The 32-hex folder id that the envelope endpoint knows this URL by."""
    path = urlparse(url).path
    match = HLS_ITEM_RE.search(path) or FOLDER_ITEM_RE.match(path)
    return match.group(1).upper() if match else None


def key_id_for(url: str) -> str | None:
    """The 32-hex id of an #EXT-X-KEY URI (/__k/<id>)."""
    match = KEY_URI_RE.search(urlparse(url).path)
    return match.group(1).upper() if match else None


def _open_envelope_batch(ids: list[str], ua: str, referer: str) -> dict:
    ec, serialization, hashes, HKDF, AESGCM = _crypto()

    private = ec.generate_private_key(ec.SECP256R1())
    public_b64 = base64.b64encode(
        private.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
    ).decode("ascii")
    payload = json.dumps({"i": ids, "p": public_b64}).encode("utf-8")
    origin = "{uri.scheme}://{uri.netloc}".format(uri=urlparse(referer))

    res = http_get(
        ENVELOPE_ORIGIN + "/__kx/",
        ua,
        referer=referer,
        data=payload,
        extra={
            "Accept": "*/*",
            "Content-Type": "text/plain",
            "Origin": origin,
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        },
        timeout=30,
    )
    if not res["ok"]:
        reason = res["error"] or f"HTTP {res['status']}"
        raise EnvelopeError(f"key exchange failed: {reason}")

    try:
        sealed = json.loads(res["body"].decode("utf-8"))
        server_key = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), base64.b64decode(sealed["s"])
        )
        shared = private.exchange(ec.ECDH(), server_key)
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=base64.b64decode(sealed["a"]),
            info=b"ykk3|batch",
        ).derive(shared)
        clear = AESGCM(key).decrypt(
            base64.b64decode(sealed["n"]),
            base64.b64decode(sealed["c"]),
            ",".join(ids).encode("utf-8"),
        )
        package = json.loads(clear.decode("utf-8"))
    except (KeyError, TypeError, ValueError) as exc:
        raise EnvelopeError(f"unexpected key exchange response: {exc}") from exc
    except Exception as exc:
        raise EnvelopeError(
            f"key exchange decrypt failed: {type(exc).__name__}: {exc}"
        ) from exc

    items: dict[str, dict] = {}
    for raw_id, raw in (package.get("items") or {}).items():
        if not isinstance(raw, dict):
            continue
        playlist = raw.get("m")
        key_bytes = None
        if raw.get("k"):
            try:
                candidate = base64.b64decode(raw["k"])
            except (TypeError, ValueError):
                candidate = b""
            if len(candidate) == 16:
                key_bytes = candidate
        if isinstance(playlist, str) and playlist:
            items[str(raw_id).upper()] = {"m": playlist, "k": key_bytes}
    return items


def open_envelope(ids: list[str], ua: str, referer: str) -> dict:
    """Unwrap /hls/<id>.m3u8 playlists through the /__kx/ handshake."""
    wanted = [value.upper() for value in dict.fromkeys(ids)]
    items: dict[str, dict] = {}
    for start in range(0, len(wanted), ENVELOPE_BATCH):
        batch = wanted[start:start + ENVELOPE_BATCH]
        last: EnvelopeError | None = None
        for attempt in range(1, 4):
            try:
                items.update(_open_envelope_batch(batch, ua, referer))
                last = None
                break
            except EnvelopeError as exc:
                last = exc
                if attempt < 3:
                    time.sleep(0.4 * attempt)
        if last is not None:
            raise last
    return items


def print_response(label: str, res: dict, emit: ProbeLog, body_chars: int = 500) -> None:
    emit.hr(label)
    emit(f"  requested             {res['url']}")
    emit(f"  ok                    {res['ok']}  status={res['status']}  {res['elapsed_s']}s")
    if res["error"]:
        emit(f"  error                 {res['error']}")
    emit(f"  final url             {res['final_url']}")
    emit(f"  body bytes            {len(res['body'])}")
    interesting_hdrs = [
        "Content-Type",
        "content-type",
        "Server",
        "server",
        "Set-Cookie",
        "Location",
        "x-cache-status",
        "cf-ray",
        "via",
    ]
    emit("  response headers:")
    for k, v in res["headers"].items():
        if k.lower() in {h.lower() for h in interesting_hdrs} or k.lower().startswith("x-"):
            emit(f"    {k}: {v}")
    if res["set_cookie"]:
        emit("  Set-Cookie:")
        for c in res["set_cookie"]:
            emit(f"    {c}")
    else:
        emit("  Set-Cookie:           (none)")
    text = res["body"].decode("utf-8", "replace")
    title = re.search(r"<title>([^<]+)", text, re.I)
    emit(f"  title                 {title.group(1).strip() if title else '(none)'}")
    emit(f"  looks like gate       {looks_like_gate(text)}")
    emit(f"  looks like playlist   {looks_like_playlist(text)}")
    emit("  body head:")
    for line in snippet(text, body_chars).splitlines():
        emit(f"    {line}")


def extract_signals(page_url: str, html: str) -> dict:
    parsed = urlparse(page_url)
    qs = {k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query).items()}
    hits = {}
    for name, rx in PATTERNS.items():
        found = rx.findall(html)
        if found:
            hits[name] = found if name.endswith("_url") or "src" in name or name.startswith("data") else len(found)

    collector = AttrCollector()
    try:
        collector.feed(html)
    except Exception as exc:
        collector.found_tags.append(f"(html parse error: {exc})")

    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(kind: str, raw: str) -> None:
        url = urljoin(page_url, raw.strip())
        if url and url not in seen:
            seen.add(url)
            candidates.append((kind, url))

    for raw in PATTERNS["data-video-url"].findall(html):
        add("data-video-url", raw)
    for raw in PATTERNS["m3u8_url"].findall(html):
        add("m3u8", raw)
    for raw in PATTERNS["shtml_url"].findall(html):
        add("shtml", raw)
    for raw in PATTERNS["source_src"].findall(html):
        add("source", raw)
    for raw in PATTERNS["video_src"].findall(html):
        add("video[src]", raw)

    return {
        "query": qs,
        "is_item_page": qs.get("_Action") == "items" and "items_id" in qs,
        "hits": hits,
        "tags": collector.found_tags[:30],
        "candidates": candidates,
        "script_srcs": re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html, re.I),
    }


def summarize_playlist(
    url: str,
    text: str,
    content_type: str | None = None,
    status: int | None = None,
    error: str | None = None,
    denied: bool = False,
) -> dict:
    playlist = looks_like_playlist(text)
    info = {
        "url": url,
        "ok": error is None,
        "status": status,
        "denied": denied,
        "error": error,
        "content_type": content_type,
        "bytes": len(text),
        "is_playlist": playlist,
        "is_gate": looks_like_gate(text),
        "segment_count": len(re.findall(r"^#EXTINF", text, re.M)) if playlist else 0,
        "endlist": "#EXT-X-ENDLIST" in text,
        "first_segment": None,
        "head": snippet(text, 280),
        "body": text if playlist else "",
        "keys": {},
    }
    if playlist:
        segs = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        info["first_segment"] = segs[0] if segs else None
        info["segment_exts"] = sorted(
            {Path(urlparse(s).path).suffix.lower() for s in segs if urlparse(s).path}
        )
    return info


def log_playlist_info(info: dict, emit: ProbeLog) -> None:
    emit(f"  is #EXTM3U            {info['is_playlist']}")
    emit(f"  is cookie gate        {info['is_gate']}")
    emit(f"  EXTINF lines          {info['segment_count']}")
    emit(f"  VOD (#EXT-X-ENDLIST)  {info['endlist']}")
    emit(f"  first segment         {info['first_segment']}")
    if info.get("segment_exts"):
        emit(f"  segment suffixes      {info['segment_exts']}")


def diagnose_playlist(
    url: str,
    ua: str,
    referer: str,
    emit: ProbeLog,
    cookie: str | None = None,
) -> dict:
    res = http_get(url, ua, cookie=cookie, referer=referer)
    text = res["body"].decode("utf-8", "replace")
    info = summarize_playlist(
        url,
        text,
        content_type=res["headers"].get("Content-Type") or res["headers"].get("content-type"),
        status=res["status"],
        error=res["error"],
        denied=res["status"] in (401, 403),
    )
    info["ok"] = res["ok"]
    print_response(f"PLAYLIST PROBE  {url}", res, emit, body_chars=350)
    log_playlist_info(info, emit)
    return info


def diagnose_envelope(url: str, item: dict, emit: ProbeLog) -> dict:
    text = item["m"]
    info = summarize_playlist(
        url,
        text,
        content_type="application/vnd.apple.mpegurl (envelope)",
        status=200,
    )
    emit.hr(f"PLAYLIST ENVELOPE  {url}")
    emit("  handshake             ECDH P-256 / HKDF-SHA256 / AES-GCM")
    emit(f"  playlist bytes        {len(text)}")
    emit(f"  AES-128 key           {'yes (16 bytes)' if item.get('k') else 'no'}")
    log_playlist_info(info, emit)
    return info


def maybe_save(save_dir: Path | None, name: str, data: bytes, emit: ProbeLog) -> None:
    if not save_dir:
        return
    save_dir.mkdir(parents=True, exist_ok=True)
    path = save_dir / name
    path.write_bytes(data)
    emit(f"  saved                 {path}")


def item_stem(page_url: str) -> str:
    qs = parse_qs(urlparse(page_url).query)
    item_id = (qs.get("items_id") or [None])[0]
    if item_id and item_id.isdigit():
        return f"items_{item_id}"
    host = urlparse(page_url).netloc.replace(".", "_")
    return f"{host}_{secrets.token_hex(4)}"


def rewrite_key_uris(
    text: str,
    playlist_url: str,
    keys: dict[str, bytes] | None,
    target_dir: Path,
    stem: str,
) -> tuple[str, list[Path]]:
    """Point #EXT-X-KEY URIs at local copies of envelope keys.

    The key bytes arrive with the playlist envelope, so there is no key
    URL a normal player could fetch. Writing the bytes beside the playlist
    keeps the saved .m3u8 usable in VLC/ffmpeg.
    """
    if not keys:
        return text, []

    names: dict[str, str] = {}
    written: list[Path] = []

    def replace(match: re.Match) -> str:
        target = urljoin(playlist_url, match.group(1).strip())
        kid = key_id_for(target)
        if not kid or kid not in keys:
            return match.group(0)
        name = names.get(kid)
        if name is None:
            name = f"{stem}.key" if not names else f"{stem}_{len(names) + 1}.key"
            path = target_dir / name
            path.write_bytes(keys[kid])
            names[kid] = name
            written.append(path)
        return f'URI="{name}"'

    return URI_ATTR.sub(replace, text), written


def save_playlist_file(
    out_dir: Path,
    stem: str,
    body: str,
    playlist_url: str = "",
    keys: dict[str, bytes] | None = None,
    emit: ProbeLog | None = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    text, key_paths = rewrite_key_uris(text, playlist_url, keys, out_dir, stem)
    path = out_dir / f"{stem}.m3u8"
    path.write_text(text, encoding="utf-8")
    if emit:
        for key_path in key_paths:
            emit(f"  wrote AES key         {key_path}  ({key_path.stat().st_size} bytes)")
    return path


class Downloader:
    """A fixed set of worker threads that fetch files and reuse connections.

    One instance is shared by every link, so the total number of files being
    fetched at once never exceeds the worker count, no matter how many links
    run together.
    """

    def __init__(self, workers: int) -> None:
        self.workers = max(1, int(workers))
        self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="dl")
        self._tls = threading.local()

    def _conn(self, scheme: str, netloc: str, timeout: int):
        cache = getattr(self._tls, "conns", None)
        if cache is None:
            cache = {}
            self._tls.conns = cache
        key = (scheme, netloc)
        conn = cache.get(key)
        if conn is None:
            if scheme == "https":
                # Do not pass a context here. When http.client builds its own
                # default context it enables TLS post-handshake authentication
                # and advertises ALPN http/1.1; the segment host returns 403 to
                # requests that lack them.
                conn = http.client.HTTPSConnection(netloc, timeout=timeout)
            else:
                conn = http.client.HTTPConnection(netloc, timeout=timeout)
            cache[key] = conn
        return conn, key, cache

    def _drop(self, key, cache, conn) -> None:
        try:
            conn.close()
        except Exception:
            pass
        cache.pop(key, None)

    def fetch(
        self,
        url: str,
        ua: str,
        referer: str | None,
        dest: Path,
        timeout: int = SEGMENT_TIMEOUT,
        cancel: threading.Event | None = None,
        cookie: str | None = None,
    ) -> int:
        headers = build_headers(
            ua,
            cookie=cookie,
            referer=referer,
            extra={"Accept": "*/*", "Accept-Encoding": "identity", "Connection": "keep-alive"},
        )
        tmp = dest.with_name(dest.name + ".part")
        current = url
        for _ in range(6):
            if cancel is not None and cancel.is_set():
                raise Cancelled(dest.name)
            parts = urlsplit(current)
            if parts.scheme not in ("http", "https"):
                raise ValueError(f"unsupported scheme {parts.scheme!r} for {current}")
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            conn, key, cache = self._conn(parts.scheme, parts.netloc, timeout)
            try:
                conn.request("GET", target, headers=headers)
                resp = conn.getresponse()
            except (http.client.HTTPException, OSError):
                self._drop(key, cache, conn)
                raise

            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                resp.read()
                if not location:
                    raise http.client.HTTPException(f"HTTP {resp.status} without Location")
                current = urljoin(current, location)
                continue

            if not 200 <= resp.status < 300:
                resp.read()
                raise http.client.HTTPException(f"HTTP {resp.status} {resp.reason}")

            total = 0
            with tmp.open("wb") as fp:
                while True:
                    if cancel is not None and cancel.is_set():
                        fp.close()
                        if tmp.exists():
                            tmp.unlink()
                        raise Cancelled(dest.name)
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    fp.write(chunk)
                    total += len(chunk)
            if total == 0:
                raise ValueError("empty response body")
            tmp.replace(dest)
            return total

        raise http.client.HTTPException("too many redirects")

    def fetch_with_retries(
        self,
        url: str,
        ua: str,
        referer: str | None,
        dest: Path,
        emit: ProbeLog | None = None,
        label: str = "",
        cancel: threading.Event | None = None,
        cookie: str | None = None,
    ) -> int:
        last: Exception | None = None
        for attempt in range(1, SEGMENT_RETRIES + 1):
            if cancel is not None and cancel.is_set():
                raise Cancelled(dest.name)
            try:
                return self.fetch(url, ua, referer, dest, cancel=cancel, cookie=cookie)
            except Cancelled:
                raise
            except Exception as exc:
                last = exc
                if emit:
                    emit(
                        f"  retry {attempt}/{SEGMENT_RETRIES} {label or dest.name}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                if attempt < SEGMENT_RETRIES:
                    delay = min(2 * attempt, 5)
                    if cancel is not None:
                        if cancel.wait(delay):
                            raise Cancelled(dest.name)
                    else:
                        time.sleep(delay)
        raise RuntimeError(f"{type(last).__name__}: {last}")

    def close(self) -> None:
        self.pool.shutdown(wait=True)


def local_name_for(url: str, index: int, used: dict[str, int]) -> str:
    raw = Path(urlparse(url).path).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._") or f"part_{index:04d}"
    if name not in used:
        used[name] = 0
        return name
    used[name] += 1
    if "." in name:
        stem, ext = name.rsplit(".", 1)
        return f"{stem}_{used[name]}.{ext}"
    return f"{name}_{used[name]}"


def fetch_segments_to_local(
    playlist_text: str,
    playlist_url: str,
    ua: str,
    referer: str,
    seg_dir: Path,
    stem: str,
    downloader: Downloader,
    emit: ProbeLog,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
    cookie: str | None = None,
    cookie_host: str | None = None,
    keys: dict[str, bytes] | None = None,
) -> dict:
    """Download every segment and every URI= target with Python.

    Writes a rewritten playlist inside seg_dir that references the local
    file names, so ffmpeg never has to open a TLS connection. AES-128 key
    URIs that arrived through the envelope are written out as local files.
    """
    lines = playlist_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    seg_dir.mkdir(parents=True, exist_ok=True)

    used: dict[str, int] = {}
    plan: list[tuple[str, str]] = []
    local_lines: list[str] = []
    local_keys: dict[str, str] = {}

    def schedule(raw: str) -> str:
        full = urljoin(playlist_url, raw.strip())
        name = local_name_for(full, len(plan), used)
        plan.append((full, name))
        return name

    def schedule_uri(raw: str) -> str:
        full = urljoin(playlist_url, raw.strip())
        kid = key_id_for(full)
        if kid and keys and kid in keys:
            name = local_keys.get(kid)
            if name is None:
                name = f"key_{kid.lower()}.bin"
                path = seg_dir / name
                if not path.exists() or path.stat().st_size != len(keys[kid]):
                    path.write_bytes(keys[kid])
                local_keys[kid] = name
            return name
        return schedule(full)

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if URI_ATTR.search(line):
                local_lines.append(URI_ATTR.sub(lambda m: f'URI="{schedule_uri(m.group(1))}"', line))
            else:
                local_lines.append(line)
            continue
        local_lines.append(schedule(stripped))

    total = len(plan)
    emit(f"  files to fetch        {total}  (up to {downloader.workers} at once)")
    if local_keys:
        emit(f"  AES keys on disk      {len(local_keys)}")

    fetched = 0
    skipped = 0
    bytes_total = 0
    failed: list[tuple[str, str]] = []

    jobs = []
    for i, (url, name) in enumerate(plan, 1):
        dest = seg_dir / name
        if dest.exists() and dest.stat().st_size > 0:
            skipped += 1
            bytes_total += dest.stat().st_size
            continue
        fut = downloader.pool.submit(
            downloader.fetch_with_retries,
            url,
            ua,
            referer,
            dest,
            emit,
            name,
            cancel,
            cookie_for(url, cookie, cookie_host),
        )
        jobs.append((fut, url, name))

    pending = len(jobs)
    if skipped:
        emit(f"  already on disk       {skipped}")
    emit(f"  queued                {pending}")
    if progress and pending:
        progress.update(stem, skipped, total, bytes_total)

    done = 0
    cancelled = False
    futures = {fut: (url, name) for fut, url, name in jobs}
    for fut in as_completed(futures):
        url, name = futures[fut]
        done += 1
        try:
            size = fut.result()
            fetched += 1
            bytes_total += size
            emit(f"  [{done}/{pending}] ok    {name}  {size / 1048576:.2f} MB")
        except Cancelled:
            cancelled = True
        except Exception as exc:
            failed.append((url, f"{type(exc).__name__}: {exc}"))
            emit(f"  [{done}/{pending}] FAIL  {name}  {exc}")
        if progress:
            progress.update(stem, skipped + fetched + len(failed), total, bytes_total)
        if cancelled or (cancel is not None and cancel.is_set()):
            cancelled = True
            for other in futures:
                other.cancel()
            break
    if progress:
        progress.finish(stem)

    local_playlist = seg_dir / f"{stem}.local.m3u8"
    local_playlist.write_text("\n".join(local_lines).rstrip("\n") + "\n", encoding="utf-8")
    emit(f"  local playlist        {local_playlist}")
    emit(
        f"  fetched={fetched}  skipped={skipped}  failed={len(failed)}  "
        f"downloaded={bytes_total / 1048576:.1f} MB"
    )

    return {
        "ok": not failed and not cancelled,
        "cancelled": cancelled,
        "total": total,
        "fetched": fetched,
        "skipped": skipped,
        "failed": failed,
        "bytes": bytes_total,
        "local_playlist": local_playlist,
    }


def mux_mp4(
    playlist_path: Path,
    mp4_path: Path,
    timeout: int,
    emit: ProbeLog,
) -> dict:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {"ok": False, "error": "ffmpeg not found on PATH", "cmd": None}

    tmp = mp4_path.with_name(mp4_path.stem + ".tmp.mp4")
    if tmp.exists():
        tmp.unlink()

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-stats",
        "-n",
        "-protocol_whitelist",
        "file,crypto",
        "-allowed_extensions",
        "ALL",
        "-allowed_segment_extensions",
        "ALL",
        "-extension_picky",
        "0",
        "-i",
        str(playlist_path),
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        str(tmp),
    ]
    emit(f"  ffmpeg cmd            {' '.join(cmd)}")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if tmp.exists():
            tmp.unlink()
        return {"ok": False, "error": f"ffmpeg timed out after {timeout}s", "cmd": cmd}

    emit(f"  ffmpeg rc             {proc.returncode}")
    if proc.stderr.strip():
        emit("  ffmpeg stderr:")
        for line in proc.stderr.strip().splitlines()[-30:]:
            emit(f"    {line}")

    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink()
        err = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else f"ffmpeg exit {proc.returncode}"
        return {"ok": False, "error": err, "cmd": cmd}

    tmp.replace(mp4_path)
    return {"ok": True, "error": None, "cmd": cmd, "bytes": mp4_path.stat().st_size}


def run_probe(
    args: argparse.Namespace,
    page_url: str,
    emit: ProbeLog,
    downloader: Downloader,
    progress: Progress | None = None,
    stage=None,
    cancel: threading.Event | None = None,
) -> dict:
    def mark(name: str) -> None:
        if stage:
            stage(name)

    def is_cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    def cancel_result() -> dict:
        emit("  CANCELLED: stopping after the current step.")
        return {
            "rc": -1,
            "cancelled": True,
            "playlists": [],
            "m3u8": None,
            "mp4": None,
            "title": None,
            "error": "cancelled",
        }

    normalized = normalize_link(page_url)
    if normalized is None:
        emit(f"  DIAG: not an absolute http(s) URL: {page_url}")
        return {
            "rc": 2,
            "playlists": [],
            "title": None,
            "error": "link is not an absolute http(s) URL",
        }
    page_url = normalized

    ua = ANDROID_UA if args.android else DESKTOP_UA
    origin = "{uri.scheme}://{uri.netloc}/".format(uri=urlparse(page_url))

    emit("find_m3u8_diag")
    emit(f"  target                {page_url}")
    emit(f"  origin                {origin}")
    emit(f"  ua                    {ua}")

    token, token_source = mint_vfy(origin, ua, page_url, emit)
    minted = "vfy=" + token
    emit(f"  minted cookie         {minted}")
    emit(f"  token source          {token_source}")

    if is_cancelled():
        return cancel_result()

    # --- step 1: no cookie, prove the gate ---
    mark("gate")
    gate_res = None
    if not args.skip_nocookie:
        gate_res = http_get(page_url, ua)
        print_response("STEP 1  no cookie (expect JS gate)", gate_res, emit, body_chars=600)
        maybe_save(args.save_dir, "01_no_cookie.html", gate_res["body"], emit)
        if gate_res["ok"] and not looks_like_gate(gate_res["body"].decode("utf-8", "replace")):
            emit("  DIAG: gate did NOT fire. Cookie may already be optional on this URL.")
        elif gate_res["ok"]:
            emit("  DIAG: gate fired. Next step requests a vfy token; no browser needed.")
        if gate_res["set_cookie"]:
            emit("  DIAG: unexpected Set-Cookie on the gate. Capture those names.")
        else:
            emit("  DIAG: no Set-Cookie. vfy is set by the gate JS.")

    if is_cancelled():
        return cancel_result()

    # --- step 2: issued vfy ---
    mark("page")
    page_res = http_get(page_url, ua, cookie=minted, referer=origin)
    print_response("STEP 2  minted vfy cookie", page_res, emit, body_chars=400)
    maybe_save(args.save_dir, "02_with_vfy.html", page_res["body"], emit)
    html = page_res["body"].decode("utf-8", "replace")
    title_match = re.search(r"<title>(.*?)</title>", html, re.I | re.S)
    page_title = clean_text(title_match.group(1)) if title_match else None
    video_name = extract_video_name(html)
    if video_name:
        emit(f"  video name            {video_name}")

    if not page_res["ok"]:
        emit("\nSTOPPED: could not fetch item page with vfy cookie.")
        return {"rc": 2, "playlists": [], "title": page_title, "error": "fetch with vfy cookie failed"}
    if looks_like_gate(html) and "data-video-url" not in html:
        emit("\nSTOPPED: still on the gate after issuing vfy.")
        emit("  the gate rejected the token; it may be one-time, IP-bound, or need more headers.")
        emit("  next: re-run, try --android, inspect the token response, or open the page in a browser.")
        return {"rc": 3, "playlists": [], "title": page_title, "error": "still gated after issuing vfy"}

    if is_cancelled():
        return cancel_result()

    # --- step 3: parse page ---
    mark("parse")
    emit.hr("STEP 3  parse item HTML")
    signals = extract_signals(page_res["final_url"] or page_url, html)
    emit(f"  query params          {json.dumps(signals['query'], ensure_ascii=False)}")
    emit(f"  looks like item page  {signals['is_item_page']}")
    if not signals["is_item_page"]:
        emit("  DIAG: this is probably a listing/home URL.")
        emit("        item pages look like ?_Action=items&items_id=NNNN")
    emit("  pattern hits:")
    if signals["hits"]:
        for k, v in signals["hits"].items():
            emit(f"    {k}: {v}")
    else:
        emit("    (none)")
    emit("  interesting tags:")
    if signals["tags"]:
        for tag in signals["tags"]:
            emit(f"    {tag}")
    else:
        emit("    (none)")
    emit("  script srcs:")
    for src in signals["script_srcs"]:
        flag = "  <--- player-related" if re.search(r"hls|player|video|flow", src, re.I) else ""
        emit(f"    {src}{flag}")

    emit("  candidates:")
    if not signals["candidates"]:
        emit("    (none)  DIAG: no data-video-url / m3u8 / shtml / <source> found.")
        emit("    next: dump 02_with_vfy.html and search for player init JS.")
        return {"rc": 4, "playlists": [], "title": page_title, "error": "no playlist candidates in HTML"}
    for kind, url in signals["candidates"]:
        emit(f"    [{kind}] {url}")

    # --- step 4: probe candidates ---
    mark("playlist")
    page_final_url = page_res["final_url"] or page_url
    page_host = urlsplit(page_final_url).netloc
    playlist_hits = []
    gated: list[str] = []
    denied: list[str] = []
    envelope_problems: list[str] = []
    for kind, url in signals["candidates"]:
        if is_cancelled():
            return cancel_result()
        if urlparse(url).netloc.endswith("googletagmanager.com"):
            emit(f"\n  skip analytics iframe  {url}")
            continue
        info = None
        envelope_id = envelope_id_for(url)
        if envelope_id:
            try:
                package = open_envelope([envelope_id], ua, page_final_url)
                item = package.get(envelope_id)
                if item and item.get("m"):
                    info = diagnose_envelope(url, item, emit)
                    if item.get("k"):
                        info["keys"] = {envelope_id: item["k"]}
                else:
                    emit(f"\n  envelope has no playlist for {envelope_id}; trying a direct fetch")
            except EnvelopeError as exc:
                envelope_problems.append(f"{url}: {exc}")
                emit(f"\n  envelope failed         {exc}")
                emit("  falling back to a direct playlist fetch")
            except Exception as exc:
                envelope_problems.append(f"{url}: {type(exc).__name__}: {exc}")
                emit(f"\n  envelope failed         {type(exc).__name__}: {exc}")
                emit("  falling back to a direct playlist fetch")
        if info is None:
            info = diagnose_playlist(
                url,
                ua,
                referer=page_final_url,
                emit=emit,
                cookie=cookie_for(url, minted, page_host),
            )
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", urlparse(url).path.strip("/")) or "playlist"
        maybe_save(args.save_dir, f"03_{kind}_{safe}.txt", info["head"].encode("utf-8", "replace"), emit)
        if not info["is_playlist"] and RELAY_PATH_RE.match(urlparse(url).path):
            emit(f"    DIAG: {url}")
            emit("    uses the encrypted relay player (/media/<session>), not the /hls/ envelope.")
            emit("    this build does not implement the relay session protocol yet.")
        if info["is_playlist"]:
            playlist_hits.append((kind, url, info))
        elif info["is_gate"]:
            gated.append(url)
        elif info.get("denied"):
            denied.append(url)

    # --- verdict + save ---
    emit.hr("VERDICT")
    if not playlist_hits:
        if gated:
            emit("  every candidate returned the JS cookie gate, not a playlist.")
            emit("  DIAG: the playlist URL needs the same vfy cookie as the page.")
            emit("  next: re-run; if it still fails, the gate may bind vfy to IP or UA.")
            error = "playlist URL served the cookie gate instead of #EXTM3U"
        elif envelope_problems:
            emit("  no candidate could be unwrapped and no direct fetch was #EXTM3U.")
            emit("  envelope handshake errors:")
            for problem in envelope_problems:
                emit(f"    {problem}")
            emit("  next: install the crypto dependency (pip install cryptography),")
            emit("        then check whether the key exchange host changed.")
            error = "playlist envelope handshake failed"
        elif denied:
            emit("  the playlist URL was denied by the server (HTTP 401/403).")
            emit("  DIAG: this is an access-control response, not a missing-candidate bug.")
            emit("  if this is a /media/... URL, the site uses its encrypted relay player;")
            emit("  this build does not implement the relay session protocol yet.")
            error = "playlist denied by the server (HTTP 401/403)"
        else:
            emit("  no candidate body was #EXTM3U.")
            emit("  next: the player JS may build the URL after load, or it needs extra headers.")
            emit("  --save-dir and inspect 02_with_vfy.html")
            error = "candidates were not #EXTM3U"
        return {"rc": 5, "playlists": [], "title": page_title, "error": error}

    emit("  playlist found:")
    for kind, url, info in playlist_hits:
        emit(f"    {url}")
        emit(f"      via={kind}  segments={info['segment_count']}  vod={info['endlist']}  ctype={info['content_type']}")
        if info.get("segment_exts") and info["segment_exts"] != [".ts"]:
            emit(f"      note: segments use {info['segment_exts']} (name is cosmetic; body is still HLS)")

    kind, url, info = playlist_hits[0]
    out_dir = (args.out_dir or Path("out")).resolve()
    stem = item_stem(page_url)
    saved_m3u8 = None
    saved_mp4 = None
    mux_error = None
    title = video_name or page_title

    emit.hr("STEP 5  write playlist and try mp4 remux")
    if not info.get("body"):
        emit("  DIAG: playlist probe did not keep a body; cannot write .m3u8")
        return {
            "rc": 6,
            "playlists": [u for _, u, _ in playlist_hits],
            "m3u8": None,
            "mp4": None,
            "title": title,
            "error": "playlist body missing",
        }

    saved_m3u8 = save_playlist_file(
        out_dir,
        stem,
        info["body"],
        playlist_url=info["url"],
        keys=info.get("keys"),
        emit=emit,
    )
    emit(f"  wrote m3u8            {saved_m3u8}  ({saved_m3u8.stat().st_size} bytes)")

    seg_dir = out_dir / f"{stem}_segments"
    segments_deleted = False
    playlist_deleted = False
    total_segments = info.get("segment_count") or 0
    if progress and total_segments:
        progress.update(stem, 0, total_segments, 0)
    if args.no_mp4:
        emit("  mp4                   skipped (--no-mp4)")
    else:
        referer = page_res["final_url"] or page_url
        mark("download")
        emit("  downloading with urllib/http.client (this ffmpeg build cannot do TLS to the segment host)")
        dl = fetch_segments_to_local(
            info["body"],
            playlist_url=info["url"],
            ua=ua,
            referer=referer,
            seg_dir=seg_dir,
            stem=stem,
            downloader=downloader,
            emit=emit,
            progress=progress,
            cancel=cancel,
            cookie=minted,
            cookie_host=page_host,
            keys=info.get("keys"),
        )
        if dl.get("cancelled") or is_cancelled():
            return cancel_result()
        if not dl["ok"]:
            mux_error = f"{len(dl['failed'])} of {dl['total']} files failed to download"
            emit(f"  mp4 skipped           {mux_error}")
            for bad_url, bad_err in dl["failed"][:10]:
                emit(f"    failed {bad_url}  {bad_err}")
            emit("  DIAG: .m3u8 is still usable in VLC / N_m3u8DL-RE / ffmpeg by hand")
        else:
            mark("mux")
            mp4_path = out_dir / mp4_filename(video_name, stem)
            mux = mux_mp4(
                dl["local_playlist"],
                mp4_path,
                timeout=args.ffmpeg_timeout,
                emit=emit,
            )
            if mux["ok"]:
                saved_mp4 = mp4_path
                emit(f"  wrote mp4             {saved_mp4}  ({mux['bytes']} bytes)")
                if getattr(args, "delete_segments", False):
                    shutil.rmtree(seg_dir, ignore_errors=True)
                    segments_deleted = not seg_dir.exists()
                    try:
                        if saved_m3u8.exists():
                            saved_m3u8.unlink()
                            playlist_deleted = True
                    except OSError as exc:
                        emit(f"  could not remove playlist {saved_m3u8}: {exc}")
                    for key_path in out_dir.glob(f"{stem}*.key"):
                        try:
                            key_path.unlink()
                        except OSError:
                            pass
                    emit(
                        f"  removed temp files    segments={segments_deleted}  "
                        f"playlist={playlist_deleted}"
                    )
            else:
                mux_error = mux["error"]
                emit(f"  mp4 failed            {mux_error}")
                emit("  DIAG: .m3u8 is still usable in VLC / N_m3u8DL-RE / ffmpeg by hand")

    return {
        "rc": 0 if (args.no_mp4 or saved_mp4) else 7,
        "cancelled": False,
        "title": title,
        "playlists": [u for _, u, _ in playlist_hits],
        "m3u8": None if playlist_deleted else (str(saved_m3u8) if saved_m3u8 else None),
        "mp4": str(saved_mp4) if saved_mp4 else None,
        "segments_dir": str(seg_dir) if not args.no_mp4 else None,
        "segments_deleted": segments_deleted,
        "playlist_deleted": playlist_deleted,
        "error": mux_error,
    }


STATIC_SUFFIXES = {
    ".css", ".js", ".mjs", ".map", ".json", ".xml", ".txt", ".ico",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".woff", ".woff2", ".ttf", ".eot",
}


def normalize_link(value: str) -> str | None:
    """Return an absolute http(s) URL, or None for a non-link line.

    Accepts protocol-relative links. Rejects page text, log lines, relative
    paths, and static assets such as scripts and images, so pasting a UI dump
    does not create a job per line.
    """
    value = value.strip()
    if not value or value.startswith("#"):
        return None
    if value.startswith("//"):
        value = "https:" + value
    parsed = urlparse(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if Path(parsed.path).suffix.lower() in STATIC_SUFFIXES:
        return None
    return value


def read_links(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8-sig")
    links: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        link = normalize_link(raw)
        if link and link not in seen:
            seen.add(link)
            links.append(link)
    return links


def collect_links(args: argparse.Namespace) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        link = normalize_link(value)
        if link and link not in seen:
            seen.add(link)
            links.append(link)

    if args.url:
        add(args.url)
    if args.input_file:
        if not args.input_file.exists():
            raise SystemExit(f"input file not found: {args.input_file}")
        for value in read_links(args.input_file):
            add(value)
    return links


def log_path_for(args: argparse.Namespace, link: str) -> Path:
    stem = item_stem(link)
    if args.log:
        base = args.log
        if getattr(args, "link_count", 1) > 1:
            base = base.with_name(f"{base.stem}_{stem}{base.suffix}")
        return base.resolve()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return Path(f"find_m3u8_diag_{stamp}_{stem}.log").resolve()


def process_one(
    args: argparse.Namespace,
    link: str,
    downloader: Downloader,
    progress: Progress | None = None,
) -> dict:
    out_dir = (args.out_dir or Path("out")).resolve()
    stem = item_stem(link)
    existing_mp4 = find_existing_mp4(out_dir, stem)
    if args.skip_existing and existing_mp4 and existing_mp4.stat().st_size > 0:
        return {
            "link": link,
            "rc": 0,
            "skipped": True,
            "playlists": [],
            "m3u8": None,
            "mp4": str(existing_mp4),
            "error": None,
            "log": None,
        }

    log_path = log_path_for(args, link)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    emit = ProbeLog(log_path)
    emit(f"log file: {log_path}")
    emit(f"argv: {sys.argv}")
    emit(f"link: {link}")
    emit(f"started_utc: {datetime.now(timezone.utc).isoformat()}")
    try:
        result = run_probe(args, link, emit, downloader, progress)
    except Exception as exc:
        emit(f"UNHANDLED {type(exc).__name__}: {exc}")
        emit(traceback.format_exc())
        result = {
            "rc": 9,
            "playlists": [],
            "m3u8": None,
            "mp4": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        emit(f"finished_utc: {datetime.now(timezone.utc).isoformat()}")
        emit.close()

    result["log"] = str(log_path)
    result["link"] = link
    return result


def classify(result: dict, no_mp4: bool) -> str:
    if result.get("skipped"):
        return "skip"
    if result.get("mp4"):
        return "ok"
    if result.get("m3u8") or result.get("playlists"):
        return "ok" if no_mp4 else "partial"
    return "fail"


def print_result_line(result: dict, no_mp4: bool) -> None:
    link = result.get("link")
    status = classify(result, no_mp4)
    if status == "skip":
        print(f"skip     {link}  mp4 already exists")
        return
    print(f"{status:8} {link}  log={result.get('log')}")
    if result.get("title"):
        print(f"         name {result['title']}")
    if result.get("mp4"):
        print(f"         mp4  {result['mp4']}")
    if result.get("m3u8"):
        print(f"         m3u8 {result['m3u8']}")
    if status in ("partial", "fail") and result.get("error"):
        print(f"         error {result['error']}", file=sys.stderr)


def main() -> int:
    # Job titles are Korean; a cp1252 console would crash on print otherwise.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    parser = argparse.ArgumentParser(description="Diagnostic m3u8/playlist finder")
    parser.add_argument("url", nargs="?", help="Page URL (item page preferred)")
    parser.add_argument(
        "--input-file",
        type=Path,
        help="Text file with one page URL per line; blank lines and #comments are ignored",
    )
    parser.add_argument("--android", action="store_true", help="Send an Android Chrome UA")
    parser.add_argument("--save-dir", type=Path, help="Dump raw responses here")
    parser.add_argument("--skip-nocookie", action="store_true", help="Do not fetch the gated page")
    parser.add_argument(
        "--log",
        type=Path,
        help="Write the full diagnostic dump here (single link only; batches get one log per link)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("out"),
        help="Where to write the .m3u8 / .mp4 (default: ./out)",
    )
    parser.add_argument("--no-mp4", action="store_true", help="Save the playlist only, do not download or run ffmpeg")
    parser.add_argument(
        "--workers",
        type=int,
        default=12,
        help="Most files fetched at once across all links (default: 12)",
    )
    parser.add_argument(
        "--items",
        type=int,
        default=4,
        help="Most links processed at once (default: 4)",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip a link whose mp4 already exists in the output folder",
    )
    parser.add_argument(
        "--delete-segments",
        action="store_true",
        help="Delete the temporary playlist and segment files after the mp4 is created",
    )
    parser.add_argument(
        "--ffmpeg-timeout",
        type=int,
        default=600,
        help="Seconds to let ffmpeg remux before giving up (default: 600)",
    )
    args = parser.parse_args()

    links = collect_links(args)
    if not links:
        print("no links given: pass a URL or --input-file", file=sys.stderr)
        return 2
    args.link_count = len(links)

    started = time.time()
    downloader = Downloader(args.workers)
    progress = Progress(single=(len(links) == 1 or args.items <= 1))
    results: list[dict] = []
    try:
        if len(links) == 1 or args.items <= 1:
            for link in links:
                result = process_one(args, link, downloader, progress)
                results.append(result)
                print_result_line(result, args.no_mp4)
        else:
            with ThreadPoolExecutor(max_workers=max(1, args.items), thread_name_prefix="item") as pool:
                futures = {pool.submit(process_one, args, link, downloader, progress): link for link in links}
                for future in as_completed(futures):
                    result = future.result()
                    results.append(result)
                    print_result_line(result, args.no_mp4)
    finally:
        downloader.close()

    counts = {"ok": 0, "partial": 0, "fail": 0, "skip": 0}
    for result in results:
        counts[classify(result, args.no_mp4)] += 1
    elapsed = time.time() - started
    print(
        f"\n{len(results)} link(s) in {elapsed:.1f}s: "
        f"{counts['ok']} ok, {counts['partial']} partial, {counts['fail']} fail, {counts['skip']} skipped"
    )
    return 1 if (counts["partial"] or counts["fail"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
