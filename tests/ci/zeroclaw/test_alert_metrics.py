from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"))
import alert_intake
import alert_metrics


class AlertMetricsTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"AUTOMATION_STATE_DIR": tmp}))
        self.native = Path(tmp) / "native.db"
        self.enterContext(patch.object(alert_intake, "STORE", self.native.as_uri() + "?mode=ro"))
        self.enterContext(patch.object(alert_metrics.time, "time", return_value=2000))
        with closing(sqlite3.connect(self.native)) as db, db:
            db.execute("CREATE TABLE sop_runs(terminal INTEGER,json TEXT)")
        with closing(alert_intake.database()) as db, db:
            db.execute(alert_intake.SCHEMA)

    def test_age_ignores_claimed_deliveries_terminal_runs_and_other_sops(self):
        self.assertEqual(alert_metrics.ages(), (0, 0))
        with closing(alert_intake.database()) as db, db:
            for i, status, received in [(1,"claimed",0),(2,"pending",950),(3,"pending",1000)]:
                db.execute("INSERT INTO deliveries(incident,phase,payload,critical,received,status) VALUES(?,?,?,?,?,?)",
                           (str(i),"firing","{}",0,received,status))
        with closing(sqlite3.connect(self.native)) as db, db:
            for terminal, name, started in [(1,"alertmanager",1),(0,"other",2),(0,"alertmanager",730),(0,"alertmanager",800)]:
                run = {"sop_name":name, "started_at":datetime.fromtimestamp(started, timezone.utc).isoformat()}
                db.execute("INSERT INTO sop_runs VALUES(?,?)",(terminal,json.dumps({"run":run})))
        self.assertEqual(alert_metrics.ages(), (1050, 1270))

    def test_missing_database_fails_scrape(self):
        self.native.unlink()
        server = alert_metrics.ThreadingHTTPServer(("127.0.0.1", 0), alert_metrics.Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request("GET", "/metrics")
            self.assertEqual(conn.getresponse().status, 503)
            conn.close()
            self.assertFalse(self.native.exists())
        finally:
            server.shutdown()
            server.server_close()
            t.join()
