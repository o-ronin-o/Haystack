"""
Haystack Directory HTTP API — Stage 3.

The directory is a small Postgres-backed metadata service. It knows:
  - which photos exist
  - which stores have them (as a list of replica URLs — one for now, two in Stage 5)
  - whether they're deleted

Endpoints:
  POST   /directory/photos         body {"photo_id":"...","replicas":[{"store_id":"..","url":".."}]}
                                   -> 201 {"ok": true}
  GET    /directory/photos/{id}    -> 200 {"photo_id":..,"replicas":[...]} or 404
  DELETE /directory/photos/{id}    -> 204 or 404
  GET    /healthz                  -> 200 if we can query Postgres
"""

import argparse
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import psycopg2
import psycopg2.pool

# Global connection pool (set at startup).
POOL: psycopg2.pool.SimpleConnectionPool | None = None


def get_conn():
    """Grab a connection from the pool. Caller must put_conn it back."""
    return POOL.getconn()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # ------------------------------------------------------------------ #
    #  Helpers
    # ------------------------------------------------------------------ #
    def _send(self, status, body=b"", content_type=None):
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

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

    def _log(self, status, started):
        ms = (time.monotonic() - started) * 1000.0
        print(f"{self.command:6s} {self.path:40s} -> {status} {ms:7.2f} ms", flush=True)

    # ------------------------------------------------------------------ #
    #  POST /directory/photos  — register a photo after the store wrote it
    # ------------------------------------------------------------------ #
    def do_POST(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if path != "/directory/photos":
            self._send(404, b"Not Found", "text/plain"); self._log(404, started); return

        raw = self._read_body()
        if raw is None:
            self._send(411, b"Content-Length required", "text/plain"); self._log(411, started); return

        try:
            payload = json.loads(raw)
            photo_id = payload["photo_id"]
            replicas = payload["replicas"]     # list of {"store_id","url"}
            assert isinstance(photo_id, str) and photo_id
            assert isinstance(replicas, list) and replicas
        except Exception as e:
            self._send(400, f"bad request: {e}".encode(), "text/plain")
            self._log(400, started); return

        conn = get_conn()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO photos (photo_id, replicas)
                    VALUES (%s, %s::jsonb)
                    ON CONFLICT (photo_id) DO UPDATE
                       SET replicas = EXCLUDED.replicas,
                           deleted  = false
                    """,
                    (photo_id, json.dumps(replicas)),
                )
        except Exception as e:
            self._send(500, f"db error: {e}".encode(), "text/plain")
            self._log(500, started); return
        finally:
            POOL.putconn(conn)

        self._send(201, b'{"ok":true}', "application/json")
        self._log(201, started)

    # ------------------------------------------------------------------ #
    #  GET /directory/photos/{id}   |   GET /healthz
    # ------------------------------------------------------------------ #
    def do_GET(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if path == "/healthz":
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            except Exception:
                self._send(503, b"db unreachable", "text/plain")
                self._log(503, started); return
            finally:
                POOL.putconn(conn)
            self._send(200, b"OK", "text/plain")
            self._log(200, started); return

        if path.startswith("/directory/photos/"):
            photo_id = path[len("/directory/photos/"):]
            conn = get_conn()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT photo_id, replicas, deleted FROM photos WHERE photo_id=%s",
                        (photo_id,),
                    )
                    row = cur.fetchone()
            finally:
                POOL.putconn(conn)

            if row is None or row[2]:       # not found, or deleted
                self._send(404, b"Not Found", "text/plain")
                self._log(404, started); return

            body = json.dumps({"photo_id": row[0], "replicas": row[1]}).encode()
            self._send(200, body, "application/json")
            self._log(200, started); return

        self._send(404, b"Not Found", "text/plain")
        self._log(404, started)

    # ------------------------------------------------------------------ #
    #  DELETE /directory/photos/{id}
    # ------------------------------------------------------------------ #
    def do_DELETE(self):
        started = time.monotonic()
        path = urlparse(self.path).path

        if not path.startswith("/directory/photos/"):
            self._send(404, b"Not Found", "text/plain"); self._log(404, started); return

        photo_id = path[len("/directory/photos/"):]
        conn = get_conn()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE photos SET deleted = true WHERE photo_id = %s AND deleted = false",
                    (photo_id,),
                )
                affected = cur.rowcount
        finally:
            POOL.putconn(conn)

        if affected == 0:
            self._send(404, b"Not Found", "text/plain")
            self._log(404, started); return
        self._send(204)
        self._log(204, started)


# ---------------------------------------------------------------------- #
#  Entrypoint
# ---------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DIRECTORY_PORT", "8002")))
    ap.add_argument("--dsn", default=os.environ.get(
        "DIRECTORY_DSN",
        "host=localhost port=5432 dbname=haystack user=haystack password=haystack",
    ))
    args = ap.parse_args()

    global POOL
    POOL = psycopg2.pool.SimpleConnectionPool(minconn=1, maxconn=10, dsn=args.dsn)
    # Fail-fast: try a connection now so we don't start "healthy" but broken.
    c = POOL.getconn()
    with c.cursor() as cur:
        cur.execute("SELECT 1")
        cur.fetchone()
    POOL.putconn(c)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[directory] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()