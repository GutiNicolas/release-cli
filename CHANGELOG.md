# Changelog

Earlier versions: see the [GitHub releases](https://github.com/GutiNicolas/release-cli/releases).

## 0.7.0 (2026-12-15)

- In a terminal, `release -rc`, `release -fv` and `release connectors run` show a live console: what is running, what finished, what was skipped and what failed, with elapsed times and the stages of a build or deploy when the connector sends them. A connector that succeeds leaves one line; a failure keeps its stages, its last lines and the command to resume. On a final, the review lists the risky answers first, and the closing shows the next step.
- Pipes, `--json`, `--quiet`, `--dry-run`, `NO_COLOR`, `CI` and `TERM=dumb` get exactly the output of 0.6.2. `NO_COLOR=1 release …` shows every line in a terminal.
- Connectors (protocol 1, all optional): `"progress": true` in the `run` request when the console is live, `@@release` snapshot lines on stderr, `caution` on questions, `next` in the `run` response, and the result keys `log_file`, `failed_stage` and `status: "SKIPPED"`. See [docs/connectors.md](docs/connectors.md).

## 0.6.2 (2026-12-15)

- `jira`: a release candidate lists the tickets in the commits since the last final, not only since the previous RC. A ticket whose commits shipped in an earlier RC of the series still moves to `rc_status` when that RC's deploy failed or was declined, or Jira was not set up yet. A ticket already at or past `rc_status` is left alone. `release notes` keeps its range (since the previous tag).

## 0.6.1 (2026-12-15)

- `release -h` lists what 0.6.0 added: `connectors status <tag> --json`, running the safe-deploy connector with `--only`, the Jira setup commands, and Cargo in the description.
