from contextlib import closing
from http.client import HTTPConnection
import threading
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"))
import alert_intake as intake


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"AUTOMATION_STATE_DIR": tmp.name}))
        self.native = Path(tmp.name) / "native.db"
        self.enterContext(patch.object(intake, "STORE", self.native.as_uri() + "?mode=ro"))
        with closing(sqlite3.connect(self.native)) as db, db:
            db.execute("CREATE TABLE sop_runs(run_id TEXT, json TEXT)")
        with closing(intake.database()) as db, db:
            db.execute(intake.SCHEMA)
        self.alert = {"status": "firing", "fingerprint": "abcdef0123456789", "startsAt": "2026-12-10T12:15:00Z",
                      "labels": {"severity": "critical", "alertname": "Drill", "private": "omit-me"},
                      "annotations": {"description": "omit-me"}}

    def send(self, *alerts):
        intake.enqueue({"alerts": list(alerts)})

    def rows(self):
        with closing(intake.database()) as db, db:
            return db.execute("SELECT phase,status,run_id,payload FROM deliveries ORDER BY rowid").fetchall()

    def test_duplicates_resolution_and_late_firing(self):
        self.send(self.alert, self.alert)
        self.send(self.alert | {"status": "resolved"})
        self.send(self.alert)
        self.assertEqual([(p,s) for p,s,_,_ in self.rows()], [("firing","superseded"),("resolved","pending")])
        self.assertNotIn("omit-me", str(self.rows()))

    def test_listener_authenticates_then_commits_before_acknowledgement(self):
        with patch.dict(os.environ, {"ALERT_HOOK_TOKEN": "fixture"}):
            server = intake.ThreadingHTTPServer(("127.0.0.1", 0), intake.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for token, status in (("bad", 401), ("fixture", 202), ("fixture", 202)):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    conn.request("POST", "/sop/alertmanager", json.dumps({"alerts": [self.alert]}),
                                 {"Authorization": "Bearer " + token})
                    self.assertEqual(conn.getresponse().status, status)
                    conn.close()
                    self.assertEqual(len(self.rows()), int(status == 202))
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                conn.request("POST", "/sop/alertmanager", json.dumps({"alerts": [self.alert], "truncatedAlerts": 3}),
                             {"Authorization": "Bearer fixture"})
                self.assertEqual(conn.getresponse().status, 503)
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_group_is_atomic(self):
        with self.assertRaises(ValueError):
            self.send(self.alert, self.alert | {"fingerprint":"bad"})
        self.assertEqual(self.rows(), [])

    def test_busy_retries_with_a_new_key_then_claims(self):
        self.send(self.alert)
        replies = [{"results":[{"sop":"alertmanager","status":"skipped"}]},
                   {"results":[{"sop":"alertmanager","status":"started","run_id":"run-2"}]}]
        with patch.object(intake, "dispatch", side_effect=replies) as call:
            self.assertFalse(intake.drain_one())
            self.assertEqual(self.rows()[0][1],"pending")
            with closing(intake.database()) as db, db:
                db.execute("UPDATE deliveries SET retry_at=0")
            self.assertTrue(intake.drain_one())
            self.assertNotEqual(call.call_args_list[0].args[1], call.call_args_list[1].args[1])
            self.assertEqual(self.rows()[0][1:3], ("claimed","run-2"))
            self.assertFalse(intake.drain_one())

    def test_restart_after_native_acceptance_recovers_exact_run(self):
        def accept_then_disconnect(payload, attempt):
            run = {"sop_name":"alertmanager","trigger_event":{"topic":"/sop/alertmanager",
                                                             "payload":json.dumps(payload)}}
            with closing(sqlite3.connect(self.native)) as db, db:
                db.execute("INSERT INTO sop_runs VALUES (?,?)", ("run-123", json.dumps({"run":run})))
            raise TimeoutError
        self.send(self.alert)
        with patch.object(intake, "dispatch", side_effect=accept_then_disconnect) as call:
            with self.assertRaises(TimeoutError):
                intake.drain_one()
            with closing(intake.database()) as db, db:
                db.execute("UPDATE deliveries SET retry_at=0")
            self.assertTrue(intake.drain_one())
            self.assertEqual(self.rows()[0][1:3], ("claimed","run-123"))
            call.assert_called_once()
