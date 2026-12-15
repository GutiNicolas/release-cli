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


def echo():
    reply({"protocol": 1, "ok": True, "result": {"answers": req.get("answers"), "prior": sorted(req["prior"]), "by": req["connector"]}})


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
    if behavior == "no-manifest":
        reply({"protocol": 1, "applies": False, "reason": "no manifest found; not a demo service", "questions": []})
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
    if behavior == "ok":
        reply({"protocol": 1, "questions": [{"id": "go", "type": "bool", "prompt": "Go?", "default": True}]})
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
if behavior == "slow-run":
    try:
        time.sleep(30)
    except KeyboardInterrupt:
        reply({"protocol": 1, "ok": False, "status": "interrupted", "job_id": "job-slow", "result": {}}, code=130)
echo()
