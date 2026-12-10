#!/usr/bin/env python3
"""Regression checks for required PR gates; no credentials or cluster access."""

from contextlib import redirect_stdout
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("hygiene", ROOT / "scripts/ci/check-pr-hygiene.py")
hygiene = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hygiene)


def yaml(path):
    return json.loads(subprocess.check_output(["yq", "-o=json", ".", str(ROOT / path)]))


workflow = yaml(".github/workflows/flate.yaml")
gate = workflow["jobs"]["success"]
assert set(gate["needs"]) == {"filter", "flate"}
assert gate["if"] == "${{ always() }}"
assert workflow["permissions"] == {}
assert workflow["jobs"]["filter"]["permissions"] == {"pull-requests": "read"}
assert workflow["jobs"]["flate"]["permissions"] == {"contents": "read"}
assert "permissions" not in gate
changed_files_input = workflow["jobs"]["filter"]["steps"][0]["with"]
assert set(changed_files_input["patterns"].splitlines()) == {
    "kubernetes/**/*",
    ".github/workflows/flate.yaml",
    ".mise/config.toml",
    ".mise/mise.lock",
    "scripts/ci/check-route-schemas.py",
    "tests/ci/check-route-schemas.py",
}
assert changed_files_input["include_deleted_files"] == "true"
assert workflow["jobs"]["flate"]["if"] == "${{ needs.filter.outputs.changed-files != '[]' }}"
for filtered, validated, changed in itertools.product(
    ["success", "failure", "cancelled", "skipped"],
    ["success", "failure", "cancelled", "skipped"],
    ["[]", '["kubernetes/app.yaml"]', "", "null", "{}", "[1]"],
):
    result = subprocess.run(
        [sys.executable, "-c", gate["steps"][0]["run"]], capture_output=True,
        env={**os.environ, "FILTER_RESULT": filtered, "FLATE_RESULT": validated,
             "CHANGED_FILES": changed},
    )
    expected = filtered == "success" and (
        (changed == "[]" and validated == "skipped")
        or (changed == '["kubernetes/app.yaml"]' and validated == "success")
    )
    assert (result.returncode == 0) == expected, (filtered, validated, changed)

assert yaml(".github/workflows/pr-hygiene.yaml")["on"] == {"pull_request": {"branches": ["main"]}}

deadvalues = yaml(".github/workflows/deadvalues.yaml")
assert deadvalues["on"] == {"pull_request": {"branches": ["main"]}, "workflow_dispatch": None}
assert deadvalues["permissions"] == {"contents": "read"}
steps = deadvalues["jobs"]["validate"]["steps"]
assert steps[0]["if"] == "github.event_name == 'pull_request'"
assert all(step["if"] == "steps.select.outputs.changed == 'true'" for step in steps[2:5])
assert steps[2]["with"]["persist-credentials"] is False
assert steps[3]["with"]["args"] == "scan kubernetes/apps --details --fail-on dead"
assert steps[3]["with"]["comment"] == "false"
assert steps[3]["with"]["version"] == "v0.2.0-rc.1"
assert not any(step.get("continue-on-error") for step in steps)
for event, changed in itertools.product(
    ["pull_request", "workflow_dispatch", "push"],
    ["[]", '[".deadvalues.yaml"]', "", "null", "{}", "[1]"],
):
    with tempfile.NamedTemporaryFile() as output:
        result = subprocess.run(
            [sys.executable, "-c", steps[1]["run"]], capture_output=True,
            env={**os.environ, "EVENT_NAME": event, "CHANGED_FILES": changed,
                 "GITHUB_OUTPUT": output.name},
        )
        expected = event == "workflow_dispatch" or (
            event == "pull_request" and changed in {"[]", '[".deadvalues.yaml"]'}
        )
        assert (result.returncode == 0) == expected, (event, changed)
        if result.returncode == 0:
            selected = event == "workflow_dispatch" or changed != "[]"
            assert output.read().decode() == f"changed={str(selected).lower()}\n"

collector = steps[5]
assert collector["if"] == "failure() && steps.scan.outcome == 'failure'"
report_job = deadvalues["jobs"]["report"]
assert report_job["permissions"] == {"pull-requests": "write"}
assert report_job["needs"] == "validate"
assert "github.event.pull_request.head.repo.full_name == github.repository" in report_job["if"]
assert len(report_job["steps"]) == 1
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    source = root / "deadvalues-run/1.json"
    source.parent.mkdir()
    source.write_text(json.dumps([
        {"app": "rook-ceph/rook-ceph/app:rook-ceph/rook-ceph", "keys": [
            {"key": "csi.serviceMonitor.enabled", "status": "DEAD"},
            {"key": "ignored", "status": "DEAD", "ignored": True},
            {"key": "shared", "status": "DEAD", "sharedWith": ["another"]},
            {"key": "conditional", "status": "CONDITIONAL"}]},
        {"app": "storage/unavailable", "error": "details withheld"}]))
    output = root / "output"
    subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", collector["run"]], check=True,
                   env={**os.environ, "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(output)})
    findings = output.read_text().removeprefix("findings=")
    assert json.loads(findings) == [["rook-ceph/rook-ceph/app:rook-ceph/rook-ceph", "csi.serviceMonitor.enabled"], ["storage/unavailable", None]]

def publish(scan, previous=None, head="head", finding_data=findings):
    writes = []
    def api(args):
        if "--paginate" in args:
            return json.dumps([[], [previous] if previous else []])
        if "--method" in args:
            writes.append(args)
            return "{}"
        assert args[-1] == "repos/test/repo/pulls/3"
        return json.dumps({"state": "open", "base": {"sha": "base"}, "head": {"sha": head}})

    env = dict(PR="3", HEAD_SHA="head", BASE_SHA="base", SCAN=scan, FINDINGS=finding_data,
               GITHUB_SERVER_URL="https://github.com", GITHUB_REPOSITORY="test/repo",
               GITHUB_RUN_ID="11", GITHUB_RUN_ATTEMPT="1")
    with patch.dict(os.environ, env), patch.object(subprocess, "check_output", side_effect=api):
        try:
            exec(report_job["steps"][0]["run"], {})
        except SystemExit as error:
            assert error.code == 0
    return writes

posted, = publish("failure")
assert "POST" in posted and "repos/test/repo/issues/3/comments" in posted
body = posted[-1].removeprefix("body=")
assert "`rook-ceph/rook-ceph/app:rook-ceph/rook-ceph` has an unused Helm value `csi.serviceMonitor.enabled`" in body
assert "`storage/unavailable` could not be analyzed." in body
assert "https://github.com/test/repo/actions/runs/11/attempts/1" in body
assert publish("success") == []
assert publish("failure", head="new") == []
bot_comment = {"id": 4, "body": body, "user": {"login": "github-actions[bot]"}}
for result in ("failure", "success"):
    update, = publish(result, bot_comment)
    assert "PATCH" in update and "repos/test/repo/issues/comments/4" in update
assert "Dead Values scan passed." in update[-1]
assert publish("success", {**bot_comment, "body": update[-1].removeprefix("body=")}) == []
assert publish("success", {**bot_comment, "user": {"login": "someone"}}) == []
assert "unsafe" not in publish("failure", finding_data='[["test","unsafe`@user"]]')[0][-1]
assert "Dead Values scan failed." in publish("failure", finding_data="")[0][-1]

# Git --no-renames exposes both sides of a rename, including removed safety inputs.
for changed, existing, tools in [
    ([], [], []),
    (["plain.txt"], ["plain.txt"], []),
    (["old.yaml", "space name.yml"], ["space name.yml"], ["oxfmt"]),
    (["deleted.json"], [], []),
    ([".mise/locks/oxfmt/0.72.0/aube-lock.yaml", ".mise/locks/oxfmt/0.72.0/package.json"],
     [".mise/locks/oxfmt/0.72.0/aube-lock.yaml", ".mise/locks/oxfmt/0.72.0/package.json"], []),
    ([".mise/locks/oxfmt/0.72.0/aube-lock.yaml", ".mise/locks/oxfmt/0.72.0/package.json", "ordinary.yaml", "ordinary.json"],
     [".mise/locks/oxfmt/0.72.0/aube-lock.yaml", ".mise/locks/oxfmt/0.72.0/package.json", "ordinary.yaml", "ordinary.json"], ["oxfmt"]),
    ([".github/actions/demo/action.yml"], [".github/actions/demo/action.yml"], ["oxfmt", "zizmor"]),
    ([".github/workflows/test.yaml"], [".github/workflows/test.yaml"], ["oxfmt", "zizmor"]),
    (["tests/ci/check-pr-reviewer.py"], [], [sys.executable]),
    (["tests/ci/test-pr-review-images.py"], [], [sys.executable]),
    (["kubernetes/apps/actions-runners/pr-reviewer/app/helmrelease.yaml"], [], [sys.executable, sys.executable]),
    (["kubernetes/apps/home/demo/ks.yaml"], [], [sys.executable]),
    (["scripts/ci/check-kubernetes-conventions.py"], [], [sys.executable]),
    ([".mise/config.toml"], [".mise/config.toml"], [sys.executable, sys.executable]),
]:
    output = [b"".join(p.encode() + b"\0" for p in paths) for paths in (changed, existing)]
    with patch.object(hygiene.subprocess, "check_output", side_effect=output), \
         patch.object(hygiene.subprocess, "run") as run, redirect_stdout(io.StringIO()):
        hygiene.check("base", "head")
        assert run.call_args_list[0].args[0] == ["git", "diff", "--check", "base...head", "--"]
        assert [call.args[0][0] for call in run.call_args_list[1:]] == tools
        assert all(call.kwargs["check"] for call in run.call_args_list)
        if "space name.yml" in existing:
            assert run.call_args_list[1].args[0] == ["oxfmt", "--check", "--no-error-on-unmatched-pattern", "./space name.yml"]
        if "ordinary.yaml" in existing:
            assert run.call_args_list[1].args[0] == ["oxfmt", "--check", "--no-error-on-unmatched-pattern", "./ordinary.yaml", "./ordinary.json"]

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    bad_json = root / "bad.json"
    bad_json.write_text('{"a":1,"b":2}\n')
    bad_workflow = root / "bad.yaml"
    bad_workflow.write_text('on: pull_request\njobs:\n  bad:\n    runs-on: ubuntu-latest\n'
                            '    steps:\n      - run: echo "${{ github.event.pull_request.title }}"\n')
    lockfile = root / "package-lock.json"
    lockfile.write_text("{}\n")
    formatter = ["oxfmt", "--check", "--no-error-on-unmatched-pattern"]
    subprocess.run([*formatter, lockfile.name], cwd=root, check=True, capture_output=True)
    for command in ([*formatter, lockfile.name, bad_json.name], ["zizmor", "--offline", str(bad_workflow)]):
        assert subprocess.run(command, cwd=root, capture_output=True).returncode != 0, command

    for name in ["tests/ci/check-pr-reviewer.py", ".github/workflows/ai-pr-review.yaml",
                 "kubernetes/apps/actions-runners/pr-reviewer/app/helmrelease.yaml"]:
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / name).read_bytes())
    reviewer = yaml(".github/workflows/ai-pr-review.yaml")
    reviewer["jobs"]["review"]["steps"][0]["with"]["persist-credentials"] = True
    (root / ".github/workflows/ai-pr-review.yaml").write_text(json.dumps(reviewer))
    assert subprocess.run(
        [sys.executable, str(root / "tests/ci/check-pr-reviewer.py")], capture_output=True,
    ).returncode != 0

print("PR CI checks passed: gate outcomes, file selection, and negative safety fixtures")
