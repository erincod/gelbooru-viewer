#!/usr/bin/env python3
"""Serves gelbooru-viewer.html and forwards API calls and images from gelbooru.com.
Run: py server.py   then open http://localhost:8000
Only gelbooru.com hosts are allowed, and the server listens on this computer only."""
import hashlib, http.client, http.server, io, pathlib, threading, urllib.parse

try:
    from PIL import Image          # optional: py -m pip install pillow  (makes gallery images smaller)
    RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS
except ImportError:
    Image = None

PORT = 8000
HERE = pathlib.Path(__file__).resolve().parent
CACHE = HERE / "cache"             # gallery images are kept here, so anything seen before shows instantly
CACHE_MAX_MB, CACHE_KEEP_MB = 1500, 1000
EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
_local = threading.local()


def allowed(host):
    return bool(host) and (host == "gelbooru.com" or host.endswith(".gelbooru.com"))


def upstream(p, headers):
    """GET over a kept-alive connection (one per thread and host) to skip repeated TLS handshakes."""
    pool = getattr(_local, "pool", None)
    if pool is None:
        pool = _local.pool = {}
    key = (p.scheme, p.hostname, p.port)
    path = (p.path or "/") + ("?" + p.query if p.query else "")
    for attempt in (0, 1):
        conn = pool.get(key)
        if conn is None:
            cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
            conn = pool[key] = cls(p.hostname, p.port, timeout=30)
        try:
            conn.request("GET", path, headers=headers)
            return conn, conn.getresponse()
        except (http.client.HTTPException, OSError):
            conn.close()
            pool.pop(key, None)
            if attempt:
                raise


def fetch_all(target):
    """Download a whole file (following redirects). Returns (status, content_type, body)."""
    headers = {"User-Agent": "Mozilla/5.0 (GelbooruViewer)", "Referer": "https://gelbooru.com/"}
    for _ in range(4):
        p = urllib.parse.urlparse(target)
        if p.scheme not in ("http", "https") or not allowed(p.hostname):
            return 403, "text/plain", b"Only gelbooru.com is allowed"
        conn, r = upstream(p, headers)
        try:
            body = r.read()
        except Exception:
            conn.close()
            getattr(_local, "pool", {}).pop((p.scheme, p.hostname, p.port), None)
            raise
        if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
            target = urllib.parse.urljoin(target, r.getheader("Location"))
            continue
        ctype = (r.getheader("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()
        return r.status, ctype, body
    return 502, "text/plain", b"Too many redirects"


def shrink(body, ctype, w, q):
    """Resize to the width the gallery actually shows and re-encode as WebP. None = keep the original."""
    if Image is None or ctype not in ("image/jpeg", "image/png", "image/webp"):
        return None
    try:
        im = Image.open(io.BytesIO(body))
        if getattr(im, "is_animated", False):
            return None
        if im.format == "JPEG" and im.width > w * 2:
            im.draft("RGB", (w, max(1, int(w * im.height / im.width))))   # decode JPEGs at reduced size: much faster
        if im.width > w:
            im.thumbnail((w, 10 ** 6), RESAMPLE, reducing_gap=2.0)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if ("A" in im.mode or "transparency" in im.info) else "RGB")
        out = io.BytesIO()
        im.save(out, "WEBP", quality=q, method=4)
        return out.getvalue()
    except Exception:
        return None


def prune_cache():
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in CACHE.iterdir() if f.is_file()]
        total = sum(x[1] for x in files)
        if total <= CACHE_MAX_MB * 1048576:
            return
        for _, size, f in sorted(files):
            f.unlink(missing_ok=True)
            total -= size
            if total <= CACHE_KEEP_MB * 1048576:
                break
    except OSError:
        pass


def wipe_cache():
    for f in CACHE.glob("*"):
        try:
            f.unlink()
        except OSError:
            pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code, body, ctype):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/proxy":
            return self.proxy(u)
        if u.path == "/clear-cache":
            wipe_cache()
            self.send_response(204)
            self.send_header("Clear-Site-Data", '"cache"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        page = HERE / "gelbooru-viewer.html"
        if u.path in ("/", "/index.html") and page.exists():
            return self.reply(200, page.read_bytes(), "text/html; charset=utf-8")
        self.reply(404, b"Not found", "text/plain")

    def image(self, body, ctype):
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True

    def tile(self, target, w, q):
        """Gallery image: served from the disk cache, otherwise downloaded once, shrunk and cached."""
        p = urllib.parse.urlparse(target)
        if p.scheme not in ("http", "https") or not allowed(p.hostname):
            return self.reply(403, b"Only gelbooru.com is allowed", "text/plain")
        w, q = max(100, min(w, 2000)), max(30, min(q, 95))
        key = hashlib.sha1(f"{target}|{w}|{q}".encode()).hexdigest()
        for ctype, ext in EXT.items():
            f = CACHE / (key + ext)
            try:
                body = f.read_bytes()
            except OSError:
                continue
            try:
                f.touch()
            except OSError:
                pass
            return self.image(body, ctype)
        try:
            status, ctype, body = fetch_all(target)
        except Exception as e:
            return self.reply(502, str(e).encode(), "text/plain")
        if status != 200 or ctype not in EXT:
            return self.reply(status, body, ctype)
        small = shrink(body, ctype, w, q)
        if small is not None and len(small) < len(body):
            body, ctype = small, "image/webp"
        try:
            CACHE.mkdir(exist_ok=True)
            tmp = CACHE / (key + ".tmp%d" % threading.get_ident())
            tmp.write_bytes(body)
            tmp.replace(CACHE / (key + EXT[ctype]))
        except OSError:
            pass
        self.image(body, ctype)

    def proxy(self, u):
        qs = urllib.parse.parse_qs(u.query)
        target = qs.get("url", [""])[0]
        if qs.get("t") and not self.headers.get("Range"):
            try:
                w, q = int(qs.get("w", ["800"])[0]), int(qs.get("q", ["70"])[0])
            except ValueError:
                w, q = 800, 70
            return self.tile(target, w, q)
        headers = {"User-Agent": "Mozilla/5.0 (GelbooruViewer)", "Referer": "https://gelbooru.com/"}
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            for _ in range(4):
                p = urllib.parse.urlparse(target)
                if p.scheme not in ("http", "https") or not allowed(p.hostname):
                    return self.reply(403, b"Only gelbooru.com is allowed", "text/plain")
                conn, r = upstream(p, headers)
                if r.status in (301, 302, 303, 307, 308) and r.getheader("Location"):
                    r.read()
                    target = urllib.parse.urljoin(target, r.getheader("Location"))
                    continue
                break
        except Exception as e:
            return self.reply(502, str(e).encode(), "text/plain")
        try:
            self.send_response(r.status)
            self.send_header("Content-Type", r.getheader("Content-Type", "application/octet-stream"))
            length = r.getheader("Content-Length")
            if length:
                self.send_header("Content-Length", length)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            for h in ("Content-Range", "Accept-Ranges"):
                if r.getheader(h):
                    self.send_header(h, r.getheader(h))
            if r.status < 400:
                self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        finally:
            if not r.isclosed():
                conn.close()
                getattr(_local, "pool", {}).pop((p.scheme, p.hostname, p.port), None)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer.request_queue_size = 128
    CACHE.mkdir(exist_ok=True)
    prune_cache()
    if Image is None:
        print("Tip: run  py -m pip install pillow  once, then restart. Gallery images get much smaller.")
    print(f"Open http://localhost:{PORT}  (Ctrl+C to stop)")
    http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
