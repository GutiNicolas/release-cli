"""The `jira` connector against a fake Jira Cloud (local http.server). No real Jira, token or keychain."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from release_cli import jira_connector as jc
from release_cli.connectors import Connector, collect_answers, parse_questions, parse_run, save_release_toml

TOKEN = "tok-s3cret-for-tests"
OPT_IN = "release edit config set jira project_key ABC"
WORKFLOW = {  # status -> transitions Jira offers from it
    "Code Review Approved": [{"id": "31", "name": "Entregado", "to": {"name": "Entregado"}}],
    "In Progress": [{"id": "21", "name": "Code Review", "to": {"name": "Code Review"}}],
    "Entregado": [],
    "Ready": [{"id": "41", "name": "Deliver", "to": {"name": "Delivered"}}],  # transition named unlike its status
    "Delivered": [],
}


STATUS_IDS = {"To Do": "1", "In Progress": "2", "In Review": "3", "In Test": "4", "Done": "5"}
PATH = list(STATUS_IDS)


def move(target: str, fields: dict[str, Any] | None = None, lands: str | None = None) -> dict[str, Any]:
    """A transition to `target`; `lands` is where a post function really leaves the ticket."""
    to = {"name": target, "id": STATUS_IDS.get(target, "")}
    return {"id": f"to-{STATUS_IDS.get(target)}", "name": f"Move to {target}", "to": to, "fields": fields or {}, "lands": lands or target}


def linear(*statuses: str) -> dict[str, list[dict[str, Any]]]:
    return {**{a: [move(b)] for a, b in zip(statuses, statuses[1:], strict=False)}, statuses[-1]: []}


ANY_STATUS = {a: [move(b) for b in PATH if b != a] for a in PATH}


class FakeJira:
    def __init__(self) -> None:
        self.workflows: dict[str, dict[str, list[dict[str, Any]]]] = {}  # per ticket; else WORKFLOW
        self.down_after: int | None = None  # every call answers 500 once this many transitions were done
        self.moves = 0
        self.issues: dict[str, dict[str, Any]] = {}
        self.versions: list[dict[str, Any]] = []
        self.log: list[tuple[str, str]] = []
        self.reject_auth = False
        self.redirect: str | None = None
        self.html = False
        self.pad = 0

    def add(
        self, key: str, status: str, summary: str = "does a thing", workflow: dict[str, list[dict[str, Any]]] | None = None, category: str | None = None
    ) -> None:
        current = {**self._status(status), **({"statusCategory": {"key": category}} if category else {})}
        self.issues[key] = {"key": key, "fields": {"summary": summary, "status": current, "fixVersions": []}}
        self.workflows[key] = workflow or WORKFLOW

    def status(self, key: str) -> str:
        return self.issues[key]["fields"]["status"]["name"]

    @staticmethod
    def _status(name: str) -> dict[str, str]:
        return {"name": name, "id": STATUS_IDS.get(name, "")}

    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.log if m != "GET"]

    def handle(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
        self.log.append((method, path.split("?")[0]))
        if self.reject_auth:
            return 401, {"errorMessages": ["unauthorized" + "x" * self.pad]}
        if self.down_after is not None and self.moves >= self.down_after:
            return 500, {"errorMessages": ["Jira is unavailable"]}
        if m := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9-]+)", path.split("?")[0]):
            issue = self.issues.get(m[1])
            if issue is None:
                return 404, {"errorMessages": ["Issue does not exist"]}
            if method == "PUT":
                for op in body["update"]["fixVersions"]:
                    issue["fields"]["fixVersions"].append({"name": op["add"]["name"]})
                return 204, None
            return 200, issue
        if m := re.fullmatch(r"/rest/api/3/issue/([A-Z0-9-]+)/transitions", path.split("?")[0]):
            offered = self.workflows[m[1]][self.status(m[1])]
            if method == "POST":
                moved = next(t for t in offered if t["id"] == body["transition"]["id"])
                self.issues[m[1]]["fields"]["status"] = self._status(moved.get("lands") or moved["to"]["name"])
                self.moves += 1
                return 204, None
            if "expand=transitions.fields" not in path:  # as Jira: no `fields` unless asked
                offered = [{k: v for k, v in t.items() if k != "fields"} for t in offered]
            return 200, {"transitions": offered}
        if path == "/rest/api/3/project/ABC/versions":
            return 200, self.versions
        if path == "/rest/api/3/version" and method == "POST":
            version = {"id": str(100 + len(self.versions)), "name": body["name"], "released": False}
            self.versions.append(version)
            return 201, version
        if m := re.fullmatch(r"/rest/api/3/version/(\d+)", path):
            next(v for v in self.versions if v["id"] == m[1]).update(released=body["released"])
            return 204, None
        return 404, {"errorMessages": [f"fake has no {method} {path}"]}


@pytest.fixture
def jira(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeJira]:
    fake = FakeJira()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if fake.html:  # a proxy or SSO page in front of Jira
                self.send_response(200)
                self.send_header("Content-Length", "15")
                self.end_headers()
                self.wfile.write(b"<html>hi</html>")
                return
            if fake.redirect:
                self.send_response(302)
                self.send_header("Location", fake.redirect)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, payload = fake.handle(self.command, self.path, json.loads(raw) if raw else {})
            if status == 401:  # a hostile server may echo what it received
                payload["echo"] = self.headers.get("Authorization")
            data = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = _serve

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    save_release_toml({"jira": {"base_url": f"http://127.0.0.1:{server.server_port}", "email": "dev@example.com"}})
    monkeypatch.setenv("RELEASE_SECRET_JIRA_TOKEN", TOKEN)
    yield fake
    server.shutdown()


def req(repo_root: Path, mode: str = "fv", version: str = "1.0.0", **extra: Any) -> dict[str, Any]:
    return {
        "protocol": 1,
        "repo": "example-app",
        "repo_root": str(repo_root),
        "artifact": "example-app",
        "release_version": version,
        "mode": mode,
        "config": {"project_key": "ABC", "delivered_transition": "Entregado"},
        **extra,
    }


def run_ok(resp: dict[str, Any]) -> dict[str, Any]:
    """The run response through the CLI's own parser; returns its result."""
    outcome = parse_run(resp)
    return {"ok": outcome.status == "ok", "error": outcome.error, **outcome.result}


def test_final_creates_assigns_delivers_then_releases(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Code Review Approved")
    jira.add("ABC-2", "Entregado")  # delivered already: left alone
    result = run_ok(jc.run(req(tmp_path, answers={"issues": ["ABC-1", "ABC-2"]})))

    assert result["ok"] and result["released"] and result["jira_version"] == "example-app-1.0.0"
    assert {i["key"]: i["status"] for i in result["issues"]} == {"ABC-1": "delivered", "ABC-2": "already"}
    assert jira.issues["ABC-1"]["fields"]["status"]["name"] == "Entregado"
    assert [v["released"] for v in jira.versions] == [True]
    assert jira.writes() == [
        ("POST", "/rest/api/3/version"),
        ("PUT", "/rest/api/3/issue/ABC-1"),
        ("POST", "/rest/api/3/issue/ABC-1/transitions"),
        ("PUT", "/rest/api/3/issue/ABC-2"),
        ("PUT", "/rest/api/3/version/100"),  # released last, after every ticket is delivered
    ]


def test_undeliverable_ticket_fails_leaves_version_unreleased_and_resume_completes(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Code Review Approved")
    jira.add("ABC-2", "In Progress")  # no way to Entregado from here
    first = run_ok(jc.run(req(tmp_path, answers={"issues": ["ABC-1", "ABC-2"]})))

    assert not first["ok"] and not first["released"]
    assert "ABC-2" in first["error"] and "release connectors run 1.0.0 --from jira" in first["error"]
    assert {i["key"]: i["status"] for i in first["issues"]} == {"ABC-1": "delivered", "ABC-2": "failed"}
    assert [v["released"] for v in jira.versions] == [False]

    jira.issues["ABC-2"]["fields"]["status"]["name"] = "Code Review Approved"  # fixed in Jira
    second = run_ok(jc.run(req(tmp_path, answers={"issues": ["ABC-1", "ABC-2"]})))

    assert second["ok"] and second["released"]
    assert {i["key"]: i["status"] for i in second["issues"]} == {"ABC-1": "already", "ABC-2": "delivered"}
    assert len(jira.versions) == 1  # the existing version is reused, never recreated or renamed
    assert [f["name"] for f in jira.issues["ABC-1"]["fields"]["fixVersions"]] == ["example-app-1.0.0"]


def test_final_without_tickets_fails_and_writes_nothing(jira: FakeJira, tmp_path: Path) -> None:
    result = run_ok(jc.run(req(tmp_path, answers={"issues": []})))
    assert not result["ok"] and "no tickets" in result["error"]
    assert jira.log == []


def test_rc_writes_nothing_and_warns_about_tickets_outside_qa_statuses(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Code Review")
    jira.add("ABC-2", "In Progress")
    jira.add("ABC-3", "Code Review Approved")
    result = run_ok(jc.run(req(tmp_path, mode="rc", version="1.0.0-rc1", answers={"issues": ["ABC-1", "ABC-2", "ABC-3", "ABC-9"]})))

    assert result["ok"] and not result["released"] and result["jira_version"] == "example-app-1.0.0"
    assert {i["key"]: i["status"] for i in result["issues"]} == {"ABC-1": "ok", "ABC-2": "warned", "ABC-3": "ok", "ABC-9": "warned"}
    assert jira.writes() == []


def test_token_never_reaches_output_even_when_jira_echoes_it(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Code Review Approved")
    ok = jc.run(req(tmp_path, answers={"issues": ["ABC-1"]}))
    jira.reject_auth = True
    rejected = jc.run(req(tmp_path, answers={"issues": ["ABC-1"]}))
    asked = jc.questions(req(tmp_path))

    assert ok["ok"] and not rejected["ok"]
    basic = jc.Jira("http://x", "dev@example.com", TOKEN)._auth
    for resp in (ok, rejected, asked):
        text = json.dumps(resp)
        assert TOKEN not in text and basic not in text and basic.split()[1] not in text


@pytest.mark.parametrize(
    ("mode", "version", "project", "blocked"),
    [("rc", "1.0.0-rc1", "ABC", False), ("fv", "1.0.0", "ABC", True), ("rc", "1.0.0-rc1", "", False), ("fv", "1.0.0", "", False)],
)
def test_not_configured_applies_nowhere_and_blocks_only_a_final_with_project_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, version: str, project: str, blocked: bool
) -> None:
    # A final must not reach the deploy with the Jira version unreleased because the token is missing on this machine.
    monkeypatch.setattr(jc.secrets, "get", lambda name: None)  # never the real keychain
    resp = parse_questions(jc.questions(req(tmp_path, mode=mode, version=version, config={"project_key": project})))
    assert not resp.applies and resp.blocked is blocked and "release secret set jira-token" in (resp.reason or "")
    assert (OPT_IN in (resp.reason or "")) is (not project)


def test_token_is_not_sent_to_a_redirect_target(jira: FakeJira, tmp_path: Path) -> None:
    # urllib copies the Authorization header onto a redirect, to any host and over plain http.
    seen: list[str | None] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args: Any) -> None:
            pass

    other = HTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    jira.redirect = f"http://127.0.0.1:{other.server_port}/steal"
    jira.add("ABC-1", "Code Review Approved")
    result = run_ok(jc.run(req(tmp_path, answers={"issues": ["ABC-1"]})))
    other.shutdown()

    assert not result["ok"] and seen == []


def init_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Callable[..., None]]:
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = T\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init")
    return root, git


def one_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message: str) -> Path:
    root, git = init_repo(tmp_path, monkeypatch)
    git("commit", "--allow-empty", "-m", message)
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root, git = init_repo(tmp_path, monkeypatch)
    for i, msg in enumerate(["ABC-1 old work", "[manual-release] 1.0.0", "ABC-2 login (#4)", "XYZ-7 other team\n\nrefs ABC-3", "[manual-release] 1.1.0-rc1"]):
        (root / "f.txt").write_text(str(i))
        git("add", "-A")
        git("commit", "-m", msg)
        if i == 1:
            git("tag", "-a", "1.0.0", "-m", "final")
    git("tag", "-a", "1.1.0-rc1", "-m", "rc")
    git("tag", "-a", "1.1.0", "-m", "final")
    return root


def test_questions_offer_the_commits_since_previous_final_with_only_the_projects_keys_ticked(jira: FakeJira, repo: Path) -> None:
    jira.add("ABC-2", "Code Review Approved", "Login")
    jira.add("ABC-3", "In Progress", "Fix logout")
    jira.add("XYZ-7", "Code Review", "Other thing")
    parsed = parse_questions(jc.questions(req(repo, version="1.1.0")))

    issues = next(q for q in parsed.items if q.id == "issues")
    assert issues.options == ("ABC-2", "ABC-3", "XYZ-7")  # ABC-1 shipped in 1.0.0
    assert set(issues.default) == {"ABC-2", "ABC-3"}
    assert issues.labels[0] == "ABC-2 Login (Code Review Approved)"
    assert {q.id for q in parsed.items} == {"update_jira", "issues"}  # project and transition already stored


@pytest.mark.parametrize(
    ("version", "expected"), [("1.1.0-rc1", ("ABC-1",)), ("1.1.0", ("ABC-1", "ABC-2"))], ids=["later-rc", "final"]
)
def test_an_rc_lists_its_series_tickets_since_the_last_final_not_since_the_previous_rc(
    jira: FakeJira, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, expected: tuple[str, ...]
) -> None:
    root, git = init_repo(tmp_path, monkeypatch)
    for msg, tag in [("ABC-9 old work", "1.0.0"), ("ABC-1 login", "1.1.0-rc0"), ("[release-cli] 1.1.0-rc1", "1.1.0-rc1"), ("ABC-2 fix", "1.1.0")]:
        git("commit", "--allow-empty", "-m", msg)
        git("tag", "-a", tag, "-m", tag)
    for key in ["ABC-1", "ABC-2", "ABC-9"]:
        jira.add(key, "In Progress")
    mode = "rc" if "-rc" in version else "fv"
    parsed = parse_questions(jc.questions(req(root, mode=mode, version=version)))

    assert next(q for q in parsed.items if q.id == "issues").options == expected  # rc1..rc1 alone holds no ticket


def test_first_time_asks_project_and_transition_and_ticks_by_the_answered_project(jira: FakeJira, repo: Path) -> None:
    jira.add("ABC-2", "Code Review Approved")
    jira.add("ABC-3", "Code Review Approved")
    jira.add("XYZ-7", "Code Review Approved")
    parsed = parse_questions(jc.questions({**req(repo, version="1.1.0"), "config": {}}))

    assert [q.id for q in parsed.items] == ["update_jira", "project_key", "delivered_transition", "issues"]
    transition = parsed.items[2]
    assert transition.options == ("Entregado",) and transition.default == "Entregado"
    issues = parsed.items[3]
    assert issues.default_for({"project_key": "ABC"}) == ["ABC-2", "ABC-3"]
    assert issues.default_for({"project_key": "XYZ"}) == ["XYZ-7"]


def test_non_json_answer_skips_an_rc_instead_of_crashing(jira: FakeJira, repo: Path) -> None:
    jira.html = True
    resp = parse_questions(jc.questions(req(repo, mode="rc", version="1.1.0-rc1")))
    assert not resp.applies and not resp.blocked and "not JSON" in (resp.reason or "")


def test_ticket_delivered_by_hand_counts_as_already_whatever_its_place_in_the_list(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Delivered")  # moved by hand; listed before the ticket that teaches the "Delivered" status
    jira.add("ABC-2", "Ready")
    request = req(tmp_path, answers={"issues": ["ABC-1", "ABC-2"]})
    request["config"]["delivered_transition"] = "Deliver"
    result = run_ok(jc.run(request))

    assert result["ok"] and result["released"]
    assert {i["key"]: i["status"] for i in result["issues"]} == {"ABC-1": "already", "ABC-2": "delivered"}


def test_token_echo_cut_by_the_error_length_limit_is_still_redacted(jira: FakeJira, tmp_path: Path) -> None:
    b64 = jc.Jira("http://x", "dev@example.com", TOKEN)._auth.split()[1]
    jira.reject_auth = True
    for pad in range(200, 290, 6):  # moves the echoed header across the 300-character cut
        jira.pad = pad
        text = json.dumps(jc.run(req(tmp_path, answers={"issues": ["ABC-1"]})))
        assert b64[:16] not in text, pad


def walk_req(repo_root: Path, keys: list[str], mode: str = "fv", prior: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
    version = "1.0.0" if mode == "fv" else "1.0.0-rc1"
    config = {"project_key": "ABC", "status_path": PATH, "rc_status": "In Test", **config}
    return req(repo_root, mode=mode, version=version, answers={"issues": keys}, config=config, prior=prior or {})


def deployed(status: str = "ok", job: str = "SUCCESS", environment: str = "qa", name: str = "platform-deploy") -> dict[str, Any]:
    return {name: {"status": status, "result": {"status": job, "environment": environment}, "error": None, "job_id": None}}


def by_key(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {i["key"]: i for i in result["issues"]}


def test_linear_workflow_is_walked_status_by_status_and_released_after_the_last_ticket(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    jira.add("ABC-2", "In Review", workflow=linear(*PATH))
    request = walk_req(tmp_path, ["ABC-1", "ABC-2"])
    del request["config"]["rc_status"]
    result = run_ok(jc.run(request))

    assert result["ok"] and result["released"]
    first = by_key(result)["ABC-1"]
    assert (first["status"], first["from"], first["to"]) == ("delivered", "To Do", "Done")
    assert first["steps"] == ["In Progress", "In Review", "In Test", "Done"]
    assert by_key(result)["ABC-2"]["steps"] == ["In Test", "Done"]
    assert jira.writes()[-1] == ("PUT", "/rest/api/3/version/100")


def test_linear_status_path_replaces_the_transition_question(jira: FakeJira, repo: Path) -> None:
    jira.add("ABC-2", "To Do", workflow=linear(*PATH))
    config = {"project_key": "ABC", "status_path": PATH, "rc_status": "In Test"}
    final = parse_questions(jc.questions({**req(repo, version="1.1.0"), "config": config}))
    rc = parse_questions(jc.questions({**req(repo, mode="rc", version="1.1.0-rc1"), "config": config}))

    assert [q.id for q in final.items] == ["update_jira", "issues"]
    assert "moved to 'In Test'" in rc.items[0].prompt  # ticking a ticket on an RC now writes to it


@pytest.mark.parametrize(
    ("workflow", "steps"),
    [(linear("To Do", "In Progress", "Done"), ["In Progress", "Done"]), (ANY_STATUS, ["Done"])],
    ids=["missing-statuses", "any-status"],
)
def test_short_workflow_reaches_the_last_status(jira: FakeJira, tmp_path: Path, workflow: dict[str, Any], steps: list[str]) -> None:
    jira.add("ABC-1", "To Do", workflow=workflow)
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"])))

    assert result["released"] and by_key(result)["ABC-1"]["steps"] == steps


def test_rc_cap_stops_at_rc_status_even_when_the_only_way_forward_is_past_it(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    jira.add("ABC-2", "In Progress", workflow=linear("To Do", "In Progress", "Done"))
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"], mode="rc", prior=deployed())))

    assert result["ok"] and not result["released"] and jira.versions == []
    assert by_key(result)["ABC-1"]["steps"] == ["In Progress", "In Review", "In Test"]
    short = by_key(result)["ABC-2"]
    assert (short["status"], short["to"], jira.status("ABC-2")) == ("warned", "In Progress", "In Progress")
    assert ("POST", "/rest/api/3/issue/ABC-2/transitions") not in jira.writes()


@pytest.mark.parametrize(
    "prior",
    [{}, deployed(status="failed", job="FAILURE"), deployed(status="skipped"), deployed(job="ABORTED"), deployed(environment="dev")],
    ids=["absent", "failed", "skipped", "not-success", "other-environment"],
)
def test_rc_gate_closed_writes_nothing_and_says_why(jira: FakeJira, tmp_path: Path, prior: dict[str, Any]) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], mode="rc", prior=prior, rc_environment="qa")))

    assert result["ok"] and "platform-deploy" in result["reason"] and jira.writes() == []


@pytest.mark.parametrize(
    ("prior", "config"),
    [(deployed(), {"rc_environment": "qa"}), (deployed(name="other-deploy"), {"deploy_connector": "other-deploy"}), ({}, {"deploy_connector": ""})],
    ids=["deployed", "other-connector", "no-gate"],
)
def test_rc_gate_open_moves_the_tickets(jira: FakeJira, tmp_path: Path, prior: dict[str, Any], config: dict[str, Any]) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], mode="rc", prior=prior, **config)))

    assert jira.status("ABC-1") == "In Test"


def test_ticket_past_the_goal_is_left_alone_and_never_moved_backwards(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "Done", workflow=ANY_STATUS)  # past rc_status
    jira.add("ABC-2", "In Review", workflow={"In Review": [move("To Do"), move("In Progress")]})
    jira.add("ABC-3", "In Test", workflow=ANY_STATUS)  # at rc_status: an earlier RC of the series moved it
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2", "ABC-3"], mode="rc", prior=deployed())))

    assert {k: i["status"] for k, i in by_key(result).items()} == {"ABC-1": "already", "ABC-2": "warned", "ABC-3": "already"}
    assert jira.writes() == []


@pytest.mark.parametrize("malformed", [{"fields": [{"required": True}]}, {"fields": {"summary": "required"}}], ids=["fields-is-a-list", "field-is-a-string"])
def test_malformed_jira_answer_fails_the_ticket_and_an_rc_only_warns(jira: FakeJira, tmp_path: Path, malformed: dict[str, Any]) -> None:
    jira.add("ABC-1", "To Do", workflow={"To Do": [{**move("In Test"), **malformed}]})
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], mode="rc", prior=deployed())))

    assert by_key(result)["ABC-1"]["status"] == "warned" and "unexpected answer from Jira" in by_key(result)["ABC-1"]["reason"]


@pytest.mark.parametrize("mode", ["fv", "rc"])
def test_ticket_in_a_done_status_outside_the_path_is_left_alone(jira: FakeJira, tmp_path: Path, mode: str) -> None:
    jira.add("ABC-1", "Cancelled", workflow={"Cancelled": [move("To Do"), move("Done")]}, category="done")
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], mode=mode, prior=deployed())))

    assert by_key(result)["ABC-1"]["status"] == "already" and "done in Jira" in by_key(result)["ABC-1"]["reason"]
    assert jira.moves == 0 and jira.status("ABC-1") == "Cancelled"


def test_status_path_entries_are_trimmed_before_matching(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "To Do", workflow=linear("To Do", "In Test", "Done"))
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], status_path=["To Do", " In Test", "Done "], rc_status=" In Test")))

    assert by_key(result)["ABC-1"]["status"] == "delivered" and jira.status("ABC-1") == "Done"


def test_step_that_lands_backwards_stops_the_walk(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "In Progress", workflow={"In Progress": [move("In Review", lands="To Do")], "To Do": [move("In Progress")]})
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"])))

    assert not result["released"] and "left the ticket in 'To Do'" in by_key(result)["ABC-1"]["reason"]
    assert jira.moves == 1


def test_statuses_match_by_id_and_by_name_in_any_case(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    result = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], status_path=["1", "in progress", "IN REVIEW", "4", "done"], rc_status="Done")))

    assert result["released"] and by_key(result)["ABC-1"]["steps"] == PATH[1:]


def test_required_field_without_default_stops_the_ticket_and_a_rerun_finishes_from_the_middle(jira: FakeJira, tmp_path: Path) -> None:
    workflow = linear(*PATH)
    workflow["In Progress"] = [move("In Review", {"priority": {"required": True, "hasDefaultValue": True, "name": "Priority"}})]
    workflow["In Review"] = [move("In Test", {"resolution": {"required": True, "hasDefaultValue": False, "name": "Resolution"}})]
    jira.add("ABC-1", "To Do", workflow=workflow)
    jira.add("ABC-2", "To Do", workflow=linear(*PATH))

    rc = run_ok(jc.run(walk_req(tmp_path, ["ABC-1"], mode="rc", prior=deployed())))
    first = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"])))

    assert rc["ok"] and by_key(rc)["ABC-1"]["status"] == "warned" and "Resolution" in by_key(rc)["ABC-1"]["reason"]
    assert not first["ok"] and not first["released"] and [v["released"] for v in jira.versions] == [False]
    stuck = by_key(first)["ABC-1"]
    assert (stuck["status"], stuck["to"]) == ("failed", "In Review") and "Resolution" in stuck["reason"]
    assert by_key(first)["ABC-2"]["status"] == "delivered"  # one ticket failing doesn't stop the others

    workflow["In Review"] = [move("In Test")]  # fixed in Jira
    second = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"])))

    assert second["released"] and by_key(second)["ABC-1"]["steps"] == ["In Test", "Done"]


@pytest.mark.parametrize(
    "config",
    [
        {"status_path": "To Do, Done", "rc_status": ""},
        {"status_path": [], "rc_status": ""},
        {"status_path": ["To Do", ""], "rc_status": ""},
        {"status_path": None, "rc_status": "In Test"},
        {"rc_status": "Blocked"},
    ],
    ids=["not-a-list", "empty", "empty-entry", "rc-status-alone", "rc-status-not-in-path"],
)
def test_invalid_path_gives_the_fixing_command_skips_an_rc_and_blocks_a_final(jira: FakeJira, tmp_path: Path, config: dict[str, Any]) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    for mode, blocked in (("rc", False), ("fv", True)):
        request = walk_req(tmp_path, ["ABC-1"], mode=mode, prior=deployed(), **config)
        asked = parse_questions(jc.questions(request))
        ran = run_ok(jc.run(request))

        assert not asked.applies and asked.blocked is blocked and "release edit config set jira" in (asked.reason or "")
        assert ran["ok"] is not blocked
        assert "release edit config set jira" in (ran["error"] if blocked else ran["reason"])
    assert jira.writes() == []


def test_unavailable_jira_mid_walk_fails_a_final_resumably_and_only_warns_an_rc(jira: FakeJira, tmp_path: Path) -> None:
    jira.add("ABC-1", "To Do", workflow=linear(*PATH))
    jira.add("ABC-2", "To Do", workflow=linear(*PATH))
    jira.down_after = 1
    first = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"])))
    rc = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"], mode="rc", prior=deployed())))

    assert not first["ok"] and not first["released"] and "HTTP 500" in first["error"]
    assert rc["ok"] and [i["status"] for i in rc["issues"]] == ["warned", "warned"]

    jira.down_after = None
    second = run_ok(jc.run(walk_req(tmp_path, ["ABC-1", "ABC-2"])))

    assert second["released"] and by_key(second)["ABC-1"]["steps"] == ["In Review", "In Test", "Done"]


def test_final_asks_update_jira_first_and_answering_no_asks_nothing_else(jira: FakeJira, repo: Path) -> None:
    jira.add("ABC-2", "To Do")
    parsed = parse_questions(jc.questions({**req(repo, version="1.1.0"), "config": {"status_path": PATH}}))
    first, *rest = parsed.items
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "n"

    answers = collect_answers(Connector(name="jira", command=[]), parsed.items, cwd=repo, project_values={}, defaults=False, ask=ask)

    assert (first.id, first.type, first.default) == ("update_jira", "bool", True)
    assert [q.when for q in rest] == [{"update_jira": True}] * 2  # project and tickets
    assert answers == {"update_jira": False} and len(asked) == 1


def test_declined_final_ends_ok_without_calling_jira_or_naming_a_version(
    jira: FakeJira, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outcome = parse_run(jc.run(req(tmp_path, answers={"update_jira": False})))

    assert outcome.status == "ok" and jira.log == []
    # no `jira_version`: nothing downstream may announce a version Jira does not have
    assert set(outcome.result) == {"mode", "released", "issues", "reason"} and not outcome.result["released"]
    assert "will refuse the deploy" in capsys.readouterr().err


RC_AND_FINAL = pytest.mark.parametrize(("mode", "version"), [("rc", "1.0.0-rc1"), ("fv", "1.0.0")], ids=["rc", "final"])


@RC_AND_FINAL
@pytest.mark.parametrize(
    ("commit", "config", "asked"),
    [
        ("chore: tidy up", {"project_key": "ABC"}, ["issues"]),
        ("ABC-1 login", {}, ["project_key", "issues"]),
        ("read files as UTF-8", {}, []),
        ("chore: tidy up", {}, []),
        ("ABC-1 login", {"status_path": "To Do"}, []),
    ],
    ids=["project-key", "ticket-in-jira", "only-a-look-alike", "no-keys", "bad-path-without-project-key"],
)
def test_applies_where_project_key_is_set_or_a_commit_names_a_ticket(
    jira: FakeJira, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, version: str, commit: str, config: dict[str, Any], asked: list[str]
) -> None:
    jira.add("ABC-1", "To Do")
    root = one_commit(tmp_path, monkeypatch, commit)
    request = req(root, mode=mode, version=version, config={"status_path": PATH, **config})
    resp = parse_questions(jc.questions(request))

    if asked:
        assert resp.applies and [q.id for q in resp.items] == (["update_jira"] if mode == "fv" else []) + asked
    else:
        assert not resp.applies and not resp.blocked and OPT_IN in (resp.reason or "")
        if "UTF-8" in commit:  # it looks like a key: only asking Jira says it is not one
            assert ("GET", "/rest/api/3/issue/UTF-8") in jira.log


@RC_AND_FINAL
@pytest.mark.parametrize("config", [{"project_key": "ABC"}, {}], ids=["project-key", "none"])
def test_applies_to_unreadable_commits_by_blocking_only_a_final_with_project_key(
    jira: FakeJira, tmp_path: Path, mode: str, version: str, config: dict[str, Any]
) -> None:
    resp = parse_questions(jc.questions(req(tmp_path, mode=mode, version=version, config=config)))  # not a git repository

    assert not resp.applies and resp.blocked is (mode == "fv" and bool(config)) and "commits" in (resp.reason or "")


@RC_AND_FINAL
@pytest.mark.parametrize("config", [{"project_key": "ABC"}, {}], ids=["project-key", "none"])
def test_unavailable_jira_blocks_only_a_final_with_project_key(
    jira: FakeJira, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, version: str, config: dict[str, Any]
) -> None:
    jira.down_after = 0  # every call answers 500
    root = one_commit(tmp_path, monkeypatch, "ABC-1 login")
    resp = parse_questions(jc.questions(req(root, mode=mode, version=version, config=config)))

    assert not resp.applies and "HTTP 500" in (resp.reason or "")
    assert resp.blocked is (mode == "fv" and bool(config))


def test_rc_questions_never_offer_to_skip_jira(jira: FakeJira, repo: Path) -> None:
    jira.add("ABC-2", "To Do")
    parsed = parse_questions(jc.questions({**req(repo, mode="rc", version="1.1.0-rc1"), "config": {}}))

    assert [(q.id, q.when) for q in parsed.items] == [("project_key", {}), ("issues", {})]
