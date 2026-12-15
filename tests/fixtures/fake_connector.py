"""Fake connector for tests: `python fake_connector.py <behavior> <action>`, protocol 1 on stdin/stdout.

Every call is appended to $FAKE_LOG as one JSON line: {"behavior", "action", "request"}.
"""

import json
import os
import sys
import time

behavior, action = sys.argv[1], sys.argv[-1]
req = json.load(sys.stdin)
log = os.environ.get("FAKE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"behavior": behavior, "action": action, "request": req}) + "\n")


def reply(obj, code=0):
    sys.stdout.write(json.dumps(obj))
    sys.exit(code)


def echo(**extra):
    reply({"protocol": 1, "ok": True, "result": {"answers": req.get("answers"), "prior": sorted(req["prior"]), "by": req["connector"]}, **extra})


def progress(**snapshot):
    print("@@release " + json.dumps(snapshot), file=sys.stderr, flush=True)


SAFE = {"safe", "safe-fail", "safe-int"}

if action == "questions":
    if behavior in SAFE:
        items = [{"id": "retries", "type": "int", "prompt": "Retries", "default": 3, "persist": "project"}] if behavior == "safe-int" else []
        reply({"protocol": 1, "dry_run": "safe", "questions": items})
    if behavior == "bad-dry-run":
        reply({"protocol": 1, "dry_run": "yes", "questions": []})
    if behavior == "broken-json":
        sys.stdout.write("{not json")
        sys.exit(0)
    if behavior == "bad-protocol":
        reply({"protocol": 2, "questions": []})
    if behavior == "questions-exit":
        print("questions exploded", file=sys.stderr)
        sys.exit(4)
    if behavior == "slow-questions":
        time.sleep(10)
    if behavior == "not-applies":
        reply({"protocol": 1, "applies": False, "questions": []})
    if behavior == "not-for-repo":
        reply({"protocol": 1, "applies": False, "reason": "no Dockerfile; not a Platform service", "questions": []})
    if behavior == "blocked":
        reason = "platform-build did not reach SUCCESS (FAILURE: tests failed); deploy needs a SUCCESS build"
        reply({"protocol": 1, "applies": False, "blocked": True, "reason": reason, "questions": []})
    if behavior == "types":
        reply(
            {
                "protocol": 1,
                "questions": [
                    {"id": "go", "type": "bool", "prompt": "Go?", "default": False},
                    {"id": "env", "type": "choice", "prompt": "Env", "options": ["qa", "dev"], "default": "qa"},
                    {"id": "key", "type": "text", "prompt": "Project key"},
                ],
            }
        )
    if behavior == "int":
        reply({"protocol": 1, "questions": [{"id": "retries", "type": "int", "prompt": "Retries", "persist": "project"}]})
    if behavior == "multi":
        multi = {
            "id": "issues",
            "type": "multi",
            "prompt": "Issues",
            "options": [{"value": "ABC-1", "label": "ABC-1 Fix login"}, "ABC-2", "ABC-3"],
            "default": ["ABC-1", "ABC-2"],
            "other": {"pattern": "[A-Z][A-Z0-9_]+-[0-9]+"},
        }
        reply({"protocol": 1, "questions": [multi]})
    if behavior == "no-manifest":
        reply({"protocol": 1, "applies": False, "reason": "no manifest found; not a demo service", "questions": []})
    if behavior == "ok":
        reply({"protocol": 1, "questions": [{"id": "go", "type": "bool", "prompt": "Go?", "default": True}]})
    if behavior == "caution":
        mode = {"id": "mode", "type": "choice", "prompt": "Deploy mode", "options": ["fast", "careful"], "default": "careful"}
        target = {"id": "target", "type": "choice", "prompt": "Where to deploy", "options": ["staging", "live"], "default": "live", "caution": ["live"]}
        reply({"protocol": 1, "questions": [mode, target]})
    if behavior in ("garbage",):
        target = {"id": "target", "type": "choice", "prompt": "Where to deploy", "options": ["staging", "live"], "default": "live"}
        # `garbage`: every new field has the wrong shape; the question must still work
        target["caution"] = {"live": True}
        reply({"protocol": 1, "questions": [target, {"id": "skip_checks", "type": "bool", "prompt": "Skip the checks?", "default": False, "caution": [1, None]}]})
    reply({"protocol": 1, "questions": [], "timeout_seconds": 1 if behavior == "slow-run" else 60})

if behavior in SAFE:
    # a build that only writes into out_dir; reports what it saw so tests can check the hand-over
    if behavior == "safe-fail":
        print("build FAILURE: compile error", file=sys.stderr)
        reply({"protocol": 1, "ok": False, "error": "compile error", "result": {}})
    out = req.get("out_dir")
    if out:
        with open(os.path.join(out, req["connector"] + ".txt"), "w", encoding="utf-8") as fh:
            fh.write(",".join(sorted(req["prior"])))
    reply({"protocol": 1, "ok": True, "result": {"out_dir": out, "dry_run": req["dry_run"], "prior": sorted(req["prior"]), "tags": req["tags"], "sha": req["sha"]}})
if behavior == "fail":
    print("build FAILURE: tests failed", file=sys.stderr)
    reply({"protocol": 1, "ok": False, "error": "FAILURE", "result": {"status": "FAILURE"}})
if behavior == "missing-fields":
    reply({"protocol": 1, "ok": True})
if behavior == "exit-nonzero":
    print("kaput", file=sys.stderr)
    sys.exit(3)
if behavior == "interrupt":
    if req.get("resume_job_id"):
        reply({"protocol": 1, "ok": True, "result": {"polled": req["resume_job_id"], "status": "SUCCESS"}})
    reply({"protocol": 1, "ok": False, "status": "interrupted", "job_id": "job-1", "error": "poll timeout", "result": {}}, code=130)
if behavior == "chatty":
    # a build that talks on stderr while it works, then succeeds
    for line in ("job 41: RUNNING", "job 41: stage Build", "warning: cache is cold"):
        print(line, file=sys.stderr, flush=True)
    echo()
if behavior == "progress":
    # asks only: with "progress" in the request it sends snapshots and no job lines, as a connector should
    if req.get("progress"):
        progress(text="build #23", stages=[{"name": "Build", "status": "running"}, {"name": "Deploy", "status": "pending"}])
        print("warning: cache is cold", file=sys.stderr, flush=True)
        time.sleep(float(os.environ.get("FAKE_STEP", "0.05")))
        progress(text="deploying", stages=[{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "running"}])
    else:
        print("job 23: RUNNING", file=sys.stderr, flush=True)
    time.sleep(float(os.environ.get("FAKE_STEP", "0.05")))
    echo(next=[{"text": "promote or cancel the deploy:", "command": "release connectors run " + req["tags"][0] + " --only demo-deploy"}])
if behavior == "progress-fail":
    if req.get("progress"):
        progress(text="deploying", stages=[{"name": "Build", "status": "ok"}, {"name": "Deploy", "status": "failed"}])
    print("deploy step exploded", file=sys.stderr, flush=True)
    reply({"protocol": 1, "ok": False, "error": "deploy failed", "result": {"status": "FAILURE", "failed_stage": "Deploy", "log_file": "/tmp/demo-deploy.log"}})
if behavior == "caution":
    echo(next=[{"text": "promote or cancel the deploy:", "command": "release connectors run " + req["tags"][0] + " --only demo-deploy"}])
if behavior == "skipped":
    reply({"protocol": 1, "ok": True, "result": {"status": "SKIPPED", "reason": "nothing to publish"}})
if behavior == "garbage":
    # every new field malformed: ignored, and the connector still succeeds
    print("@@release {not json", file=sys.stderr, flush=True)
    print('@@release ["a list"]', file=sys.stderr, flush=True)
    print('@@release {"text": 5, "stages": "no"}', file=sys.stderr, flush=True)
    echo(next=[{"text": 5}, "x", {"command": "y"}, {"text": "ok one", "command": 7}])
if behavior == "raw-release":
    # a connector that prints the line whether or not it was asked
    progress(text="build #23")
    echo()
if behavior == "slow-run":
    try:
        time.sleep(30)
    except KeyboardInterrupt:
        reply({"protocol": 1, "ok": False, "status": "interrupted", "job_id": "job-slow", "result": {}}, code=130)
echo()
