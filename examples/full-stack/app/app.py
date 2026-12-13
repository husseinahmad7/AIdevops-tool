"""Acceptance application; /write is intentionally mutating for isolated load tests."""

import json
import os
from pathlib import Path
import signal
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg

stop = threading.Event()
role = os.environ.get("ROLE", "api")
heartbeat = Path("/tmp/last-committed-heartbeat")


def connection():
    return psycopg.connect(
        host=os.environ["DB_HOST"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=2,
    )


def initialize():
    for attempt in range(60):
        try:
            with connection() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS events (id bigserial PRIMARY KEY, version text NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS heartbeats (role text, pid int, at timestamptz DEFAULT now())"
                )
            return
        except psycopg.Error:
            if attempt == 59:
                raise
            time.sleep(1)


def background():
    heartbeat.unlink(missing_ok=True)
    initialize()
    with connection() as db:
        if role == "scheduler":
            if not db.execute("SELECT pg_try_advisory_lock(424242)").fetchone()[0]:
                raise RuntimeError("A scheduler is already active")
        while not stop.wait(1):
            db.execute(
                "INSERT INTO heartbeats(role,pid) VALUES(%s,%s)", (role, os.getpid())
            )
            db.commit()
            heartbeat.touch()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if role == "web":
                with urllib.request.urlopen(
                    os.environ["API_URL"] + self.path, timeout=2
                ) as response:
                    body = response.read()
            else:
                with connection() as db:
                    if self.path == "/write":
                        db.execute(
                            "INSERT INTO events(version) VALUES(%s)",
                            (os.environ.get("APP_VERSION", "v1"),),
                        )
                    count = db.execute("SELECT count(*) FROM events").fetchone()[0]
                body = json.dumps(
                    {"version": os.environ.get("APP_VERSION", "v1"), "count": count}
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            self.send_error(503)

    def log_message(self, *_):
        pass


if role in {"worker", "scheduler"}:
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    background()
else:
    if role == "api":
        initialize()
    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.environ.get("PORT", 8080))), Handler
    )
    signal.signal(
        signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start()
    )
    server.serve_forever()
    server.server_close()
