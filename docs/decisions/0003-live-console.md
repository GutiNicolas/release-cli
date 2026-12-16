# 0003. A live console for people, today's plain output for scripts and agents

- Date: 2026-12-15
- Status: accepted
- Applies to: release-cli (`release -rc`, `release -fv`, `release connectors run`) and every connector (protocol 1)

## Context
Whoever runs a release in a terminal had to read connector logs line by line to know what was running, what finished,
what failed and what to do next. Scripts and agents read the same output and depend on it as it is.

## Decision
- **Two views, one seam.** `PlainView` prints today's text byte for byte; `LiveView` is new. The view is chosen once
  per run, in `release_cli/view.py`.
- **Live only when** stdout and stderr are both terminals, stdout is UTF-8, `TERM` is set and not `dumb`, and none of
  `--json`, `--quiet`, `--dry-run`, `NO_COLOR` or `CI` applies. `--json` swaps `sys.stdout` for stderr, so the mode
  flags are checked before the terminal. `NO_COLOR=1` is the way to see every line; there is no new flag.
- **Plain ANSI, no library.** release-cli has no runtime dependencies and only one connector runs at a time, so one
  small live block is enough.
- **Stage progress is structured, optional and on stderr.** release-cli is public and can't parse a private
  connector's text, and stdout is read whole at exit. The `run` request asks for it (`"progress": true`) only when the
  view is live, so plain output needs no change from any connector.
- **A connector that succeeds leaves one line**; its stages show only while it runs. A failure keeps the stages, the
  failed one in red, the last stderr lines and the log path.
- **Connectors say what is risky and what comes next** (`caution` on a question, `next` in the `run` response), since
  release-cli can't infer which defaults are risky. Confirming a final stays an explicit `y`. `next` is shown only in
  the live closing and is never saved in the run state or `prior`, because it goes stale.
- **"Pushed" is its own line**: the header prints before the push, so it can't say the tags are pushed.
- **No new log file.** Connector stderr on disk would be a new place for secrets; a failure shows `stderr_tail`.

## Options considered
- A terminal UI library: a new dependency for every install, slower startup, and more than one live block is never
  needed.
- Parsing each connector's log lines: couples public code to private text that changes without notice.
- A `--live` / `--plain` flag: the terminal and the existing flags already say which one is wanted.

## Consequences
The protocol additions (`progress`, `@@release` snapshots, `caution`, `next`, and the result keys `log_file`,
`failed_stage`, `status: "SKIPPED"`) are documented in `docs/connectors.md` ("Optional additions"). Older connectors
and older release-cli versions ignore them.

## Enforcement
- Invariants in `.claude/review.md`.
- `tests/test_plain_golden.py` with `tests/golden/plain/` pins the plain output of every scenario, both streams.
- `tests/test_live.py` (gate, frames, sanitising), `tests/test_live_view.py` (live release view),
  `tests/test_connectors_contract.py` and `tests/test_protocol_questions.py` (protocol additions).
