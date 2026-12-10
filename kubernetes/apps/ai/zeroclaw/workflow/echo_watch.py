"""Read-only echo shadow pilot. Only the existing alert path publishes incidents."""

import json
import time

import session
import state
from monitor import http

INTERVAL = 60
NAME = "echo-shadow"


def sample():
    response = http("http://echo-status.ai.svc.cluster.local:8080/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "echo_status", "arguments": {}},
    }, timeout=10, headers={"Accept": "application/json, text/event-stream"})
    result = response["result"]
    if result.get("isError"):
        raise ValueError("Echo status unavailable")
    raw = json.loads(result["content"][0]["text"])
    if raw.get("namespace") != "network" or raw.get("workload") != "echo":
        raise ValueError("Unexpected workload")
    counts = {key: raw[key] for key in ("generation", "observedGeneration", "desired", "updated", "ready", "available")}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError("Invalid status")
    for key in ("revision", "progressDeadlineSeconds"):
        if type(raw.get(key)) is int and raw[key] > 0:
            counts[key] = raw[key]
    return counts


def observe(record, counts, now):
    last = record.get("last_healthy", {})
    incident = record.get("open")
    record["checked_at"] = now
    record["next_check"] = now + INTERVAL
    if counts is not None:
        record["latest"] = counts
        record["last_sample_at"] = now
        desired = counts["desired"]
        healthy = (desired > 0 and counts["observedGeneration"] == counts["generation"]
                   and desired == counts["updated"] == counts["ready"] == counts["available"])
        if healthy:
            record["last_healthy"] = {**counts, "at": now}
            if incident:
                incident.update(outcome="recovered", closed_at=now, recovery=counts)
                record["history"] = (record.get("history", []) + [incident])[-50:]
                del record["open"]
            return

    if incident is None:
        # Only a recently observed healthy Deployment on an earlier revision proves a rollout.
        rollout = bool(counts and counts.get("revision") and last.get("revision")
                       and counts["revision"] > last["revision"] and 0 <= now - last["at"] <= 2 * INTERVAL)
        window = (counts or last).get("progressDeadlineSeconds", 600)
        # A rollout may have started immediately after the last healthy sample.
        deadline = (last["at"] if rollout else now) + window
        incident = record["open"] = {"opened_at": now, "deadline": deadline, "rollout": rollout,
                                     "owner": "echo_pilot", "proposed_handoff_at": None}
    if counts is None:
        outcome = "insufficient_evidence"
        handoff = now >= incident["deadline"]
    else:
        watching = incident["rollout"] and now < incident["deadline"]
        outcome = "watch" if watching else "needs_action"
        handoff = not watching
    incident["outcome"] = outcome
    if handoff and incident["proposed_handoff_at"] is None:
        incident["proposed_handoff_at"] = now


def tick():
    with state.lock(NAME):
        record = state.read(NAME)
        try:
            counts = sample()
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            counts = None
        observe(record, counts, int(time.time()))
        state.write(NAME, record)
        incident = record.get("open")
        if not incident or incident["proposed_handoff_at"] is None or "review" in incident:
            return
        # Persist intent before calling Sol. A lost response must not start another paid review.
        sid = "echo-shadow-" + str(incident["opened_at"])
        incident["review"] = {"session": sid, "status": "attempted"}
        state.write(NAME, record)
        prompt = ("Shadow review of network/echo. Use echo_reader__echo_status once. "
                  "Return exactly one verdict: recovered, needs_action, or insufficient_evidence. "
                  "Use insufficient_evidence if the read fails. Fresh observation: " + json.dumps(counts))
        try:
            reply = session.turn("http://127.0.0.1:42617", sid, prompt, 45, agent="echo_pilot")
            verdict = reply["response"].strip().lower()
            calls = [msg["tool_name"] for msg in reply["messages"] if msg["role"] == "tool"]
            if calls != ["echo_reader__echo_status"] or verdict not in ("recovered", "needs_action", "insufficient_evidence"):
                raise ValueError("Unconfirmed pilot verdict")
            incident["review"].update(status="completed", verdict=verdict)
        except Exception as exc:
            incident["review"].update(status="unconfirmed", error_type=type(exc).__name__)
        state.write(NAME, record)


def run():
    while True:
        try:
            tick()
        except Exception as exc:
            # Do not log upstream content. A failed state write must preserve the prior receipt.
            print("Echo shadow check failed: " + type(exc).__name__, flush=True)
        time.sleep(INTERVAL)
