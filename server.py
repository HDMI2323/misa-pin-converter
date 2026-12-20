#!/usr/bin/env python3
"""Misa Misa pin converter: turns a Pinterest video pin into a GIF that Roblox can play.

GET /health            -> "ok"
GET /convert?url=<pin> -> image/gif (first N seconds of the pin's video), or a plain-text error

Standard library only. Needs ffmpeg on PATH (or FFMPEG=/path/to/ffmpeg).
Settings come from environment variables, all optional:
  PORT            listen port                                   (8080)
  BIND            listen address                                (0.0.0.0)
  CACHE_DIR       where finished GIFs are kept                  (./cache)
  CACHE_MAX_MB    cache size cap, oldest files removed first    (2048)
  RATE_PER_MIN    convert requests per client per minute        (10)
  MAX_JOBS        ffmpeg conversions running at once            (2)
  GIF_SECONDS     seconds of video kept                         (8)
  GIF_WIDTH       output width in pixels                        (480)
  GIF_FPS         output frames per second                      (12)
  TRUST_PROXY     1 = take the client IP from X-Forwarded-For   (0)
  FFMPEG          path to ffmpeg                                (ffmpeg)
"""
import hashlib
import http.client
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
BIND = os.environ.get("BIND", "0.0.0.0")
CACHE_DIR = os.path.abspath(os.environ.get("CACHE_DIR", "cache"))
CACHE_MAX = int(os.environ.get("CACHE_MAX_MB", "2048")) * 1024 * 1024
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "10"))
MAX_JOBS = int(os.environ.get("MAX_JOBS", "2"))
GIF_SECONDS = int(os.environ.get("GIF_SECONDS", "8"))
GIF_WIDTH = int(os.environ.get("GIF_WIDTH", "480"))
GIF_FPS = int(os.environ.get("GIF_FPS", "12"))
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")

PAGE_MAX = 6 * 1024 * 1024          # bytes read from a pin page
MP4_MAX = 80 * 1024 * 1024          # bytes downloaded for the source video
GIF_MAX = 30 * 1024 * 1024          # a bigger GIF is redone smaller (the script refuses >40 MB)
NET_TIMEOUT = 20                    # seconds per network call
FFMPEG_TIMEOUT = int(os.environ.get("FFMPEG_TIMEOUT", "90"))   # seconds per ffmpeg run; raise on tiny CPUs
MAX_REDIRECTS = 6
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0.0.0 Safari/537.36")

# Hosts the server will ever talk to. Every redirect hop is checked against this too, so a pin link
# cannot be used to make the server fetch something else.
PAGE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*pinterest\.(?:[a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})$|^pin\.it$")
MEDIA_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*pinimg\.com$")


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def host_of(url):
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if p.scheme != "https" or not p.hostname or p.port not in (None, 443):
        return None
    return p.hostname.lower()


def page_url_ok(url):
    h = host_of(url)
    return bool(h and (PAGE_HOST.match(h) or MEDIA_HOST.match(h)))


def media_url_ok(url):
    h = host_of(url)
    return bool(h and MEDIA_HOST.match(h))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _public_address(host):
    """Refuse hosts that resolve to loopback / private / link-local space (SSRF guard)."""
    import ipaddress
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise Fail(502, "could not resolve " + host)
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise Fail(400, "refused address for " + host)


def fetch(url, limit, allow):
    """GET url following redirects by hand; every hop must pass `allow`. Returns (bytes, final url)."""
    for _ in range(MAX_REDIRECTS + 1):
        if not allow(url):
            raise Fail(400, "link is not an allowed pinterest/pinimg https link")
        _public_address(host_of(url))
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        try:
            resp = _opener.open(req, timeout=NET_TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            raise Fail(502, "source answered HTTP %d" % e.code)
        except (urllib.error.URLError, socket.timeout, http.client.HTTPException, OSError) as e:
            raise Fail(502, "download failed: %s" % e)
        with resp:
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise Fail(413, "source is too large")
            buf = bytearray()
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > limit:
                    raise Fail(413, "source is too large")
            return bytes(buf), url
    raise Fail(502, "too many redirects")


def pick_mp4(html):
    text = html.replace("\\u002F", "/").replace("\\/", "/")
    seen, urls = set(), []
    for m in re.finditer(r"https:[^\"'\s<>\\]+\.mp4[^\"'\s<>\\]*", text):
        u = m.group(0)
        if u not in seen and media_url_ok(u):
            seen.add(u)
            urls.append(u)
    if not urls:
        raise Fail(404, "no video found on that pin")

    def rank(u):
        for i, tag in enumerate(("720", "480", "1080")):
            if tag in u:
                return i
        return 3
    return sorted(urls, key=rank)[0]


def pin_id(url):
    m = re.search(r"/pin/(\d{6,})", url)
    return m.group(1) if m else None


def find_mp4(url):
    """Pinterest serves a different, often video-less, page to some datacenter addresses. So the pin page is
    tried first, and if it has no video the small public pin-info endpoint (same data, tiny JSON) is used."""
    page, final = fetch(url, PAGE_MAX, page_url_ok)
    try:
        return pick_mp4(page.decode("utf-8", "replace"))
    except Fail as e:
        if e.code != 404:
            raise
        pid = pin_id(url) or pin_id(final)
        if not pid:
            raise
    api = "https://widgets.pinterest.com/v3/pidgets/pins/info/?pin_ids=" + pid
    info, _ = fetch(api, PAGE_MAX, page_url_ok)
    return pick_mp4(info.decode("utf-8", "replace"))


def cache_key(url):
    m = re.search(r"/pin/(\d+)", url)
    if m:
        return "pin" + m.group(1)
    return "u" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]


def run_ffmpeg(src, dst, width, fps):
    vf = ("fps=%d,scale=%d:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];"
          "[b][p]paletteuse=dither=bayer:bayer_scale=3" % (fps, width))
    cmd = [FFMPEG, "-v", "error", "-y", "-t", str(GIF_SECONDS), "-i", src, "-vf", vf, "-loop", "0", dst]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise Fail(504, "conversion timed out")
    except FileNotFoundError:
        raise Fail(500, "ffmpeg is not installed on the server")
    if r.returncode != 0 or not os.path.isfile(dst):
        raise Fail(502, "ffmpeg failed: " + r.stderr.decode("utf-8", "replace")[-200:])


_jobs = threading.BoundedSemaphore(MAX_JOBS)
_key_locks = {}
_key_locks_guard = threading.Lock()


def _lock_for(key):
    with _key_locks_guard:
        return _key_locks.setdefault(key, threading.Lock())


def convert(url):
    key = cache_key(url)
    gif = os.path.join(CACHE_DIR, key + ".gif")
    with _lock_for(key):  # two people asking for the same pin share one conversion
        if os.path.isfile(gif):
            os.utime(gif, None)
            return gif
        if not _jobs.acquire(timeout=60):
            raise Fail(503, "server is busy, try again in a minute")
        try:
            if url.lower().split("?")[0].endswith(".mp4"):
                if not media_url_ok(url):
                    raise Fail(400, "mp4 links must be on pinimg.com")
                mp4_url = url
            else:
                mp4_url = find_mp4(url)
            video, _ = fetch(mp4_url, MP4_MAX, media_url_ok)
            with tempfile.TemporaryDirectory(prefix="pinconv_") as tmp:
                src = os.path.join(tmp, "in.mp4")
                with open(src, "wb") as f:
                    f.write(video)
                width, fps = GIF_WIDTH, GIF_FPS
                for _ in range(3):
                    out = os.path.join(tmp, "out.gif")
                    run_ffmpeg(src, out, width, fps)
                    if os.path.getsize(out) <= GIF_MAX:
                        break
                    width, fps = int(width * 0.75), max(8, fps - 2)
                else:
                    raise Fail(413, "result is too large even after shrinking")
                os.makedirs(CACHE_DIR, exist_ok=True)
                part = gif + ".part"
                shutil.move(out, part)
                os.replace(part, gif)
        finally:
            _jobs.release()
        trim_cache()
        return gif


_trim_lock = threading.Lock()


def trim_cache():
    with _trim_lock:
        try:
            files = [os.path.join(CACHE_DIR, n) for n in os.listdir(CACHE_DIR) if n.endswith(".gif")]
        except OSError:
            return
        info = []
        for f in files:
            try:
                st = os.stat(f)
                info.append((st.st_mtime, st.st_size, f))
            except OSError:
                pass
        total = sum(s for _, s, _ in info)
        for _, size, f in sorted(info):
            if total <= CACHE_MAX:
                break
            try:
                os.remove(f)
                total -= size
            except OSError:
                pass


_hits = {}
_hits_lock = threading.Lock()


def rate_ok(ip):
    now = time.time()
    with _hits_lock:
        recent = [t for t in _hits.get(ip, []) if now - t < 60]
        if len(recent) >= RATE_PER_MIN:
            _hits[ip] = recent
            return False
        recent.append(now)
        _hits[ip] = recent
        if len(_hits) > 5000:  # forget idle clients
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
                del _hits[k]
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "PinConv/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_ip(), fmt % args))

    def client_ip(self):
        if TRUST_PROXY:
            fwd = self.headers.get("X-Forwarded-For", "")
            if fwd:
                return fwd.split(",")[-1].strip()
        return self.client_address[0]

    def send_bytes(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        try:
            if parts.path == "/health":
                return self.send_bytes(200, "text/plain", b"ok")
            if parts.path != "/convert":
                return self.send_bytes(404, "text/plain", b"not found")
            if not rate_ok(self.client_ip()):
                return self.send_bytes(429, "text/plain", b"too many requests, wait a minute")
            q = urllib.parse.parse_qs(parts.query)
            url = (q.get("url") or [""])[0].strip()
            if not url or len(url) > 600 or not page_url_ok(url):
                return self.send_bytes(400, "text/plain", b"only pinterest, pin.it and pinimg https links are accepted")
            gif = convert(url)
            with open(gif, "rb") as f:
                data = f.read()
            self.send_bytes(200, "image/gif", data)
        except Fail as e:
            self.send_bytes(e.code, "text/plain", e.msg.encode("utf-8", "replace"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep the server alive whatever a pin throws at it
            sys.stderr.write("unhandled: %r\n" % (e,))
            try:
                self.send_bytes(500, "text/plain", b"internal error")
            except OSError:
                pass


def main():
    if shutil.which(FFMPEG) is None and not os.path.isfile(FFMPEG):
        sys.exit("ffmpeg not found. Install it or set FFMPEG=/path/to/ffmpeg")
    os.makedirs(CACHE_DIR, exist_ok=True)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print("pin converter on %s:%d  cache=%s  jobs=%d  rate=%d/min" % (BIND, PORT, CACHE_DIR, MAX_JOBS, RATE_PER_MIN),
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
