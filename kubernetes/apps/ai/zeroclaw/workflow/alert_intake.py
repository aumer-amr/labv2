"""Authenticated Alertmanager intake and durable handoff to the native alert SOP."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
import threading
import time
from uuid import uuid4

from monitor import http
import state

HOOK = "http://127.0.0.1:42617/sop/alertmanager"
STORE = "file:/native-sop/runs.db?mode=ro"
LABELS = ("alertname", "severity", "cluster", "namespace", "job", "service", "pod", "container",
          "node", "instance", "deployment", "persistentvolumeclaim")
SCHEMA = """CREATE TABLE IF NOT EXISTS deliveries (
    incident TEXT NOT NULL, phase TEXT NOT NULL, payload TEXT NOT NULL, critical INTEGER NOT NULL,
    received INTEGER NOT NULL, retry_at INTEGER NOT NULL DEFAULT 0, attempt TEXT, run_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY (incident, phase))"""


class IncompleteGroup(ValueError):
    """The sender must retain this group for redelivery."""


def database():
    return sqlite3.connect(state.root() / "alert-intake.db", timeout=5)


def project(alert):
    phase, fingerprint, started = alert["status"], alert["fingerprint"], alert["startsAt"]
    if phase not in ("firing", "resolved") or not re.fullmatch(r"[a-fA-F0-9]{16}", fingerprint):
        raise ValueError("Invalid alert identity")
    stamp = datetime.fromisoformat(started.replace("Z", "+00:00"))
    if stamp.tzinfo is None or len(started) > 40:
        raise ValueError("Invalid alert time")
    labels = {key: alert["labels"][key] for key in LABELS if key in alert["labels"]}
    if not labels.get("alertname") or any(not isinstance(v, str) or len(v) > 512 or not v.isprintable()
                                          for v in labels.values() if v != ""):
        raise ValueError("Invalid alert labels")
    identity = fingerprint.lower() + "/" + stamp.astimezone(timezone.utc).isoformat()
    key = hashlib.sha256(identity.encode()).hexdigest()
    data = {"status": phase, "labels": labels, "fingerprint": fingerprint, "startsAt": started}
    return key, phase, data


def enqueue(body):
    alerts = body["alerts"]
    if not isinstance(alerts, list) or not alerts:
        raise ValueError("Invalid alert group")
    if len(alerts) > 2048 or body.get("truncatedAlerts", 0):
        raise IncompleteGroup("Incomplete alert group")
    rows = [project(a) for a in alerts]
    now = int(time.time())
    with closing(database()) as db, db:
        for key, phase, data in rows:
            # A late firing delivery cannot reopen an already resolved occurrence.
            if phase == "firing" and db.execute("SELECT 1 FROM deliveries WHERE incident=? AND phase='resolved'", (key,)).fetchone():
                continue
            db.execute("INSERT OR IGNORE INTO deliveries(incident,phase,payload,critical,received) VALUES(?,?,?,?,?)",
                       (key, phase, json.dumps(data), int(data["labels"].get("severity") == "critical"), now))
            if phase == "resolved":
                # Preserve an uncertain dispatch until its run receipt is reconciled.
                db.execute("UPDATE deliveries SET status='superseded' WHERE incident=? AND phase='firing' "
                           "AND status='pending' AND attempt IS NULL", (key,))
        db.execute("DELETE FROM deliveries WHERE status IN ('claimed','superseded') AND received < ? "
                   "AND incident NOT IN (SELECT incident FROM deliveries WHERE status='pending')", (now-90*86400,))


def native_receipt(marker):
    # Read only the ID. The native store is mounted read-only and its other contents stay private.
    with closing(sqlite3.connect(STORE, uri=True, timeout=3)) as db:
        row = db.execute("""SELECT run_id FROM sop_runs WHERE json_extract(json,'$.run.sop_name')='alertmanager'
            AND json_extract(json,'$.run.trigger_event.topic')='/sop/alertmanager'
            AND CASE WHEN json_valid(json_extract(json,'$.run.trigger_event.payload')) THEN
                json_extract(json_extract(json,'$.run.trigger_event.payload'),'$.intake_id') END = ? LIMIT 1""",
                         (marker,)).fetchone()
        return row[0] if row else None


def dispatch(payload, attempt):
    token = os.environ["ALERT_HOOK_TOKEN"]
    return http(HOOK, payload, headers={"X-Webhook-Secret": "Bearer " + token, "X-Idempotency-Key": attempt}, timeout=15)


def drain_one():
    with state.lock("alert-dispatch"), closing(database()) as db:
        now = int(time.time())
        row = db.execute("""SELECT incident,phase,payload,attempt FROM deliveries WHERE status='pending' AND retry_at<=?
            ORDER BY critical DESC,received,rowid LIMIT 1""", (now,)).fetchone()
        if not row:
            return False
        key, phase, payload, attempt = row
        marker = key + "-" + phase
        run_id = native_receipt(marker)
        if not run_id:
            # Commit intent before I/O. Ambiguous responses reuse the same native idempotency key.
            with db:
                attempt = attempt or uuid4().hex
                changed = db.execute("UPDATE deliveries SET attempt=?, retry_at=? WHERE incident=? AND phase=? "
                                     "AND status='pending'", (attempt, now+60, key, phase)).rowcount
            if not changed:
                return True
            response = dispatch({"intake_id": marker, "status": phase, "alerts": [json.loads(payload)]}, attempt)
            results = [r for r in response.get("results", []) if r.get("sop") == "alertmanager"]
            if len(results) == 1 and results[0].get("status") in ("skipped", "deferred"):
                with db:
                    db.execute("""UPDATE deliveries SET attempt=NULL, status=CASE WHEN phase='firing'
                        AND EXISTS(SELECT 1 FROM deliveries WHERE incident=? AND phase='resolved')
                        THEN 'superseded' ELSE 'pending' END WHERE incident=? AND phase=?""", (key, key, phase))
                return False
            if len(results) == 1 and results[0].get("status") == "started":
                run_id = results[0].get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"run-[a-zA-Z0-9-]{1,100}", run_id):
            return False
        with db:
            db.execute("UPDATE deliveries SET run_id=?,status='claimed' WHERE incident=? AND phase=?", (run_id, key, phase))
        return True


def worker():
    while True:
        try:
            if drain_one():
                continue
        except Exception as error:
            print("Alert intake dispatch pending: " + type(error).__name__, flush=True)
        time.sleep(5)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/sop/alertmanager":
            self.send_error(404)
            return
        expected = ("Bearer " + os.environ["ALERT_HOOK_TOKEN"]).encode()
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
            self.send_error(401)
            return
        try:
            self.connection.settimeout(8)
            size = int(self.headers.get("Content-Length", "0"))
            if size > 1024 * 1024:
                raise IncompleteGroup("Alert group exceeds intake limit")
            if size <= 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError("Invalid envelope")
            enqueue(json.loads(self.rfile.read(size)))
        except (IncompleteGroup, sqlite3.Error, OSError):
            self.send_error(503)
            return
        except (TypeError, KeyError, ValueError, AttributeError):
            self.send_error(400)
            return
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()


def start():
    if not os.environ["ALERT_HOOK_TOKEN"]:
        raise ValueError("Alert intake requires authentication")
    with closing(database()) as db, db:
        db.execute(SCHEMA)
    listener = ThreadingHTTPServer(("0.0.0.0", 42619), Handler)
    threading.Thread(target=listener.serve_forever, daemon=True).start()
    threading.Thread(target=worker, daemon=True).start()
