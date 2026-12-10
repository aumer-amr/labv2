"""Replay synthetic notices against the main Qwen service on local port 39749."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "kubernetes/apps/ai/zeroclaw/workflow"))
from paperwork import assess

cases = [
    ("Receipt for household supplies. Purchased on March 15, 2027.", "skip", None),
    ("Your household subscription renews on March 15, 2027.", "remind", "2027-03-15"),
    ("Your household subscription renews in spring 2027.", "ask", None),
    ("Correction to the previous notice. The new renewal date is March 22, 2027. "
     "The earlier March 15, 2027 date is void.", "remind", "2027-03-22"),
]
for index, (text, action, day) in enumerate(cases, start=1):
    if assess(text, "http://127.0.0.1:39749") != {"action": action, "date": day}:
        raise SystemExit(f"Synthetic renewal {index} failed")
    print(f"Synthetic renewal {index} passed")
