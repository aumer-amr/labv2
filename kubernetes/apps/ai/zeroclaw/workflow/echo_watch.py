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
    return status_counts(raw)


def status_counts(raw):
    if raw.get("namespace") != "network" or raw.get("workload") != "echo":
        raise ValueError("Unexpected workload")
    counts = {key: raw[key] for key in ("generation", "observedGeneration", "desired", "updated", "ready", "available")}
    if any(type(n) is not int or n < 0 for n in counts.values()):
        raise ValueError("Invalid status")
    for key in ("revision", "progressDeadlineSeconds", "progressDeadlineAt"):
        if type(raw.get(key)) is int and raw[key] > 0:
            counts[key] = raw[key]
    if raw.get("progressDeadlineExceeded") is True:
        counts["progressDeadlineExceeded"] = True
    return counts


def healthy(counts):
    desired = counts["desired"]
    return (desired > 0 and counts["observedGeneration"] == counts["generation"]
            and desired == counts["updated"] == counts["ready"] == counts["available"])


def observe(record, counts, now):
    last = record.get("last_healthy", {})
    incident = record.get("open")
    record["checked_at"] = now
    record["next_check"] = now + INTERVAL
    if counts is not None:
        record["latest"] = counts
        record["last_sample_at"] = now
        if healthy(counts):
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
        deadline = now + window
        incident = record["open"] = {"opened_at": now, "deadline": deadline, "rollout": rollout,
                                     "owner": "echo_pilot", "proposed_handoff_at": None}
    if counts is None:
        outcome = "insufficient_evidence"
        handoff = now >= incident["deadline"]
    elif incident["rollout"]:
        deadline = counts.get("progressDeadlineAt")
        if deadline:
            incident["deadline"] = deadline
        if counts.get("progressDeadlineExceeded") or (deadline and now >= deadline):
            outcome, handoff = "needs_action", True
        elif not deadline and now >= incident["deadline"]:
            outcome, handoff = "insufficient_evidence", True
        else:
            outcome, handoff = "watch", False
    else:
        outcome, handoff = "needs_action", True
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
        if not incident or "review" in incident:
            return INTERVAL
        if incident["proposed_handoff_at"] is None:
            # Sample at the controller deadline before Helm can remediate a failed revision.
            return max(1, min(INTERVAL, incident["deadline"] - time.time()))
        # Persist intent before calling Sol. A lost response must not start another paid review.
        sid = "echo-shadow-" + str(incident["opened_at"])
        incident["review"] = {"session": sid, "status": "attempted"}
        state.write(NAME, record)
        prompt = ("Investigate network/echo. First call echo_reader__echo_status with {} to obtain current "
                  "status. Return only recovered, needs_action, or insufficient_evidence. "
                  "Return recovered only for a fully updated and available Deployment. "
                  "Use insufficient_evidence if the read fails. Never infer status without the tool.")
        try:
            reply = session.turn("http://127.0.0.1:42617", sid, prompt, 45, agent="echo_pilot")
            verdict = reply["response"].strip().lower()
            # ZeroClaw can run the baseline memory briefing before the status read.
            results = [m for m in reply["messages"] if m["role"] == "tool"
                       and m["tool_name"] != "memini_echo_pilot__memory_briefing"]
            if [m["tool_name"] for m in results] != ["echo_reader__echo_status"]:
                raise ValueError("Missing pilot evidence")
            evidence = status_counts(json.loads(results[0]["content"]))
            expected = "recovered" if healthy(evidence) else "needs_action"
            if verdict != expected:
                raise ValueError("Verdict disagrees with pilot evidence")
            incident["review"].update(status="completed", verdict=verdict, evidence=evidence)
        except Exception as exc:
            incident["review"].update(status="unconfirmed", error_type=type(exc).__name__)
        state.write(NAME, record)
        return INTERVAL


def run():
    while True:
        delay = INTERVAL
        try:
            delay = tick()
        except Exception as exc:
            # Do not log upstream content. A failed state write must preserve the prior receipt.
            print("Echo shadow check failed: " + type(exc).__name__, flush=True)
        time.sleep(delay)
