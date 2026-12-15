# Changelog

Earlier versions: see the [GitHub releases](https://github.com/GutiNicolas/release-cli/releases).

## 0.6.2 (2026-12-15)

- `jira`: a release candidate lists the tickets in the commits since the last final, not only since the previous RC. A ticket whose commits shipped in an earlier RC of the series still moves to `rc_status` when that RC's deploy failed or was declined, or Jira was not set up yet. A ticket already at or past `rc_status` is left alone. `release notes` keeps its range (since the previous tag).

## 0.6.1 (2026-12-15)

- `release -h` lists what 0.6.0 added: `connectors status <tag> --json`, running the safe-deploy connector with `--only`, the Jira setup commands, and Cargo in the description.
