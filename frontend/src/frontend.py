"""
Haystack Front End HTTP API — Stage 6 (WebP full + thumb, replicated, cached).

Orchestration:
  - upload:   generate id -> resize to full+thumb WebP -> write both to all stores
              -> register both sizes in directory
  - read:     cache -> (miss) directory -> try each store replica -> populate cache
  - delete:   delete both sizes from stores -> mark both deleted in directory
              -> invalidate both sizes in cache

Cache is a SOFT dependency:
  - Redis up:       cache is used for reads; hit/miss counters incremented
  - Redis down:     cache_get/cache_set swallow errors; reads fall through to store
  - Metrics:        haystack_cache_hits_total, haystack_cache_misses_total

Endpoints (lab contract):
  POST   /photos                      -> 201 {"id":"..."}
  GET    /photos/{id}?size=full|thumb -> 200 image/webp or 404
  DELETE /photos/{id}                 -> 204 or 404
  GET    /healthz                     -> 200 if system can serve reads
  GET    /metrics                     -> Prometheus text
"""

import argparse
import json
import os
import time
import uuid
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from io import BytesIO

from PIL import Image           # pip install Pillow
import redis                    # soft dependency
import threading

# Globals
STORES: list[dict] = []
DIRECTORY_URL: str = ""
CACHE = None
CACHE_HITS = 0
CACHE_MISSES = 0
CACHE_TTL_SECONDS = 3600
DEFAULT_CONTENT_TYPE = "image/webp"
SIZES = ("full", "thumb")

_COUNTER_LOCK = threading.Lock()


# ---------------------------------------------------------------------- #
#  Image processing
# ---------------------------------------------------------------------- #
def process_upload(png_bytes: bytes) -> dict[str, bytes]:
    """Given raw input bytes, return {"full": webp_bytes, "thumb": webp_bytes}."""
    img = Image.open(BytesIO(png_bytes)).convert("RGB")
    w, h = img.size

    # Full: max 800x800, aspect preserved, no upscale.
    scale = min(800 / w, 800 / h, 1.0)
    full = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    full_buf = BytesIO()
    full.save(full_buf, format="WEBP", quality=80, method=4)

    # Thumb: max 200x200, aspect preserved, no upscale.
    scale = min(200 / w, 200 / h, 1.0)
    thumb = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    thumb_buf = BytesIO()
    thumb.save(thumb_buf, format="WEBP", quality=75, method=4)

    return {"full": full_buf.getvalue(), "thumb": thumb_buf.getvalue()}


# ---------------------------------------------------------------------- #
#  Cache helpers — NEVER raise
# ---------------------------------------------------------------------- #
def cache_get(key: str) -> bytes | None:
    global CACHE_HITS
    if CACHE is None:
        return None
    try:
        val = CACHE.get(key)
    except Exception as e:
        print(f"[frontend] cache GET {key} failed (soft): {e}", flush=True)
        return None
    if val is None:
        return None
    with _COUNTER_LOCK:
        CACHE_HITS += 1
    return val


def cache_set(key: str, value: bytes) -> None:
    if CACHE is None:
        return
    try:
        CACHE.set(key, value, ex=CACHE_TTL_SECONDS)
    except Exception as e:
        print(f"[frontend] cache SET {key} failed (soft): {e}", flush=True)


def cache_del(key: str) -> None:
    if CACHE is None:
        return
    try:
        CACHE.delete(key)
    except Exception as e:
        print(f"[frontend] cache DEL {key} failed (soft): {e}", flush=True)


def bump_miss() -> None:
    global CACHE_MISSES
    with _COUNTER_LOCK:
        CACHE_MISSES += 1


# ---------------------------------------------------------------------- #
#  HTTP helpers
# ---------------------------------------------------------------------- #
def http_post_json(url: str, payload: dict, timeout: float = 5.0) -> tuple[int, bytes]:
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", "Connection": "close"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 0, b""


def http_post_bytes(url: str, data: bytes, headers: dict, timeout: float = 10.0) -> tuple[int, bytes]:
    h = dict(headers)
    h["Connection"] = "close"
    req = urllib.request.Request(url, data=data, method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 0, b""


def http_get_bytes(url: str, timeout: float = 5.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method="GET", headers={"Connection": "close"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception:
        return 0, b""


def http_get_json(url: str, timeout: float = 5.0) -> tuple[int, dict | None]:
    status, body = http_get_bytes(url, timeout=timeout)
    if status != 200:
        return status, None
    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, None


def http_delete(url: str, timeout: float = 5.0) -> int:
    req = urllib.request.Request(url, method="DELETE", headers={"Connection": "close"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


# ---------------------------------------------------------------------- #
#  Core operations
# ---------------------------------------------------------------------- #
def upload_photo(photo_bytes: bytes) -> str:
    """Resize to full+thumb WebP, write both to every store, register both sizes."""
    photo_id = uuid.uuid4().hex

    # 1. Process: one decode, two encodes.
    webps = process_upload(photo_bytes)

    # 2. Write both sizes to every store. Store IDs are "{photo_id}:{size}".
    replicas_by_size: dict[str, list[dict]] = {s: [] for s in SIZES}
    for size in SIZES:
        store_photo_id = f"{photo_id}:{size}"
        for store in STORES:
            status, _ = http_post_bytes(
                f"{store['base_url']}/photos", webps[size],
                headers={"Content-Type": "image/webp", "X-Photo-Id": store_photo_id},
                timeout=10.0,
            )
            if status != 201:
                # Rollback everything we wrote so far.
                for s in SIZES:
                    for r in replicas_by_size[s]:
                        http_delete(r["url"])
                raise RuntimeError(f"store {store['store_id']} returned {status}")
            replicas_by_size[size].append({
                "store_id": store["store_id"],
                "url":      f"{store['base_url']}/photos/{store_photo_id}",
            })

    # 3. Register both sizes in the directory (two rows: {id}:full, {id}:thumb).
    for size in SIZES:
        status, _ = http_post_json(f"{DIRECTORY_URL}/directory/photos", {
            "photo_id": f"{photo_id}:{size}",
            "replicas": replicas_by_size[size],
        })
        if status != 201:
            for s in SIZES:
                for r in replicas_by_size[s]:
                    http_delete(r["url"])
            raise RuntimeError(f"directory register failed for size={size}: {status}")

    return photo_id


def read_photo(photo_id: str, size: str) -> bytes | None:
    """Cache -> directory -> first live replica. size is 'full' or 'thumb'."""
    store_photo_id = f"{photo_id}:{size}"
    cache_key = f"photo:{photo_id}:{size}"

    # 1. Cache first.
    cached = cache_get(cache_key)
    if cached is not None:
        return cached
    bump_miss()

    # 2. Directory lookup for this size.
    status, data = http_get_json(f"{DIRECTORY_URL}/directory/photos/{store_photo_id}")
    if status == 404 or data is None:
        return None
    if status != 200:
        raise RuntimeError(f"directory lookup failed: {status}")

    # 3. Try each replica in order.
    for r in data.get("replicas", []):
        code, body = http_get_bytes(r["url"])
        if code == 200:
            cache_set(cache_key, body)
            print(f"[frontend] read served by {r['store_id']} ({size}) "
                  f"for id={photo_id}", flush=True)
            return body
        print(f"[frontend] replica {r['store_id']} ({size}) failed ({code}), trying next",
              flush=True)
    return None


def delete_photo(photo_id: str) -> bool:
    """Delete both sizes from every store and the directory; invalidate cache."""
    any_found = False

    for size in SIZES:
        store_photo_id = f"{photo_id}:{size}"
        status, data = http_get_json(f"{DIRECTORY_URL}/directory/photos/{store_photo_id}")
        if status == 404 or data is None:
            continue       # this size was never registered — skip
        if status != 200:
            raise RuntimeError(f"directory lookup failed for {store_photo_id}: {status}")

        any_found = True

        # Delete from each store.
        for r in data.get("replicas", []):
            code = http_delete(r["url"])
            if code not in (200, 204, 404, 0):
                print(f"[frontend] delete {size} from {r['store_id']} returned {code}",
                      flush=True)

        # Mark deleted in directory.
        code = http_delete(f"{DIRECTORY_URL}/directory/photos/{store_photo_id}")
        if code not in (200, 204):
            print(f"[frontend] directory delete {size} returned {code}", flush=True)

    if any_found:
        cache_del(f"photo:{photo_id}:full")
        cache_del(f"photo:{photo_id}:thumb")
    return any_found


# ---------------------------------------------------------------------- #
#  HTTP handler
# ---------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body=b"", content_type=None):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)
        if self.headers.get("Connection", "").lower() == "close":
            self.close_connection = True

    def _read_body(self):
        length = self.headers.get("Content-Length")
        if length is None:
            return None
        try:
            n = int(length)
        except ValueError:
            return None
        if n < 0:
            return None
        data = self.rfile.read(n)
        return data if len(data) == n else None

    def _log(self, status, started, extra=""):
        ms = (time.monotonic() - started) * 1000.0
        print(f"{self.command:6s} {self.path:40s} -> {status} {ms:7.2f} ms {extra}",
              flush=True)

    # ------------------------------------------------------------------ #
    def do_POST(self):
        started = time.monotonic()
        path = urlparse(self.path).path
        if path != "/photos":
            self._send(404, b"Not Found", "text/plain"); self._log(404, started); return
        body = self._read_body()
        if body is None:
            self._send(411, b"Content-Length required", "text/plain"); self._log(411, started); return
        if not body:
            self._send(400, b"empty body", "text/plain"); self._log(400, started); return
        try:
            photo_id = upload_photo(body)
        except Exception as e:
            self._send(500, f"upload failed: {e}".encode(), "text/plain")
            self._log(500, started, extra=str(e)); return
        self._send(201, json.dumps({"id": photo_id}).encode(), "application/json")
        self._log(201, started, extra=f"id={photo_id} bytes_in={len(body)}")

    # ------------------------------------------------------------------ #
    def do_GET(self):
        started = time.monotonic()
        parsed = urlparse(self.path)

        if parsed.path == "/healthz":
            try:
                s, _ = http_get_json(f"{DIRECTORY_URL}/directory/photos/__health__")
                if s not in (200, 404):
                    raise RuntimeError(f"directory {s}")
                if STORES:
                    any_store_ok = False
                    for st in STORES:
                        s2, _ = http_get_bytes(f"{st['base_url']}/healthz")
                        if s2 == 200:
                            any_store_ok = True
                            break
                    if not any_store_ok:
                        raise RuntimeError("no store healthy")
            except Exception as e:
                self._send(503, f"unhealthy: {e}".encode(), "text/plain")
                self._log(503, started); return
            self._send(200, b"OK", "text/plain")
            self._log(200, started); return

        if parsed.path == "/metrics":
            with _COUNTER_LOCK:
                hits, misses = CACHE_HITS, CACHE_MISSES
            total = hits + misses
            hit_ratio = (hits / total) if total else 0.0
            # Probe the cache so `available` is accurate even after a kill.
            available = 0
            if CACHE is not None:
                try:
                    CACHE.ping()
                    available = 1
                except Exception:
                    available = 0
            body = (
                "# HELP haystack_cache_hits_total Successful cache lookups.\n"
                "# TYPE haystack_cache_hits_total counter\n"
                f"haystack_cache_hits_total {hits}\n"
                "# HELP haystack_cache_misses_total Cache misses.\n"
                "# TYPE haystack_cache_misses_total counter\n"
                f"haystack_cache_misses_total {misses}\n"
                "# HELP haystack_cache_hit_ratio Fraction of lookups that hit.\n"
                "# TYPE haystack_cache_hit_ratio gauge\n"
                f"haystack_cache_hit_ratio {hit_ratio:.4f}\n"
                "# HELP haystack_cache_available 1 if Redis is reachable, 0 otherwise.\n"
                "# TYPE haystack_cache_available gauge\n"
                f"haystack_cache_available {available}\n"
            ).encode()
            self._send(200, body, "text/plain; version=0.0.4")
            self._log(200, started); return

        if parsed.path.startswith("/photos/"):
            photo_id = parsed.path[len("/photos/"):]
            if not photo_id:
                self._send(404, b"Not Found", "text/plain"); self._log(404, started); return
            qs = parse_qs(parsed.query)
            size = (qs.get("size") or ["full"])[0]
            if size not in SIZES:
                self._send(400, b"size must be full or thumb", "text/plain")
                self._log(400, started); return
            try:
                data = read_photo(photo_id, size)
            except Exception as e:
                self._send(500, f"read failed: {e}".encode(), "text/plain")
                self._log(500, started, extra=str(e)); return
            if data is None:
                self._send(404, b"Not Found", "text/plain")
                self._log(404, started, extra=f"id={photo_id} size={size}"); return
            self._send(200, data, DEFAULT_CONTENT_TYPE)
            self._log(200, started,
                      extra=f"id={photo_id} size={size} bytes={len(data)}")
            return

        self._send(404, b"Not Found", "text/plain")
        self._log(404, started)

    # ------------------------------------------------------------------ #
    def do_DELETE(self):
        started = time.monotonic()
        path = urlparse(self.path).path
        if not path.startswith("/photos/"):
            self._send(404, b"Not Found", "text/plain"); self._log(404, started); return
        photo_id = path[len("/photos/"):]
        if not photo_id:
            self._send(404, b"Not Found", "text/plain"); self._log(404, started); return
        try:
            ok = delete_photo(photo_id)
        except Exception as e:
            self._send(500, f"delete failed: {e}".encode(), "text/plain")
            self._log(500, started, extra=str(e)); return
        if not ok:
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started, extra=f"id={photo_id}"); return
        self._send(204)
        self._log(204, started, extra=f"id={photo_id}")


# ---------------------------------------------------------------------- #
#  Entrypoint
# ---------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("FRONTEND_PORT", "8080")))
    ap.add_argument("--directory", default=os.environ.get("DIRECTORY_URL", "http://localhost:8002"))
    ap.add_argument("--stores", default=os.environ.get(
        "STORES", "store1@http://localhost:8001,store2@http://localhost:8003"))
    ap.add_argument("--redis", default=os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    args = ap.parse_args()

    global DIRECTORY_URL, STORES, CACHE
    DIRECTORY_URL = args.directory
    STORES = []
    for spec in args.stores.split(","):
        sid, url = spec.split("@", 1)
        STORES.append({"store_id": sid.strip(), "base_url": url.strip()})

    try:
        import redis as _redis
        CACHE = _redis.Redis.from_url(args.redis, socket_connect_timeout=2,
                                       socket_timeout=2, decode_responses=False)
        CACHE.ping()
        print(f"[frontend] redis={args.redis} (connected)", flush=True)
    except Exception as e:
        print(f"[frontend] redis unavailable ({e}); running without cache", flush=True)
        CACHE = None

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[frontend] listening on http://{args.host}:{args.port}", flush=True)
    print(f"[frontend] directory={DIRECTORY_URL}", flush=True)
    print(f"[frontend] stores={[s['store_id'] for s in STORES]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()