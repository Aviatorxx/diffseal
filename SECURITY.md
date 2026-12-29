# Security Policy

## Design guarantees

- **Zero network access**: `diffseal` performs zero HTTP/DNS calls, sends no telemetry, and never uploads datasets, hashes, diffs, or signing keys anywhere.
- **Zero third-party dependencies**: runs exclusively on the Python 3.9+ standard library to eliminate supply-chain risk.
- **Zero code execution of inspected targets**: datasets are parsed strictly via `json` (`JSONDecoder.raw_decode`) and `csv`; Python test files are inspected with `ast.parse` only (never imported or `eval`ed); git diffs are read as plain text.
- **Conflict-safe installation**: both `install.sh` and `diffseal hook install` refuse to overwrite existing unrelated files unless `--backup` is explicitly supplied.
- **Fail-closed Git & Claude hooks**: missing CLI binaries or malformed/tampered manifests fail closed (`EXIT 1` / `EXIT 2`) rather than silently passing.

## Threat model & trust-anchor hardening

`diffseal` is a deterministic verification gate, not an OS sandbox:

- **Local workspace boundary**: an agent with unrestricted shell write permissions inside the same workspace could theoretically modify local hooks or re-seal an unsigned manifest (`seal --force`).
- **Cryptographic trust anchor (v1.4.0+)**:
  1. Store the seal outside the agent's writable workspace via `DIFFSEAL_MANIFEST=/readonly/path/manifest.json`.
  2. Sign manifests with HMAC-SHA256 using `DIFFSEAL_SIGNING_KEY` or a read-only `DIFFSEAL_SIGNING_KEY_FILE` (verified in constant time via `hmac.compare_digest`; keys are never printed or logged).
  3. Run `diffseal verify --require-signature` and `diffseal diff audit --base origin/main` in an external CI job (`diffseal hook print --target github-ci`). Even if a local agent tampers with data and re-runs `seal --force` without the secret key, CI rejects it with `MANIFEST_SIGNATURE_INVALID`.

## Supported versions

| Version | Supported |
| --- | --- |
| `1.4.x` (schema v4, compat v1–v3) | Yes |
| `< 1.4.0` | Upgrade recommended |

## Reporting a vulnerability

Please use GitHub Security Advisories on [Aviatorxx/diffseal](https://github.com/Aviatorxx/diffseal/security/advisories) or open an issue without posting sensitive proprietary data or secrets.
