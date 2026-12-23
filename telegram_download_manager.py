#!/usr/bin/env python3
"""
telegram_download_manager - download links you send to a Telegram bot, with several connections per file.

    python telegram_download_manager.py                  run the bot (the first run asks for a bot token)
    python telegram_download_manager.py --autostart on   open with Windows from now on ("off" undoes it)
    python telegram_download_manager.py --stop           stop the running program (closing its window works too)
    python telegram_download_manager.py URL [-n 8]       download one link right here, without Telegram

Needs Python 3.9+ and one package:  pip install requests

Author:      Ardi Mazaheri
Version:     1.0.0 (2026-12-23)
License:     MIT, see the LICENSE file
Repository:  https://github.com/Ardi-Mazaheri/telegram_download_manager
"""
from __future__ import annotations

__version__ = "1.0.0"
__date__ = "2026-12-23"
__author__ = "Ardi Mazaheri"
__license__ = "MIT"
__url__ = "https://github.com/Ardi-Mazaheri/telegram_download_manager"

import argparse
import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import unquote, urlsplit

try:
    import requests
    from urllib3.exceptions import HTTPError as Urllib3Error
except ImportError:
    sys.exit("The 'requests' package is missing. Install it with:\n    pip install requests")


# ----------------------------------------------------------------------------
# Settings you may want to change
# ----------------------------------------------------------------------------
DEFAULT_CONNECTIONS = 8          # connections per file (change from Telegram with /threads)
MAX_PARALLEL_DOWNLOADS = 3       # how many files download at once; the rest wait in the queue
AUTO_RETRIES = 3                 # automatic new attempts after a temporary problem
RETRY_DELAY = 30                 # seconds before the first one, then 2x, 3x
PER_PAGE = 8                     # links per page in the selection list
IDLE_DELAY = 3                   # seconds without work before "the queue is empty" is sent
APP = "telegram_download_manager"
HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / f"{APP}_config.json"
QUEUE_FILE = HERE / f"{APP}_queue.db"
STOP_FILE = HERE / f"{APP}_stop" # its presence means "please stop"

CHUNK = 64 * 1024                # bytes read from the network at a time
MIN_SPLIT = 512 * 1024           # never create a segment smaller than this
MAX_RETRIES = 8                  # consecutive failures without any progress
TIMEOUT = (15, 30)               # connect / read timeout in seconds
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def human_size(n):
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def human_time(seconds):
    if seconds is None:
        return "--:--"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)


def clean_name(name):
    """Turn any server-supplied name into a safe file name (no folders, no tricks)."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[‎‏‪-‮⁦-⁩]", "", name)  # direction overrides
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(" .")
    if _RESERVED.match(name):
        name = "_" + name
    stem, ext = os.path.splitext(name)
    ext = ext[:20]
    while len((stem + ext).encode("utf-8")) > 200:
        stem = stem[:-1]
    return stem + ext


def name_from_disposition(value):
    if not value:
        return ""
    m = re.search(r"filename\*\s*=\s*([\w-]*)'[^']*'([^;]+)", value, re.I)
    if m:
        try:
            return unquote(m[2].strip().strip('"'), encoding=m[1] or "utf-8", errors="replace")
        except LookupError:
            pass
    m = re.search(r'filename\s*=\s*(?:"([^"]*)"|([^;]+))', value, re.I)
    if not m:
        return ""
    raw = (m[1] if m[1] is not None else m[2]).strip()
    try:
        raw = raw.encode("latin-1").decode("utf-8")  # servers often send raw UTF-8
    except UnicodeError:
        pass
    return unquote(raw)


def name_from_url(url):
    return unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])


def replace_file(src, dst):
    """os.replace, but patient: on Windows an antivirus may hold the file for a moment."""
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.3)


def mark_sparse(fh):
    """On Windows, stop NTFS from zero-filling the file when we write near its end."""
    if os.name != "nt":
        return
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        control = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
        control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                            wintypes.LPVOID]
        control.restype = wintypes.BOOL
        done = wintypes.DWORD()
        control(msvcrt.get_osfhandle(fh.fileno()), 0x000900C4, None, 0, None, 0,
                ctypes.byref(done), None)
    except Exception:
        pass  # only an optimisation


# ----------------------------------------------------------------------------
# Download engine
# ----------------------------------------------------------------------------
class DownloadError(Exception):
    """A problem that retrying will not fix. `kind` is translated by the user interface."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind} {detail}".strip())
        self.kind, self.detail = kind, str(detail)


class Retry(Exception):
    """This request failed, try again."""


class Refused(Exception):
    """The server does not want this many connections."""


class Segment:
    """Bytes [pos, end) that still have to be fetched."""
    __slots__ = ("pos", "end", "busy")

    def __init__(self, pos, end, busy=False):
        self.pos, self.end, self.busy = pos, end, busy

    @property
    def left(self):
        return self.end - self.pos


NETWORK_ERRORS = (requests.RequestException, Urllib3Error, OSError, Retry)


class Download:
    """
    One file. run() blocks until the download is done, paused, cancelled or failed.

    The file is cut into N segments and each is fetched over its own connection. When a
    connection finishes early, it takes over half of the largest segment that is left, so
    all connections stay busy until the end.
    Progress is kept in "<name>.part.json", so a download survives a crash or a restart.
    """
    _reserved = set()                    # targets in use by running downloads
    _reserved_lock = threading.Lock()

    def __init__(self, url, folder, connections=DEFAULT_CONNECTIONS):
        self.url = url
        self.folder = Path(folder)
        self.connections = max(1, min(32, connections))
        self.state = "queued"            # queued connecting running paused done failed cancelled
        self.name = clean_name(name_from_url(url)) or "download"
        self.size = None
        self.resumable = False
        self.error = None
        self.active = 0                  # live connections
        self.elapsed = 0.0
        self.target = None
        self._holding = False            # True while the target name is reserved for us
        self._final_url = url
        self._cookies = None
        self._etag = self._modified = ""
        self._segments = None
        self._received = 0               # only used when the size is unknown / no ranges
        self._fetched = 0                # bytes fetched over the network in this process
        self._samples = deque(maxlen=25)
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._intent = None              # None, "pause" or "cancel"

    def restore(self, name, size, downloaded, fetched, elapsed, resumable, target):
        """Bring back what was known about this download before the program was restarted."""
        self.name, self.size, self._received, self._fetched = name, size, downloaded, fetched
        self.elapsed, self.resumable, self.target = elapsed, resumable, target

    # ---- control, callable from any thread ---------------------------------
    def prepare(self):
        """Make a stopped download ready for another run()."""
        self._intent, self.error = None, None
        self._halt.clear()
        self._samples.clear()
        self.state = "queued"

    def pause(self):
        if self._intent is None:
            self._intent = "pause"
        self._halt.set()

    def cancel(self):
        if self.state == "done":
            return
        self._intent = "cancel"
        self._halt.set()
        if not self.is_active:
            self.state = "cancelled"

    def delete_partial(self):
        """Remove the incomplete file of a stopped download. Never touches a finished file."""
        self._discard()
        return self.target is None or self.target in Download._reserved or not self._part.exists()

    @property
    def is_active(self):
        return self.state in ("queued", "connecting", "running")

    # ---- progress ----------------------------------------------------------
    @property
    def downloaded(self):
        if not self.resumable:
            return self._received
        if self._segments is None:
            return self._received            # from an earlier run of the program, see restore()
        with self._lock:
            return (self.size or 0) - sum(s.left for s in self._segments)

    @property
    def speed(self):
        samples = list(self._samples)
        if len(samples) < 2:
            return 0.0
        (t0, b0), (t1, b1) = samples[0], samples[-1]
        return (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0

    @property
    def average_speed(self):
        return self._fetched / self.elapsed if self.elapsed else 0.0

    @property
    def eta(self):
        speed = self.speed
        return (self.size - self.downloaded) / speed if self.size and speed > 0 else None

    # ---- main --------------------------------------------------------------
    def run(self):
        started = time.monotonic()
        result = "failed"
        try:
            if self._intent is None:
                self.state = "connecting"
                self._probe()
                self._open_target()
                self.state = "running"
                if self.resumable:
                    self._run_segments()
                else:
                    self._run_single()
            if self._intent is None:
                self._finish()
                result = "done"
            elif self._intent == "pause":
                result = "paused"
            else:
                result = "cancelled"
            if result != "done" and not self.resumable:
                self._discard()                  # useless: this server always starts from zero
        except DownloadError as e:
            self.error = e
        except (requests.exceptions.InvalidURL, requests.exceptions.InvalidSchema,
                requests.exceptions.MissingSchema):
            self.error = DownloadError("badurl")
        except (requests.RequestException, Urllib3Error) as e:
            self.error = DownloadError("network", type(e).__name__)
        except OSError as e:
            self.error = DownloadError("disk", e.strerror or type(e).__name__)
        except Exception as e:
            self.error = DownloadError("network", type(e).__name__)
        finally:
            if self._intent == "cancel" and result == "failed":
                result = "cancelled"
            self.active = 0
            self.elapsed += time.monotonic() - started
            with Download._reserved_lock:
                if self._holding:
                    Download._reserved.discard(self.target)
                    self._holding = False
            self.state = result
        return result

    def _session(self):
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"})
        if self._cookies:
            s.cookies.update(self._cookies)
        return s

    def _probe(self):
        """Ask for a single byte: tells us name, size, and whether ranges really work."""
        with self._session() as session:
            for attempt in range(4):
                try:
                    r = session.get(self.url, headers={"Range": "bytes=0-0"}, stream=True, timeout=TIMEOUT)
                    if r.status_code == 416:          # empty file
                        r.close()
                        r = session.get(self.url, stream=True, timeout=TIMEOUT)
                    if r.status_code >= 500 or r.status_code == 429:
                        r.close()
                        raise requests.ConnectionError(f"HTTP {r.status_code}", response=r)
                    break
                except (requests.ConnectionError, requests.Timeout) as e:
                    if attempt == 3 or self._halt.wait(1.5 * (attempt + 1)):
                        if e.response is not None:
                            raise DownloadError("http", e.response.status_code)
                        raise
            with r:
                if r.status_code not in (200, 206):
                    raise DownloadError("http", r.status_code)
                h = r.headers
                ctype = h.get("Content-Type", "").split(";")[0].strip().lower()
                named = name_from_disposition(h.get("Content-Disposition"))
                if ctype in ("text/html", "application/xhtml+xml") and not named:
                    raise DownloadError("webpage")

                encoded = h.get("Content-Encoding", "identity").lower() not in ("", "identity")
                total = re.fullmatch(r"bytes 0-0/(\d+)", h.get("Content-Range", "").strip())
                self.resumable = r.status_code == 206 and bool(total) and not encoded
                if self.resumable:
                    self.size = int(total[1])
                elif r.status_code == 200 and not encoded and h.get("Content-Length", "").isdigit():
                    self.size = int(h["Content-Length"])
                else:
                    self.size = None
                self._etag, self._modified = h.get("ETag", ""), h.get("Last-Modified", "")
                self._final_url = r.url
                self._cookies = session.cookies.copy()

                name = clean_name(named) or clean_name(name_from_url(r.url)) \
                    or clean_name(name_from_url(self.url)) or "download"
                if not os.path.splitext(name)[1] and ctype != "application/octet-stream":
                    name += mimetypes.guess_extension(ctype) or ""
                self.name = name

    # ---- files on disk -----------------------------------------------------
    @property
    def _part(self):
        return self.target.with_name(self.target.name + ".part")

    @property
    def _state_file(self):
        return self.target.with_name(self.target.name + ".part.json")

    def _open_target(self):
        """Pick a free file name, or continue a partial download of the same file."""
        self.folder.mkdir(parents=True, exist_ok=True)
        stem, ext = os.path.splitext(self.name)
        saved = None
        with Download._reserved_lock:
            if self.target is not None and self._load_state() is None:
                self._discard()                  # our earlier part does not fit the file any more
            for i in range(1, 10_000):
                self.target = self.folder / (self.name if i == 1 else f"{stem} ({i}){ext}")
                if self.target in Download._reserved or self.target.exists():
                    continue
                if self._part.exists():
                    saved = self._load_state()
                    if saved is None:
                        continue
                break
            self.name = self.target.name
            Download._reserved.add(self.target)
            self._holding = True

        if not self.resumable:
            needed = self.size or 0
        elif saved is not None:
            self._segments = [Segment(a, b) for a, b in saved]
            needed = sum(s.left for s in self._segments)
        else:
            n = max(1, min(self.connections, self.size // MIN_SPLIT))
            edges = [self.size * i // n for i in range(n + 1)]
            self._segments = [Segment(a, b) for a, b in zip(edges, edges[1:]) if b > a]
            needed = self.size

        free = shutil.disk_usage(self.folder).free
        if needed + 20 * 1024 * 1024 > free:
            raise DownloadError("nospace", f"{human_size(needed)} > {human_size(free)}")

        if self.resumable and saved is None:
            with open(self._part, "wb") as fh:
                mark_sparse(fh)
                fh.truncate(self.size)
            self._save_state()

    def _load_state(self):
        """Remaining [start, end) pairs if the partial file on disk is the same file, else None."""
        try:
            data = json.loads(self._state_file.read_text("utf-8"))
            same = (self.resumable and data["size"] == self.size == self._part.stat().st_size
                    and data["etag"] == self._etag and data["modified"] == self._modified)
            segments = [(int(a), int(b)) for a, b in data["segments"]]
            if same and all(0 <= a < b <= self.size for a, b in segments):
                return segments
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _save_state(self):
        with self._lock:
            segments = [(s.pos, s.end) for s in self._segments if s.left > 0]
        data = {"url": self.url, "size": self.size, "etag": self._etag,
                "modified": self._modified, "segments": segments}
        tmp = self._state_file.with_name(self._state_file.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data), "utf-8")
            os.replace(tmp, self._state_file)
        except OSError:
            pass  # saved again a second later

    def _discard(self):
        if self.target is None:
            return
        if not self._holding and self.target in Download._reserved:
            return                               # another download has taken over these files
        self._received, self._segments = 0, None
        for f in (self._part, self._state_file):
            try:
                f.unlink()
            except OSError:
                pass

    def _finish(self):
        actual = self._part.stat().st_size
        if self.size is not None and (actual != self.size or self.downloaded != self.size):
            raise DownloadError("incomplete")
        if self.size is None:
            self.size = actual
        replace_file(self._part, self.target)
        try:
            self._state_file.unlink()
        except OSError:
            pass

    def _sample(self):
        self._samples.append((time.monotonic(), self._fetched))

    # ---- several connections -----------------------------------------------
    def _run_segments(self):
        workers = [threading.Thread(target=self._worker, daemon=True) for _ in range(self.connections)]
        self.active = len(workers)
        for w in workers:
            w.start()
        tick = 0
        while any(w.is_alive() for w in workers):
            time.sleep(0.2)
            tick += 1
            self._sample()
            if tick % 5 == 0:
                self._save_state()
        self._save_state()
        if self.error:
            raise self.error

    def _take(self):
        """Next piece of work for an idle connection, or None when there is nothing useful left."""
        with self._lock:
            for s in self._segments:
                if not s.busy and s.left > 0:
                    s.busy = True
                    return s
            biggest = max((s for s in self._segments if s.busy), key=lambda s: s.left, default=None)
            if biggest is None or biggest.left < 2 * MIN_SPLIT:
                self.active -= 1
                return None
            middle = biggest.pos + biggest.left // 2
            new = Segment(middle, biggest.end, busy=True)
            biggest.end = middle
            self._segments.append(new)
            return new

    def _retire(self):
        """Give up this connection if at least one other keeps working."""
        with self._lock:
            if self.active > 1:
                self.active -= 1
                return True
            return False

    def _worker(self):
        failures = 0
        try:
            with self._session() as session, open(self._part, "r+b") as fh:
                while not self._halt.is_set():
                    seg = self._take()
                    if seg is None:
                        return
                    before, problem, refused = seg.pos, None, False
                    try:
                        self._fetch(session, fh, seg)
                    except DownloadError as e:
                        return self._abort(e)
                    except Refused as e:
                        problem, refused = e, True
                    except NETWORK_ERRORS as e:
                        if isinstance(e, OSError) and not isinstance(e, requests.RequestException) \
                                and e.errno in (28, 5):      # disk full / disk error
                            return self._abort(DownloadError("disk", e.strerror))
                        problem = e
                    finally:
                        seg.busy = False
                    if problem is None:
                        failures = 0
                        continue
                    if refused and self._retire():
                        return
                    failures = 1 if seg.pos > before else failures + 1
                    if failures > MAX_RETRIES:
                        if refused:
                            return self._abort(DownloadError("http", problem))
                        detail = problem if isinstance(problem, Retry) else type(problem).__name__
                        return self._abort(DownloadError("network", detail))
                    self._halt.wait(min(2 ** (failures - 1), 30))
        except OSError as e:
            self._abort(DownloadError("disk", e.strerror or type(e).__name__))

    def _abort(self, error):
        if self.error is None:
            self.error = error
        self._halt.set()

    def _fetch(self, session, fh, seg):
        with self._lock:
            start, end = seg.pos, seg.end
        url = self._final_url
        with session.get(url, headers={"Range": f"bytes={start}-{end - 1}"}, stream=True, timeout=TIMEOUT) as r:
            code = r.status_code
            if code in (401, 403, 404, 410) and url != self.url:
                self._final_url = self.url       # a temporary mirror link expired: start over from the original
                raise Retry(code)
            if code in (403, 429, 503):
                raise Refused(code)
            if code in (401, 404, 410):
                raise DownloadError("http", code)
            if code != 206:
                raise Retry(code)
            got = re.match(r"bytes (\d+)-\d+/(\d+|\*)", r.headers.get("Content-Range", ""))
            if not got or int(got[1]) != start:
                raise Retry("wrong range")
            if got[2] != "*" and int(got[2]) != self.size:
                raise DownloadError("changed")

            fh.seek(start)
            for data in r.iter_content(CHUNK):
                with self._lock:
                    room = seg.left              # shrinks when another connection takes over our tail
                if len(data) > room:
                    data = data[:room]
                fh.write(data)
                fh.flush()
                with self._lock:
                    seg.pos += len(data)
                    self._fetched += len(data)
                    finished = seg.left <= 0
                if finished or self._halt.is_set():
                    return
        raise Retry("connection closed early")

    # ---- one connection (server has no range support) ----------------------
    def _run_single(self):
        self.active = 1
        for attempt in range(MAX_RETRIES + 1):
            self._received = 0
            try:
                with self._session() as session, open(self._part, "wb") as fh, \
                        session.get(self.url, stream=True, timeout=TIMEOUT) as r:
                    if r.status_code != 200:
                        raise DownloadError("http", r.status_code)
                    last = 0.0
                    for data in r.iter_content(CHUNK):
                        if self._halt.is_set():
                            return
                        fh.write(data)
                        self._received += len(data)
                        self._fetched += len(data)
                        if time.monotonic() - last > 0.2:
                            last = time.monotonic()
                            self._sample()
                if self.size is not None and self._received != self.size:
                    raise requests.ConnectionError("connection closed early")
                return
            except (requests.RequestException, Urllib3Error):
                if attempt == MAX_RETRIES:
                    raise
                if self._halt.wait(min(2 ** attempt, 30)):
                    return


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
class TelegramError(Exception):
    def __init__(self, code, text, retry_after=0):
        super().__init__(f"{code}: {text}")
        self.code, self.retry_after = code, retry_after


class Telegram:
    def __init__(self, token, base):
        self._url, self._token = f"{base}/bot{token}/", token
        self._local = threading.local()

    def call(self, method, http_timeout=30, **params):
        return self._post(method, timeout=http_timeout, json=params)

    def upload(self, method, field, filename, content, **params):
        return self._post(method, timeout=60, data=params, files={field: (filename, content)})

    def _post(self, method, **kwargs):
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
        try:
            data = self._local.session.post(self._url + method, **kwargs).json()
        except (requests.RequestException, ValueError) as e:
            # the original message contains the URL, and the URL contains the secret token
            raise TelegramError(0, str(e).replace(self._token, "***")) from None
        if not data.get("ok"):
            raise TelegramError(data.get("error_code", 0), data.get("description", "?"),
                                data.get("parameters", {}).get("retry_after", 0))
        return data["result"]


def extract_links(message):
    """Every http(s) link in a message: plain text, hidden under words, in code, or on buttons."""
    raw = (message.get("text") or message.get("caption") or "").encode("utf-16-le")
    found = []
    for e in message.get("entities") or message.get("caption_entities") or []:
        part = raw[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le", "ignore")
        if e["type"] == "text_link":
            found.append(e["url"])
        elif e["type"] == "url":
            found.append(part if "://" in part else "https://" + part)
        elif e["type"] in ("code", "pre"):
            found += re.findall(r"https?://[^\s<>\"']+", part)
    for row in message.get("reply_markup", {}).get("inline_keyboard", []):
        found += [b["url"] for b in row if b.get("url")]
    return [u for u in dict.fromkeys(found) if u.lower().startswith(("http://", "https://"))]


def is_telegram_link(url):
    host = (urlsplit(url).hostname or "").lower()
    return host in ("t.me", "telegram.me", "telegram.dog") or host.endswith(".t.me")


ERRORS = {
    "webpage": "This link is a web page, not a file. Send the direct download link.",
    "http": "The server refused the download (code {0}). The link may have expired or may need a login.",
    "missing": "File not found on the server (code {0}). The link is wrong or has expired.",
    "busy": "The server is busy or temporarily unavailable (code {0}). Try again later.",
    "nospace": "Not enough disk space ({0}).",
    "network": "Could not connect to the server ({0}).",
    "disk": "Could not write to the disk ({0}).",
    "changed": "The file on the server has changed. Cancel this download and send the link again.",
    "incomplete": "The file was not received completely.",
    "badurl": "This link is not valid.",
}
HELP = (
    "Send or forward links, as many as you like, in one message or several. "
    "They are queued and downloaded in order, and I tell you when the queue is empty.\n\n"
    "/queue - table of all links and their status\n"
    "/report - full report as a file\n"
    "/manage - select links to restart or delete\n"
    "/cancel - cancel by number (keeps the incomplete file)\n"
    "/restart - restart by number\n"
    "/delete - delete by number, with the incomplete file\n"
    "/clear - remove completed links from the list\n"
    "/threads - connections per file\n"
    "/folder - download folder"
)


STOPPED = ("paused", "failed", "cancelled")     # can be restarted or deleted

# One table serves as the queue and as the history. Numbers are never reused.
COLUMNS = ("number", "url", "folder", "connections", "status", "name", "size", "downloaded", "fetched",
           "elapsed", "resumable", "target", "error_kind", "error_detail", "chat", "reply_to", "message",
           "tries", "reported", "added", "finished")


class Store:
    """The queue on disk (SQLite), so nothing is forgotten when the program or the PC stops."""

    def __init__(self, path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, timeout=2, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        # Keep the file locked: a second copy of the program would damage running downloads.
        self._db.execute("PRAGMA locking_mode=EXCLUSIVE")
        self._db.execute("BEGIN EXCLUSIVE")
        self._db.execute("CREATE TABLE IF NOT EXISTS jobs (number INTEGER PRIMARY KEY AUTOINCREMENT, "
                         + ", ".join(COLUMNS[1:]) + ")")
        self._db.execute("COMMIT")

    def close(self):
        self._db.close()

    def _run(self, sql, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def save(self, job):
        row = job.row()
        values = [row[c] for c in COLUMNS]
        with self._lock:
            cursor = self._db.execute(
                f"INSERT OR REPLACE INTO jobs ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})", values)
            job.number = cursor.lastrowid

    def all(self):
        return [dict(r) for r in self._run("SELECT * FROM jobs ORDER BY number")]

    def get(self, number):
        rows = self._run("SELECT * FROM jobs WHERE number = ?", (number,))
        return dict(rows[0]) if rows else None

    def find_open(self, url):
        rows = self._run("SELECT number FROM jobs WHERE url = ? AND status != 'done' "
                         "ORDER BY number DESC LIMIT 1", (url,))
        return rows[0]["number"] if rows else None

    def delete(self, number):
        self._run("DELETE FROM jobs WHERE number = ?", (number,))

    def shares_target(self, number, target):
        """Does another unfinished link use the same partial file? (same file sent with a new link)"""
        return bool(self._run("SELECT 1 FROM jobs WHERE target = ? AND number != ? AND status != 'done'",
                              (str(target), number)))

    def unreported(self):
        return [dict(r) for r in self._run("SELECT * FROM jobs WHERE reported = 0 AND status IN "
                                           "('done', 'failed', 'cancelled') ORDER BY number")]

    def mark_reported(self, numbers):
        for n in numbers:
            self._run("UPDATE jobs SET reported = 1 WHERE number = ?", (n,))

    def clear_finished(self):
        n = self._run("SELECT COUNT(*) FROM jobs WHERE status = 'done'")[0][0]
        self._run("DELETE FROM jobs WHERE status = 'done'")
        return n


class Job:
    """One link in the queue, plus the Telegram message that shows its progress."""

    def __init__(self, download, chat, reply_to):
        self.number = None               # given by the store: 1, 2, 3 ...
        self.download, self.chat, self.reply_to = download, chat, reply_to
        self.message = None
        self.tries = 0                   # automatic retries so far
        self.reported = False            # already mentioned in a "queue is empty" message?
        self.interrupted = False         # stopped because the program is closing, not by the user
        self.added, self.finished = time.time(), None
        self.not_before = 0.0
        self.shown = None                # what the message currently shows
        self.shown_state = None
        self.shown_at = 0.0

    def row(self):
        d = self.download
        return {"number": self.number, "url": d.url, "folder": str(d.folder), "connections": d.connections,
                "status": "queued" if self.interrupted else d.state, "name": d.name, "size": d.size,
                "downloaded": d.downloaded, "fetched": d._fetched, "elapsed": d.elapsed,
                "resumable": int(d.resumable), "target": str(d.target) if d.target else None,
                "error_kind": d.error.kind if d.error else None,
                "error_detail": d.error.detail if d.error else None,
                "chat": self.chat, "reply_to": self.reply_to, "message": self.message, "tries": self.tries,
                "reported": int(self.reported), "added": self.added, "finished": self.finished}

    @classmethod
    def from_row(cls, r):
        d = Download(r["url"], r["folder"], r["connections"])
        d.restore(r["name"], r["size"], r["downloaded"], r["fetched"], r["elapsed"], bool(r["resumable"]),
                  Path(r["target"]) if r["target"] else None)
        d.state = r["status"] if r["status"] in ("paused", "failed", "done", "cancelled") else "queued"
        if r["error_kind"]:
            d.error = DownloadError(r["error_kind"], r["error_detail"])
        job = cls(d, r["chat"], r["reply_to"])
        job.number, job.message, job.tries = r["number"], r["message"], r["tries"]
        job.reported, job.added, job.finished = bool(r["reported"]), r["added"], r["finished"]
        job.shown_state = d.state
        return job

    def render(self):
        d = self.download
        name = f"<b>#{self.number}</b> {html.escape(d.name)}"
        pause, resume = ("⏸ Pause", "pause"), ("▶️ Resume", "resume")
        cancel, delete = ("✖️ Cancel", "cancel"), ("🗑 Delete", "delete")
        done, size = d.downloaded, d.size

        if d.state == "queued":
            note = f"Queued, retry {self.tries} of {AUTO_RETRIES}" if self.tries else "Queued"
            lines, buttons = [f"🕓 {name}", note], [cancel]
        elif d.state == "connecting":
            lines, buttons = [f"🔎 {name}", "Connecting…"], [cancel]
        elif d.state == "done":
            lines = [f"✅ {name}", f"Done · {human_size(size)}",
                     f"🚀 {human_size(d.average_speed)}/s  ⏱ {human_time(d.elapsed)}",
                     f"📁 <code>{html.escape(str(d.target))}</code>"]
            buttons = []
        elif d.state == "deleted":
            lines, buttons = [f"🗑 {name}", "Deleted from the queue"], []
        else:
            icon = {"running": "⏬", "paused": "⏸", "failed": "❌", "cancelled": "⛔"}[d.state]
            lines = [f"{icon} {name}"]
            if size:
                share = done / size
                lines.append("▓" * int(share * 12) + "░" * (12 - int(share * 12)) + f" {share:.0%}")
            if done or size:
                lines.append(f"📦 {human_size(done)} / {human_size(size)}")
            if d.state == "running":
                lines.append(f"🚀 {human_size(d.speed)}/s  ⏳ {human_time(d.eta)}")
                lines.append("🔗 " + plural(d.active, "connection") if d.resumable
                             else "🔗 This server allows only one connection")
                buttons = [pause, cancel] if d.resumable else [cancel]
            elif d.state == "paused":
                if self.interrupted:
                    lines.append("The program was closed. This continues automatically on the next start.")
                buttons = [cancel] if self.interrupted else [resume, delete]
            elif d.state == "cancelled":
                lines.append("Cancelled")
                buttons = [("🔁 Restart", "resume"), delete]
            else:
                lines.append(html.escape(error_text(self.row())))
                buttons = [("🔁 Retry", "resume"), delete]
        keyboard = [[{"text": t, "callback_data": f"job:{self.number}:{a}"} for t, a in buttons]] if buttons else []
        return "\n".join(lines), {"inline_keyboard": keyboard}


# ---- reports ---------------------------------------------------------------
STATUS = {                            # icon, label; also the order used in summaries
    "done": ("✅", "Done"), "failed": ("❌", "Failed"), "running": ("⏬", "Downloading"),
    "connecting": ("⏬", "Connecting"), "queued": ("🕓", "Queued"), "paused": ("🟡", "Paused"),
    "cancelled": ("⛔", "Cancelled"),
}


def error_text(row):
    kind, detail = row["error_kind"], row["error_detail"] or ""
    if kind == "http" and detail in ("404", "410"):
        kind = "missing"
    elif kind == "http" and (detail == "429" or detail.startswith("5")):
        kind = "busy"
    return ERRORS.get(kind, "Unknown error").format(detail)


def summary(rows):
    counts = {}
    for r in rows:
        key = "running" if r["status"] == "connecting" else r["status"]
        counts[key] = counts.get(key, 0) + 1
    return " · ".join(f"{icon} {label}: {counts[s]}" for s, (icon, label) in STATUS.items() if s in counts)


def shorten(name, width):
    return name if len(name) <= width else name[:width - 9] + "…" + name[-8:]


def progress(row):
    """'45%' for an unfinished link with some data, else an empty string."""
    if row["status"] in ("running",) + STOPPED and row["size"] and row["downloaded"]:
        return f"{row['downloaded'] / row['size']:.0%}"
    return ""


def text_table(rows):
    """A monospace table narrow enough for a phone. Names come last: they may be Persian."""
    wide = max([len(str(r["number"])) for r in rows] + [1])
    lines = [f"{'#':>{wide}}     {'size':>8}  file"]
    for r in rows:
        size = progress(r) or (human_size(r["size"]) if r["size"] is not None else "-")
        lines.append(f"{r['number']:>{wide}} {STATUS[r['status']][0]} {size:>8}  "
                     f"{html.escape(shorten(r['name'], 22))}")
    return "<pre>" + "\n".join("‎" + line for line in lines) + "</pre>"


def report_text(title, rows, limit=30):
    """Title, totals, table and the reason for every failure. Stays below Telegram's size limit."""
    order = {"connecting": 0, "running": 0, "failed": 1, "queued": 2, "paused": 2, "done": 3, "cancelled": 4}
    picked = sorted(rows, key=lambda r: (order[r["status"]], -r["number"] if r["status"] in ("done", "cancelled")
                                     else r["number"]))
    picked = sorted(picked[:limit], key=lambda r: r["number"])
    parts = [title, summary(rows), text_table(picked)]
    failed = [r for r in picked if r["status"] == "failed"]
    parts += [f"❌ <b>#{r['number']}</b> {html.escape(error_text(r))}" for r in failed[:10]]
    if len(rows) > len(picked) or len(failed) > 10:
        parts.append(f"Showing {len(picked)} of {len(rows)} links. Full list: /report")
    return "\n".join(parts)


def file_check(row):
    """Is the finished file really on the disk, with the right size?"""
    if row["status"] != "done":
        return ""
    try:
        return "✓ present, size correct" if Path(row["target"]).stat().st_size == row["size"] else "✗ wrong size"
    except OSError:
        return "✗ not found"


def report_html(rows):
    def when(t):
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else ""

    body = []
    for r in rows:
        icon, label = STATUS[r["status"]]
        problem = error_text(r) if r["status"] == "failed" else ""
        size = human_size(r["size"]) if r["size"] is not None else ""
        if r["status"] != "done" and r["size"]:
            size = f"{human_size(r['downloaded'])} / {size}"
        speed = f"{human_size(r['fetched'] / r['elapsed'])}/s" if r["elapsed"] and r["fetched"] else ""
        e = html.escape
        body.append(
            f"<tr class='{r['status']}'><td>{r['number']}</td><td class=name><bdi>{e(r['name'])}</bdi>"
            f"<a href='{e(r['url'])}'><bdi dir=ltr>{e(shorten(r['url'], 60))}</bdi></a></td>"
            f"<td class=status>{icon} {label}<small>{e(problem)}</small></td>"
            f"<td>{file_check(r)}</td><td><bdi dir=ltr>{size}</bdi></td><td><bdi dir=ltr>{speed}</bdi></td>"
            f"<td><bdi dir=ltr>{when(r['added'])}</bdi></td><td><bdi dir=ltr>{when(r['finished'])}</bdi></td></tr>")
    heads = "".join(f"<th>{h}</th>" for h in
                    ("#", "File", "Status", "File on disk", "Size", "Average speed", "Added", "Finished"))
    lines = "\n".join(body)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Download queue report</title>
<style>
:root {{ color-scheme: light dark; --line: light-dark(#d9dde3, #3a3f47); --soft: light-dark(#5b6470, #a2abb7); }}
body {{ font: 15px/1.6 "Segoe UI", Tahoma, sans-serif; margin: 24px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }} p {{ margin: 0 0 18px; color: var(--soft); }}
.wrap {{ overflow-x: auto; }} table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: start; vertical-align: top; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }}
th {{ font-weight: 600; color: var(--soft); }} td {{ font-variant-numeric: tabular-nums; }}
td.name, td.status {{ white-space: normal; min-width: 190px; }} td.name {{ overflow-wrap: anywhere; min-width: 240px; }}
td a, small {{ display: block; font-size: 12.5px; color: var(--soft); }}
.failed .status {{ color: light-dark(#b3261e, #ff8f86); }} .done .status {{ color: light-dark(#1b6e3c, #74d39a); }}
</style></head><body>
<h1>Download queue report</h1><p>{when(time.time())}<br>{summary(rows)}</p>
<div class="wrap"><table><thead><tr>{heads}</tr></thead>
<tbody>{lines}</tbody></table></div></body></html>"""


class Bot:
    def __init__(self, config):
        self.config = config
        self.api = Telegram(config["token"], config.get("api_base", "https://api.telegram.org"))
        try:
            self.store = Store(QUEUE_FILE)
        except sqlite3.OperationalError as e:
            sys.exit(f"Cannot open {QUEUE_FILE.name} ({e}). The program is probably already running.\n"
                     f"To stop it:  py {Path(__file__).name} --stop")
        self.jobs = {}                   # jobs that are active or whose message is not up to date yet
        self.waiting = []                # queued jobs, oldest first
        self.picked = {}                 # message id -> selected numbers and page, see manager_view()
        self.wake = threading.Condition(threading.RLock())   # guards jobs and waiting
        self.unreported = True
        self.idle_since = None
        self.pair_code = secrets.token_hex(6)
        self.offset = 0
        self.fatal = None
        self.stopping = False

    # ---- life cycle --------------------------------------------------------
    def run(self):
        quiet = False
        while True:
            try:
                me = self.api.call("getMe")
                break
            except TelegramError as e:
                if e.code in (401, 404):
                    sys.exit(f"Telegram does not accept this bot token. Delete {CONFIG_FILE.name} and start again.")
                if not quiet:                    # normal right after Windows starts: no network yet
                    print("Cannot reach Telegram, trying again every 5 seconds:", e)
                quiet = True
                time.sleep(5)
                if STOP_FILE.exists():
                    return
        self.try_call("setMyCommands", commands=[
            {"command": "queue", "description": "Table of all links and their status"},
            {"command": "report", "description": "Full report as a file"},
            {"command": "manage", "description": "Select links to restart or delete"},
            {"command": "cancel", "description": "Cancel by number, e.g. /cancel 12"},
            {"command": "restart", "description": "Restart by number, e.g. /restart 12"},
            {"command": "delete", "description": "Delete by number, e.g. /delete 12"},
            {"command": "clear", "description": "Remove completed links from the list"},
            {"command": "threads", "description": "Connections per file"},
            {"command": "folder", "description": "Download folder"},
            {"command": "help", "description": "Help"}])
        print(f"\nTelegram Download Manager {__version__} ({__date__})  {__url__}")
        print(f"\nBot:          https://t.me/{me['username']}")
        print(f"Saving to:    {self.config['folder']}")
        print(f"Connections:  {self.config['connections']} per file")
        if not self.config["owner"]:
            print("\nOpen this link and press START to make yourself the owner of the bot:")
            print(f"    https://t.me/{me['username']}?start={self.pair_code}")

        for row in self.store.all():             # continue what was not finished last time
            if row["status"] not in ("done", "failed", "paused", "cancelled"):
                job = Job.from_row(row)
                self.jobs[job.number] = job
                self.waiting.append(job)
        if self.waiting:
            print(f"\nContinuing {len(self.waiting)} unfinished download(s) from last time.")
        print("\nRunning. Keep this window open. Press Ctrl+C to stop.\n")

        for target in [self.poll, self.refresh_loop] + [self.worker] * MAX_PARALLEL_DOWNLOADS:
            threading.Thread(target=target, daemon=True).start()
        try:
            while not self.fatal and not STOP_FILE.exists():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        self.shutdown()
        if self.fatal:
            sys.exit(self.fatal)

    def shutdown(self):
        print("Stopping, saving unfinished downloads...")
        with self.wake:
            self.stopping = True
            running = [j for j in self.jobs.values() if j.download.is_active and j not in self.waiting]
            for job in running:
                if job.download._intent is None:
                    job.interrupted = True
                    job.download.pause()
        deadline = time.monotonic() + 10
        while any(j.download.is_active for j in running) and time.monotonic() < deadline:
            time.sleep(0.1)
        for job in running:
            self.store.save(job)
            self.refresh(job)

    def poll(self):
        conflicts, quiet = 0, False
        while not self.stopping:
            try:
                updates = self.api.call("getUpdates", http_timeout=65, offset=self.offset, timeout=50,
                                        allowed_updates=["message", "callback_query"])
            except TelegramError as e:
                if e.code == 409:                # also happens for a moment after a quick restart
                    conflicts += 1
                    if conflicts == 10:
                        self.fatal = "This bot is already running on another computer. Close that one first."
                        return
                elif not quiet:
                    print("Telegram connection problem, retrying:", e)
                    quiet = True
                time.sleep(max(3, e.retry_after))
                continue
            conflicts, quiet = 0, False
            for update in updates:
                self.offset = update["update_id"] + 1
                try:
                    if "callback_query" in update:
                        self.on_button(update["callback_query"])
                    elif "message" in update:
                        self.on_message(update["message"])
                except Exception as e:           # one odd message must not stop the bot
                    print("Could not handle a message:", type(e).__name__, e)
            if updates:                          # confirm, so a restart does not handle them twice
                self.try_call("getUpdates", offset=self.offset, timeout=0, limit=1,
                              allowed_updates=["message", "callback_query"])

    def try_call(self, method, **params):
        for last in (False, True):
            try:
                return self.api.call(method, **params)
            except TelegramError as e:
                if e.code == 429 and not last:
                    time.sleep(e.retry_after + 1)
                    continue
                print(f"{method} failed:", e)
                return None

    def say(self, chat, text, keyboard=None, reply_to=None, silent=False):
        params = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_notification": silent,
                  "link_preview_options": {"is_disabled": True}}
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return self.try_call("sendMessage", **params)

    # ---- incoming messages -------------------------------------------------
    def on_message(self, msg):
        user, chat = msg.get("from", {}).get("id"), msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if not self.config["owner"] and text == f"/start {self.pair_code}" and msg["chat"]["type"] == "private":
            self.config["owner"] = user
            save_config(self.config)
            print("Owner registered:", msg["from"].get("first_name", user))
            self.say(chat, "✅ The bot is now linked to your account.\n\n" + HELP)
            return
        if user != self.config["owner"]:         # strangers get no answer at all
            if not self.config["owner"] and msg["chat"]["type"] == "private":
                self.say(chat, "To link this bot, open the link shown in the program window on your computer.")
            return
        if text.startswith("/"):
            words = text.split()
            self.on_command(chat, words[0].split("@")[0].lower(), words[1:])
            return

        links = extract_links(msg)
        usable = [u for u in links if not is_telegram_link(u)]
        if usable:
            self.add(usable, chat, msg["message_id"])
        elif links:
            self.say(chat, "This link leads to Telegram itself, it is not a direct file link.", reply_to=msg["message_id"])
        else:
            self.say(chat, "I found no link in this message.", reply_to=msg["message_id"])

    def on_command(self, chat, command, args):
        if command == "/threads":
            self.say(chat, *self.threads_menu())
        elif command == "/folder":
            self.say(chat, f"📁 <code>{html.escape(self.config['folder'])}</code>")
        elif command == "/queue":
            self.say(chat, *self.queue_view())
        elif command == "/report":
            self.send_report(chat)
        elif command == "/clear":
            self.say(chat, plural(self.store.clear_finished(), "link")
                     + " removed from the list. The downloaded files were not touched.")
        elif command == "/manage" or command in ("/restart", "/delete") and not args:
            self.open_manager(chat)
        elif command in ("/cancel", "/restart", "/delete"):
            self.on_numbers(chat, command, {a.strip("#,").lower() for a in args})
        else:
            self.say(chat, HELP)

    def on_numbers(self, chat, command, wanted):
        """/cancel, /restart and /delete with link numbers or "all"."""
        if not wanted:
            self.say(chat, "Add the number of the link, e.g. <code>/cancel 12</code>\n"
                           "For all of them: <code>/cancel all</code>")
            return
        usable = ("queued", "connecting", "running", "paused", "failed") if command == "/cancel" else STOPPED
        numbers = [r["number"] for r in self.rows()
                   if r["status"] in usable and ("all" in wanted or str(r["number"]) in wanted)]
        if not numbers:
            self.say(chat, "There is no unfinished link with that number." if command == "/cancel" else
                     "There is no paused, failed or cancelled link with that number.\n"
                     "A running download has to be cancelled first.")
        elif command == "/delete":
            self.open_manager(chat, numbers, confirm=True)
        else:
            done = [n for n in numbers if (self.stop(n, "cancel") if command == "/cancel" else self.resume(n))]
            self.say(chat, ("⛔ Cancelled: " if command == "/cancel" else "🔁 Restarted: ")
                     + " ".join(f"#{n}" for n in done))

    def threads_menu(self):
        now = self.config["connections"]
        row = [{"text": f"✓ {n}" if n == now else str(n), "callback_data": f"threads:{n}"} for n in (1, 4, 8, 16)]
        return "Connections per file (for new downloads):", [row]

    def on_button(self, query):
        if query["from"]["id"] != self.config["owner"]:
            return
        answer, alert = "", False
        kind, _, rest = query.get("data", "").partition(":")
        msg = query.get("message") or {}
        chat = msg.get("chat", {}).get("id")

        if kind == "threads" and rest.isdigit():
            self.config["connections"] = max(1, min(32, int(rest)))
            save_config(self.config)
            text, rows = self.threads_menu()
            self.try_edit(chat, msg["message_id"], text, {"inline_keyboard": rows})
            answer = plural(int(rest), "connection")
        elif kind == "queue":
            if rest == "refresh":
                text, rows = self.queue_view()
                self.try_edit(chat, msg["message_id"], text, {"inline_keyboard": rows})
            elif rest == "report":
                self.send_report(chat)
            elif rest == "retry":
                failed = [r["number"] for r in self.rows() if r["status"] == "failed"]
                for number in failed:
                    self.resume(number)
                answer = plural(len(failed), "link") + " queued again"
        elif kind == "sel":
            answer = self.on_manager(chat, msg["message_id"], rest)
        elif kind == "job":
            number, _, action = rest.partition(":")
            if action == "resume":
                ok = self.resume(int(number))
            elif action == "delete":
                ok = any(r["number"] == int(number) and r["status"] in STOPPED for r in self.rows())
                if ok:
                    self.open_manager(chat, [int(number)], confirm=True)
            else:
                ok = self.stop(int(number), action)
            if not ok:
                answer, alert = "This link is no longer in the queue.", True
        self.try_call("answerCallbackQuery", callback_query_id=query["id"], text=answer, show_alert=alert)

    # ---- the queue ---------------------------------------------------------
    def rows(self):
        """Every link ever sent (until /clear), with live numbers for the running ones."""
        with self.wake:
            return [self.jobs[r["number"]].row() if r["number"] in self.jobs else r for r in self.store.all()]

    def queue_view(self):
        rows = self.rows()
        if not rows:
            return "The queue is empty. Send a link.", None
        buttons = [[{"text": "🔄 Refresh", "callback_data": "queue:refresh"},
                    {"text": "📄 Full report", "callback_data": "queue:report"}]]
        if any(r["status"] == "failed" for r in rows):
            buttons.append([{"text": "🔁 Retry failed", "callback_data": "queue:retry"}])
        if any(r["status"] in STOPPED for r in rows):
            buttons.append([{"text": "☑️ Select to restart or delete", "callback_data": "sel:open"}])
        return report_text(f"<b>Download queue</b>  {time.strftime('%H:%M:%S')}", rows), buttons

    # ---- selecting links to restart or delete ------------------------------
    def manager_view(self, pick):
        rows = [r for r in self.rows() if r["status"] in STOPPED]
        pick["numbers"] &= {r["number"] for r in rows}      # some may have changed meanwhile
        back = [{"text": "◀️ Queue", "callback_data": "sel:back"}]
        if not rows:
            return "There are no paused, failed or cancelled links.", [back]
        pages = (len(rows) - 1) // PER_PAGE + 1
        page = pick["page"] = max(0, min(pick["page"], pages - 1))
        chosen = len(pick["numbers"])
        buttons = []
        for r in rows[page * PER_PAGE:(page + 1) * PER_PAGE]:
            mark = "☑️" if r["number"] in pick["numbers"] else "⬜"
            label = f"{mark} {STATUS[r['status']][0]} #{r['number']} {progress(r)}".rstrip()
            buttons.append([{"text": f"{label}  {shorten(r['name'], 26)}", "callback_data": f"sel:t:{r['number']}"}])
        if pages > 1:
            buttons.append([{"text": "‹", "callback_data": f"sel:p:{(page - 1) % pages}"},
                            {"text": f"{page + 1} / {pages}", "callback_data": f"sel:p:{page}"},
                            {"text": "›", "callback_data": f"sel:p:{(page + 1) % pages}"}])
        buttons.append([{"text": "Select none", "callback_data": "sel:none"} if chosen == len(rows) else
                        {"text": f"Select all ({len(rows)})", "callback_data": "sel:all"}])
        if chosen:
            buttons.append([{"text": f"🔁 Restart ({chosen})", "callback_data": "sel:restart"},
                            {"text": f"🗑 Delete ({chosen})", "callback_data": "sel:delete"}])
        buttons.append(back)
        return (f"<b>Restart or delete links</b>\n{summary(rows)}\n\n"
                f"Tap the links to select them. Selected: {chosen}"), buttons

    def confirm_view(self, pick):
        rows = [r for r in self.rows() if r["number"] in pick["numbers"] and r["status"] in STOPPED]
        lines = [f"🗑 <b>Delete {plural(len(rows), 'link')} and the incomplete files?</b>"]
        lines += [f"#{r['number']} {html.escape(shorten(r['name'], 40))} {progress(r)}".rstrip() for r in rows[:20]]
        if len(rows) > 20:
            lines.append(f"… and {len(rows) - 20} more")
        return "\n".join(lines), [[{"text": "🗑 Yes, delete", "callback_data": "sel:yes"},
                                   {"text": "No", "callback_data": "sel:no"}]]

    def open_manager(self, chat, numbers=(), confirm=False):
        pick = {"numbers": set(numbers), "page": 0}
        sent = self.say(chat, *(self.confirm_view if confirm else self.manager_view)(pick))
        if sent:
            self.remember_pick(sent["message_id"], pick)

    def remember_pick(self, message, pick):
        self.picked[message] = pick
        while len(self.picked) > 20:
            self.picked.pop(next(iter(self.picked)))

    def on_manager(self, chat, message, action):
        """A button on the selection message was pressed. Returns a short notice for the user."""
        action, _, value = action.partition(":")
        if action == "new":
            self.open_manager(chat)
            return ""
        if message not in self.picked:
            self.remember_pick(message, {"numbers": set(), "page": 0})
            if action in ("restart", "delete", "yes"):      # the program was restarted in between
                text, rows = self.manager_view(self.picked[message])
                self.try_edit(chat, message, text, {"inline_keyboard": rows})
                return "Please select again"
        pick, notice, view = self.picked[message], "", self.manager_view
        if action == "open":
            pick["numbers"] = set()
        elif action == "t":
            pick["numbers"] ^= {int(value)}
        elif action == "p":
            pick["page"] = int(value)
        elif action == "all":
            pick["numbers"] = {r["number"] for r in self.rows() if r["status"] in STOPPED}
        elif action == "none":
            pick["numbers"] = set()
        elif action == "restart":
            count = sum(self.resume(n) for n in sorted(pick["numbers"]))
            pick["numbers"] = set()
            notice, view = f"{plural(count, 'link')} restarted", lambda _: self.queue_view()
        elif action == "delete" and pick["numbers"]:
            view = self.confirm_view
        elif action == "yes":
            results = [self.delete(n) for n in sorted(pick["numbers"])]
            pick["numbers"] = set()
            notice = f"{plural(sum(results), 'link')} deleted"
            if not all(results):
                notice += f", {len(results) - sum(results)} not: running or file in use"
        elif action == "back":
            view = lambda _: self.queue_view()
        text, rows = view(pick)
        self.try_edit(chat, message, text, {"inline_keyboard": rows or []})
        return notice

    def send_report(self, chat):
        rows = self.rows()
        if not rows:
            self.say(chat, "The list is still empty.")
            return
        name = time.strftime("download_report_%Y-%m-%d_%H-%M.html")
        try:
            self.api.upload("sendDocument", "document", name, report_html(rows).encode("utf-8"),
                            chat_id=chat, caption=summary(rows))
        except TelegramError as e:
            print("sendDocument failed:", e)

    def add(self, links, chat, reply_to):
        """Put every link of one message into the queue, in order."""
        new, known = [], []
        with self.wake:
            for url in links:
                number = self.store.find_open(url)
                if number is not None:
                    known.append(number)
                    continue
                job = Job(Download(url, self.config["folder"], self.config["connections"]), chat, reply_to)
                self.store.save(job)             # on disk first; everything else can be repeated
                self.jobs[job.number] = job
                new.append(job)
        for number in known:                     # sent again: wake it up if it was stopped
            self.resume(number)

        if len(new) == 1 and not known:
            text, markup = new[0].render()
            sent = self.say(chat, text, markup["inline_keyboard"], reply_to, silent=True)
            new[0].message = sent["message_id"] if sent else None
            new[0].shown_state = "queued"
        else:
            lines = []
            if new:
                span = f"#{new[0].number}" + (f" to #{new[-1].number}" if len(new) > 1 else "")
                lines.append(f"➕ {plural(len(new), 'link')} added to the queue: {span}")
            if known:
                lines.append("♻️ Already in the queue: " + " ".join(f"#{n}" for n in known))
            self.say(chat, "\n".join(lines) + "\n/queue", reply_to=reply_to, silent=True)
        for job in new:
            self.enqueue(job)

    def job(self, number):
        """A job by number, loaded from disk if it is not in memory."""
        if number not in self.jobs:
            row = self.store.get(number)
            if row is None or row["status"] == "done":
                return None
            self.jobs[number] = Job.from_row(row)
        job = self.jobs[number]
        return None if job.download.state in ("done", "deleted") else job

    def enqueue(self, job, delay=0.0):
        with self.wake:
            job.download.prepare()
            job.reported, job.finished = False, None
            job.not_before = time.monotonic() + delay
            self.store.save(job)
            self.jobs[job.number] = job
            self.waiting.append(job)
            self.wake.notify()

    def resume(self, number):
        with self.wake:
            job = self.job(number)
            if job is None:
                return False
            if not job.download.is_active:
                job.tries = 0
                self.enqueue(job)
            elif job in self.waiting:
                job.not_before = 0.0             # skip the pause before an automatic retry
            return True

    def stop(self, number, action):
        """action: pause or cancel"""
        with self.wake:
            job = self.job(number)
            if job is None:
                return False
            waiting = job in self.waiting
            was_active = job.download.is_active
            getattr(job.download, action)()
            if waiting:
                self.waiting.remove(job)
                job.download.run()               # does no work, only settles the state
            if waiting or not was_active:
                self.settle(job)
            return True

    def delete(self, number):
        """Remove a stopped link from the queue together with its incomplete file."""
        with self.wake:
            job = self.job(number)
            if job is None or job.download.state not in STOPPED:
                return False
            d = job.download
            if not (d.target and self.store.shares_target(number, d.target)) and not d.delete_partial():
                return False                     # the file is in use by another program
            self.store.delete(number)
            d.state = "deleted"                  # refresh_loop updates the message, then forgets the job
            return True

    def settle(self, job):
        """A job came to rest: write the outcome to disk."""
        if job.download.state in ("done", "failed", "cancelled"):
            job.finished = time.time()
            self.unreported = True
        self.store.save(job)

    def worker(self):
        while True:
            with self.wake:
                now = time.monotonic()
                job = None if self.stopping else next((j for j in self.waiting if j.not_before <= now), None)
                if job is None:
                    self.wake.wait(1)
                    continue
                self.waiting.remove(job)
            try:
                self.work(job)
            except Exception as e:
                print(f"Internal problem with #{job.number}:", type(e).__name__, e)

    def work(self, job):
        d = job.download
        if job.message is None and d._intent is None:
            text, markup = job.render()
            sent = self.say(job.chat, text, markup["inline_keyboard"], job.reply_to, silent=True)
            job.message = sent["message_id"] if sent else None
        result = d.run()
        with self.wake:
            if d.state == "failed" and job.tries < AUTO_RETRIES and self.is_temporary(job) and not self.stopping:
                job.tries += 1
                print(f"[retry {job.tries}/{AUTO_RETRIES}] #{job.number} {d.name}  ({d.error})")
                self.enqueue(job, RETRY_DELAY * job.tries)
                return
            self.settle(job)
        print(f"[{result}] #{job.number} {d.name}" + (f"  ({d.error})" if d.error else ""))

    def is_temporary(self, job):
        """Worth trying again later without asking the user?"""
        error = job.download.error
        if error.kind in ("network", "incomplete"):
            return True
        if error.kind != "http":
            return False
        if error.detail == "429" or error.detail.startswith("5"):
            return True
        # many hosts answer 403 when one visitor opens too many connections at once
        host = urlsplit(job.download.url).hostname
        return error.detail == "403" and any(
            j is not job and j.download.state == "running" and urlsplit(j.download.url).hostname == host
            for j in self.jobs.values())

    # ---- keeping the chat up to date ---------------------------------------
    def refresh_loop(self):
        while not self.stopping:
            time.sleep(0.7)
            with self.wake:
                jobs = list(self.jobs.values())
            for job in jobs:
                state = job.download.state
                # Telegram limits how often a message may be edited
                if state != job.shown_state or (state == "running" and time.monotonic() - job.shown_at > 3):
                    self.refresh(job)
                with self.wake:
                    if not job.download.is_active and job.shown_state == job.download.state:
                        self.jobs.pop(job.number, None)
            try:
                self.announce_when_empty()
            except Exception as e:
                print("Could not send the final report:", type(e).__name__, e)

    def announce_when_empty(self):
        """One message with sound when the last download of the queue has ended."""
        now = time.monotonic()
        with self.wake:
            if self.waiting or any(j.download.is_active for j in self.jobs.values()):
                self.idle_since = None
                return
            if self.idle_since is None:
                self.idle_since = now
            # wait a moment: more links may be on their way
            if now - self.idle_since < IDLE_DELAY or not self.unreported:
                return
            rows = self.store.unreported()
        if any(r["status"] in ("done", "failed") for r in rows):
            failed = any(r["status"] == "failed" for r in rows)
            title = "🏁 <b>The download queue is empty</b>"
            if failed:
                title += ", but some links failed."
            elif all(r["status"] == "done" for r in rows):
                title += ". Everything was downloaded."
            paused = sum(r["status"] == "paused" for r in self.store.all())
            text = report_text(title, rows) + (f"\n🟡 Still paused: {paused}" if paused else "")
            buttons = [[{"text": "📄 Full report", "callback_data": "queue:report"}]]
            if failed:
                buttons[0].insert(0, {"text": "🔁 Retry", "callback_data": "queue:retry"})
            if failed or paused:
                buttons.append([{"text": "☑️ Select to restart or delete", "callback_data": "sel:new"}])
            if not self.say(self.config["owner"], text, buttons):
                self.idle_since = now + 10       # no connection to Telegram: try again soon
                return
        with self.wake:
            self.store.mark_reported([r["number"] for r in rows])
            for r in rows:
                if r["number"] in self.jobs:
                    self.jobs[r["number"]].reported = True
            self.unreported = bool(self.store.unreported())

    def refresh(self, job):
        state, view = job.download.state, job.render()
        if view == job.shown or job.message is None:
            job.shown_state = state
            return
        wait = self.try_edit(job.chat, job.message, *view)
        job.shown_at = time.monotonic() + (wait or 0)
        if not wait:
            job.shown, job.shown_state = view, state

    def try_edit(self, chat, message, text, markup):
        """Returns the number of seconds Telegram wants us to wait, if any."""
        try:
            self.api.call("editMessageText", chat_id=chat, message_id=message, text=text, parse_mode="HTML",
                          reply_markup=markup, link_preview_options={"is_disabled": True})
        except TelegramError as e:
            if e.code == 429:
                time.sleep(min(e.retry_after, 30))
                return e.retry_after or 1
            if e.code == 0:
                return 1                         # no network: try again later
            if "not modified" not in str(e):
                print("editMessageText failed:", e)
        return 0


# ----------------------------------------------------------------------------
# Configuration and command line
# ----------------------------------------------------------------------------
def save_config(config):
    CONFIG_FILE.write_text(json.dumps(config, indent=2, ensure_ascii=False), "utf-8")
    if os.name != "nt":
        CONFIG_FILE.chmod(0o600)


def load_config():
    if CONFIG_FILE.exists():
        try:
            config = json.loads(CONFIG_FILE.read_text("utf-8-sig"))
            config["token"]
        except (ValueError, KeyError, TypeError):
            sys.exit(f"{CONFIG_FILE} is damaged. Fix it or delete it and start again.")
    else:
        default = Path.home() / "Downloads" / "Telegram"
        print("First run. Open https://t.me/BotFather, send /newbot, and copy the token it gives you.\n")
        token = ""
        while not re.fullmatch(r"\d+:[\w-]{30,}", token):
            token = input("Bot token: ").strip()
        folder = input(f"Download folder [{default}]: ").strip().strip('"')
        config = {"token": token, "folder": str(Path(folder).expanduser().resolve() if folder else default)}
    config.setdefault("folder", str(Path.home() / "Downloads" / "Telegram"))
    config.setdefault("connections", DEFAULT_CONNECTIONS)
    config.setdefault("owner", None)
    save_config(config)
    return config


def download_here(url, connections, folder):
    d = Download(url, folder, connections)
    t = threading.Thread(target=d.run, daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(0.5)
            if d.state == "running":
                share = f"{d.downloaded / d.size:4.0%}" if d.size else "    "
                print(f"\r{share}  {human_size(d.downloaded)} / {human_size(d.size)}  "
                      f"{human_size(d.speed)}/s  ETA {human_time(d.eta)}  x{d.active}      ", end="", flush=True)
    except KeyboardInterrupt:
        d.pause()
        t.join(35)
    print()
    if d.state == "done":
        print(f"Saved {d.target}  ({human_size(d.size)}, {human_time(d.elapsed)}, {human_size(d.average_speed)}/s)")
        return 0
    if d.state == "paused":
        print("Paused. Run the same command again to continue." if d.resumable else "Stopped.")
    else:
        print("Failed:", d.error)
    return 1


# ---- starting with Windows ---------------------------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"     # per user, needs no administrator rights


def is_running():
    """The running program keeps the queue file locked."""
    try:
        Store(QUEUE_FILE).close()
        return False
    except sqlite3.OperationalError:
        return True


def stop_running():
    """Ask a running copy to save its work and exit. Returns False if it does not react."""
    if not is_running():
        return True
    STOP_FILE.touch()
    try:
        for _ in range(15):
            time.sleep(1)
            if not is_running():
                return True
        return False
    finally:
        STOP_FILE.unlink(missing_ok=True)


def autostart_command():
    return [sys.executable, str(Path(__file__).resolve()), "--keep-open"]


OLD_NAME = "tg_idm"                      # the earlier name of this program


def adopt_old_files():
    """Keep token, owner, queue and autostart from the time the program had its earlier name."""
    for kind in ("config.json", "queue.db", "queue.db-journal", "log.txt"):
        old, new = HERE / f"{OLD_NAME}_{kind}", HERE / f"{APP}_{kind}"
        if old.exists() and not new.exists():
            try:
                old.rename(new)
            except OSError:
                pass                     # e.g. the old program is still running
    if os.name != "nt":
        return
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_ALL_ACCESS) as key:
            winreg.QueryValueEx(key, OLD_NAME)
            winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, subprocess.list2cmdline(autostart_command()))
            winreg.DeleteValue(key, OLD_NAME)
    except OSError:
        pass                             # no old autostart entry


def set_autostart(on):
    if os.name != "nt":
        sys.exit("--autostart works on Windows only.")
    import winreg
    if not on:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            for name in (APP, OLD_NAME):
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
        print("Autostart is off. A copy that is open now stays open.")
        return

    if "windowsapps" in sys.base_prefix.lower():
        sys.exit("This Python comes from the Microsoft Store, and Windows does not let it set up autostart.\n"
                 "Install Python from https://www.python.org/downloads/ and try again.")
    if not load_config()["owner"]:
        sys.exit(f"Link the bot to your Telegram account first:  py {Path(__file__).name}")
    command = autostart_command()
    line = subprocess.list2cmdline(command)
    if len(line) > 260:
        sys.exit("The folder path is too long for Windows autostart. Move the program to a shorter path.")
    if not stop_running():
        sys.exit("The program is still running in another window. Close that window and try again.")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, APP, 0, winreg.REG_SZ, line)
        try:
            winreg.DeleteValue(key, OLD_NAME)
        except FileNotFoundError:
            pass
    print("Autostart is on. The program opens in its own window each time you sign in to Windows.\n"
          "Opening it now. You can close this window.")
    subprocess.Popen(command, creationflags=subprocess.CREATE_NEW_CONSOLE,
                     cwd=str(Path(__file__).resolve().parent))


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")     # never crash on a name the console cannot show
    adopt_old_files()
    p = argparse.ArgumentParser(description="Download links sent to a Telegram bot, with several connections")
    p.add_argument("url", nargs="?", help="download this link and exit (no Telegram)")
    p.add_argument("-n", "--connections", type=int, default=DEFAULT_CONNECTIONS, help="connections per file")
    p.add_argument("-o", "--folder", default=".", help="where to save (only with URL)")
    p.add_argument("--autostart", choices=("on", "off"), help="open with Windows, or stop doing so")
    p.add_argument("--stop", action="store_true", help="stop the running program")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__} ({__date__}) by {__author__}")
    p.add_argument("--keep-open", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.url:
        sys.exit(download_here(args.url, args.connections, args.folder))
    if args.stop:
        if not stop_running():
            sys.exit("The program does not react. Close its window, or restart the PC.")
        print("The program is stopped.")
        return
    if args.autostart:
        set_autostart(args.autostart == "on")
        return
    try:
        Bot(load_config()).run()
    except SystemExit as e:
        if args.keep_open and e.code:            # otherwise the window closes before you can read why
            print(f"\n{e.code}")
            input("Press Enter to close this window.")
        raise


if __name__ == "__main__":
    main()
