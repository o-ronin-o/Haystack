"""
Haystack Store HTTP API — Stage 3 (pure store, no directory knowledge).

The store's only job: write/read/delete bytes in its local volume.
The front end owns all orchestration (directory, cache, replication).

Endpoints:
  POST   /photos                body = image bytes
                                header X-Photo-Id (optional) lets the caller
                                choose the id (front end uses this so replicas agree)
                                -> 201 {"id": "..."}
  GET    /photos/{id}           -> 200 image/* or 404
  DELETE /photos/{id}           -> 204 or 404
  GET    /healthz               -> 200 "OK"
  GET    /metrics               -> placeholder until Stage 8
"""

import argparse
import json
import os
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from haystack_store import HaystackStore

STORE: HaystackStore | None = None
DEFAULT_CONTENT_TYPE = "image/png"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------------ #
    #  Helpers
    # ------------------------------------------------------------------ #
    def _send(self, status: int, body: bytes = b"", content_type: str | None = None,
              extra_headers: dict | None = None):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self) -> bytes | None:
        length_hdr = self.headers.get("Content-Length")
        if length_hdr is None:
            return None
        try:
            length = int(length_hdr)
        except ValueError:
            return None
        if length < 0:
            return None
        data = self.rfile.read(length)
        return data if len(data) == length else None

    def _log(self, status: int, started: float, extra: str = ""):
        ms = (time.monotonic() - started) * 1000.0
        print(f"{self.command:6s} {self.path:30s} -> {status}  {ms:7.2f} ms {extra}",
              flush=True)

    # ------------------------------------------------------------------ #
    #  POST /photos
    # ------------------------------------------------------------------ #
    def do_POST(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if path != "/photos":
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started)
            return

        body = self._read_body()
        if body is None:
            self._send(411, b"Content-Length required", "text/plain")
            self._log(411, started)
            return
        if len(body) == 0:
            self._send(400, b"empty body", "text/plain")
            self._log(400, started)
            return

        # X-Photo-Id: caller-chosen id (front end sets it so replicas share the id).
        # Falls back to a server-generated UUID when absent.
        supplied_id = self.headers.get("X-Photo-Id")
        photo_id = supplied_id.strip() if supplied_id else uuid.uuid4().hex
        if not photo_id:
            self._send(400, b"empty X-Photo-Id", "text/plain")
            self._log(400, started)
            return

        try:
            STORE.write(photo_id, body)
        except Exception as e:
            self._send(500, f"store write failed: {e}".encode(), "text/plain")
            self._log(500, started, extra=str(e))
            return

        resp = json.dumps({"id": photo_id}).encode()
        self._send(201, resp, "application/json")
        self._log(201, started, extra=f"id={photo_id} bytes={len(body)}")

    # ------------------------------------------------------------------ #
    #  GET /photos/{id}  |  GET /healthz  |  GET /metrics
    # ------------------------------------------------------------------ #
    def do_GET(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if path == "/healthz":
            try:
                STORE.index.get("__probe__", None)
            except Exception:
                self._send(503, b"unhealthy", "text/plain")
                self._log(503, started)
                return
            self._send(200, b"OK", "text/plain")
            self._log(200, started)
            return

        if path == "/metrics":
            body = b"# haystack placeholder metrics\n"
            self._send(200, body, "text/plain; version=0.0.4")
            self._log(200, started)
            return

        if path.startswith("/photos/"):
            photo_id = path[len("/photos/"):]
            if not photo_id:
                self._send(404, b"Not Found", "text/plain")
                self._log(404, started)
                return
            try:
                data = STORE.read(photo_id)
            except Exception as e:
                self._send(500, f"store read failed: {e}".encode(), "text/plain")
                self._log(500, started, extra=str(e))
                return
            if data is None:
                self._send(404, b"Not Found", "text/plain")
                self._log(404, started, extra=f"id={photo_id}")
                return
            self._send(200, data, DEFAULT_CONTENT_TYPE)
            self._log(200, started, extra=f"id={photo_id} bytes={len(data)}")
            return

        self._send(404, b"Not Found", "text/plain")
        self._log(404, started)

    # ------------------------------------------------------------------ #
    #  DELETE /photos/{id}
    # ------------------------------------------------------------------ #
    def do_DELETE(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if not path.startswith("/photos/"):
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started)
            return

        photo_id = path[len("/photos/"):]
        if not photo_id:
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started)
            return

        try:
            ok = STORE.delete(photo_id)
        except Exception as e:
            self._send(500, f"store delete failed: {e}".encode(), "text/plain")
            self._log(500, started, extra=str(e))
            return

        if not ok:
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started, extra=f"id={photo_id}")
            return

        self._send(204)
        self._log(204, started, extra=f"id={photo_id}")


def main():
    ap = argparse.ArgumentParser(description="Haystack Store HTTP API")
    ap.add_argument("--volume", default=os.environ.get("HAYSTACK_VOLUME", "vol0.hay"),
                    help="path to the volume file (created if missing)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("HAYSTACK_PORT", "8001")))
    args = ap.parse_args()

    os.makedirs(os.path.dirname(os.path.abspath(args.volume)), exist_ok=True)

    global STORE
    STORE = HaystackStore(args.volume)
    print(f"[store] volume={args.volume}  entries={len(STORE.index)}", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[store] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[store] shutting down", flush=True)
    finally:
        server.server_close()
        STORE.close()


if __name__ == "__main__":
    main()