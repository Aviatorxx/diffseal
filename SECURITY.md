# Security Policy

## Design guarantees

- **Zero network access**: `diffseal` performs zero HTTP/DNS calls, sends no telemetry, and never uploads datasets, hashes, or diffs anywhere.
- **Zero third-party dependencies**: runs exclusively on the Python 3.9+ standard library to minimize supply-chain surface.
- **No code execution of inspected targets**: datasets are parsed strictly via `json` / `csv`, and git diffs are inspected as plain text; untrusted files are never imported or `eval`ed.
- **Conflict-safe hook and skill installation**: both `install.sh` and `diffseal hook install` refuse to overwrite existing unrelated files unless `--backup` is explicitly supplied.

## Threat model and boundaries

`diffseal` is a deterministic integrity gate, not an OS sandbox:

- A coding agent with full shell write permissions inside the same workspace can theoretically bypass or `chmod +w` local files unless verification is executed by an external runner (e.g. CI, a separate read-only process, or a user-controlled hook).
- For highest assurance on critical datasets or eval suites, seal manifests before handing control to an agent and re-run `diffseal verify` in a clean check step or CI job.

## Reporting a vulnerability

Please open a private security advisory on GitHub or report via the repository Issues page without posting sensitive proprietary data.
