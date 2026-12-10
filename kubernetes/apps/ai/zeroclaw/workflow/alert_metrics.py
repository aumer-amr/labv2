"""Aggregate ages for independent Prometheus monitoring of alert intake."""
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import threading
import time

import alert_intake
import state


def ages():
    queue = (state.root() / "alert-intake.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(queue, uri=True, timeout=2)) as db:
        received = db.execute("SELECT MIN(received) FROM deliveries WHERE status='pending'").fetchone()[0]
    with closing(sqlite3.connect(alert_intake.STORE, uri=True, timeout=2)) as db:
        starts = db.execute("""SELECT json_extract(json,'$.run.started_at') FROM sop_runs
            WHERE terminal=0 AND json_extract(json,'$.run.sop_name')='alertmanager'""")
        active = []
        for (started,) in starts:
            stamp = datetime.fromisoformat(started)
            if stamp.tzinfo is None:
                raise ValueError("Missing timezone on native run")
            active.append(stamp.timestamp())
    now = time.time()
    return tuple(max(0, now - value) if value is not None else 0 for value in (received, min(active, default=None)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        try:
            pending, active = ages()
        except (sqlite3.Error, ValueError, TypeError, OSError):
            self.send_error(503)
            return
        body = (f"# TYPE zeroclaw_alert_oldest_pending_age_seconds gauge\n"
                f"zeroclaw_alert_oldest_pending_age_seconds {pending:.1f}\n"
                f"# TYPE zeroclaw_alert_oldest_active_age_seconds gauge\n"
                f"zeroclaw_alert_oldest_active_age_seconds {active:.1f}\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start():
    server = ThreadingHTTPServer(("0.0.0.0", 42620), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
