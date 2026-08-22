# Security Policy

## Supported Versions

This project is pre-1.0 (Alpha). Only the latest tagged release receives
security fixes until the "Stable v1.0.0" milestone ships.

| Version | Supported |
| ------- | --------- |
| latest tag | yes |
| older tags | no |

## Reporting a Vulnerability

Please report security issues privately via GitHub's
[private vulnerability reporting](https://github.com/prakashgbid/caia-self-healer/security/advisories/new)
rather than a public issue. Include reproduction steps and impact assessment.
We aim to acknowledge reports within 5 business days.

## Scope notes for this service

`caia-self-healer` has real production capabilities on the deploying
operator's infrastructure: it can restart Docker containers, run `kubectl`
against a mounted kubeconfig, and is the source-of-truth host for the
Postgres-backed kill-switch API that other fleet services trust for
pause/resume state. Treat `/manual-fire`, `/safety/kill-switch/{name}`
(POST), and any destructive pattern's fix path as privileged operations -
this repo enforces a bearer-token auth dependency on them
(`SELFHEAL_MANUAL_FIRE_TOKEN`), and deployers MUST set it in production
(it fails open only if left unconfigured, which is intentional for local
dev and MUST NOT ship that way to prod).

Do not commit real Vault addresses, tokens, or webhook URLs when opening
issues or PRs that touch `entrypoint.sh` or `app/config.py`.
