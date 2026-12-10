import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "kubernetes/apps/ai/zeroclaw/workflow"))
from paperwork import validate


class RenewalTests(unittest.TestCase):
    def test_reminder_requires_the_same_unambiguous_date_in_the_source(self):
        for evidence, day in [(None, None), ("spring", None), ("03/04/27", "2027-03-04"),
                              ("March 15, 2027", "2027-03-22"), ("March 21, 2027", "2027-03-21")]:
            decision = {"action": "remind", "date": day, "evidence": evidence}
            with self.subTest(evidence=evidence):
                self.assertEqual(validate("spring; 03/04/27; March 15, 2027", decision),
                                 {"action": "ask", "date": None})

    def test_explicit_date(self):
        self.assertEqual(validate("Renew on 2027-03-15.", {"action": "remind", "date": "2027-03-15",
                                                           "evidence": "2027-03-15"}),
                         {"action": "remind", "date": "2027-03-15"})
