import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"))
import echo_watch as pilot
import state


class ShadowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"AUTOMATION_STATE_DIR": directory.name})
        env.start()
        self.addCleanup(env.stop)
        state.initialize()
        self.good = dict(desired=2, ready=2, updated=2, available=2, revision=3, generation=4,
                         observedGeneration=4, progressDeadlineSeconds=600, progressDeadlineAt=700)
        self.review = patch.object(pilot.session, "turn", return_value={"response": "needs_action", "messages": [
            {"role": "tool", "tool_name": "memini_echo_pilot__memory_briefing"},
            {"role": "tool", "tool_name": "echo_reader__echo_status", "content": json.dumps({**self.good,
                "workload": "echo", "namespace": "network", "available": 1})}]})
        self.sol = self.review.start()
        self.addCleanup(self.review.stop)

    def poll(self, at, **changes):
        with patch.object(pilot, "sample", return_value={**self.good, **changes}), patch.object(pilot.time, "time", return_value=at):
            pilot.tick()
        return state.read(pilot.NAME)

    def outage(self, at):
        with patch.object(pilot, "sample", side_effect=TimeoutError), patch.object(pilot.time, "time", return_value=at):
            pilot.tick()
        return state.read(pilot.NAME)

    def test_rollout_recovers_before_deadline_quietly(self):
        self.poll(100)
        self.assertEqual(self.poll(160, revision=4, available=1)["open"]["outcome"], "watch")
        closed = self.poll(220, revision=4)
        self.assertNotIn("open", closed)
        self.assertEqual(closed["history"][0]["outcome"], "recovered")
        self.sol.assert_not_called()

    def test_stalled_rollout_keeps_deadline_across_restart_and_one_review(self):
        self.poll(100)
        self.poll(160, revision=4, available=1)
        state.initialize()
        self.assertEqual(self.poll(700, revision=4, available=1)["open"]["outcome"], "needs_action")
        self.assertEqual(self.poll(800, revision=4, available=1)["open"]["proposed_handoff_at"], 700)
        self.sol.assert_called_once()

    def test_native_clock_extends_after_progress_and_evidence_is_required(self):
        self.poll(100)
        self.poll(160, revision=4, available=1, progressDeadlineAt=745)
        self.assertEqual(self.poll(700, revision=4, available=1, progressDeadlineAt=745)["open"]["outcome"], "watch")
        self.assertEqual(self.poll(750, revision=4, available=1, progressDeadlineAt=810)["open"]["outcome"], "watch")
        review = self.poll(810, revision=4, available=1, progressDeadlineAt=810)["open"]["review"]
        self.assertEqual((review["status"], review["evidence"]["available"]), ("completed", 1))

    def test_text_without_tool_evidence_stays_unconfirmed(self):
        self.sol.return_value = {"response": "needs_action", "messages": []}
        self.poll(100)
        review = self.poll(160, ready=0)["open"]["review"]
        self.assertEqual(review["status"], "unconfirmed")

    def test_outage_waits_for_fresh_evidence_after_once_only_handoff(self):
        self.poll(100)
        self.assertEqual(self.outage(160)["open"]["outcome"], "insufficient_evidence")
        self.assertIsNone(self.outage(700)["open"]["proposed_handoff_at"])
        self.assertEqual(self.outage(760)["open"]["proposed_handoff_at"], 760)
        self.outage(820)
        self.assertNotIn("open", self.poll(880))
        self.sol.assert_called_once()

    def test_unrelated_readiness_loss_gets_no_rollout_grace(self):
        self.poll(100)
        record = self.poll(160, ready=0, available=0)
        self.assertEqual(record["open"]["outcome"], "needs_action")
        self.sol.assert_called_once()

    def test_resumed_failed_review_never_spends_again(self):
        self.sol.side_effect = TimeoutError
        self.poll(100)
        self.poll(160, ready=0)
        state.initialize()
        self.assertEqual(self.poll(220, ready=0)["open"]["review"]["status"], "unconfirmed")
        self.sol.assert_called_once()
