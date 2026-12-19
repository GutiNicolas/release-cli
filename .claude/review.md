# Review rules: release-cli

## Invariants (a violation is at least high)
- This repository is public: code, tests, docs, commits and PR text carry no real company, host, project key, app or
  workflow status. Examples use `ABC`, `DEMO`, `https://your-site.atlassian.net` and generic statuses
  ([0001](../docs/decisions/0001-jira-walks-a-status-path.md)).
- Protocol 1 stays compatible: a new request field is optional and a connector works without it; `applies: false` is
  a skip, `blocked: true` a failure ([0002](../docs/decisions/0002-run-details-for-agents.md)).
- Secrets come only from the secret store and never reach `result`, `prior`, logs, run state or `run_dir`.
- The `jira` walk never moves a ticket backwards, and on an RC moves tickets only after the deploy ended `SUCCESS`
  ([0001](../docs/decisions/0001-jira-walks-a-status-path.md)).
- A repository without `project_key` is never blocked by `jira` ([0001](../docs/decisions/0001-jira-walks-a-status-path.md)).
- Plain output (`PlainView`: pipes, `--json`, `--quiet`, `--dry-run`, `NO_COLOR`, `CI`) stays byte for byte; a change to
  `tests/golden/plain/` is a deliberate output change named in the PR ([0003](../docs/decisions/0003-live-console.md)).
- The live view never changes the chain or the exit code: a rendering error falls back to plain, it is paused around
  every `input()` and hook, connector text is stripped of control characters, and `next` is never saved in run state
  or `prior` ([0003](../docs/decisions/0003-live-console.md)).

## Where the design lives
- `docs/connectors.md` (protocol, built-in connectors), `docs/decisions/`.
