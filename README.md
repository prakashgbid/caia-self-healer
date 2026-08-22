# caia-self-healer

[![CI](https://github.com/prakashgbid/caia-self-healer/actions/workflows/ci.yml/badge.svg)](https://github.com/prakashgbid/caia-self-healer/actions/workflows/ci.yml)
[![Docker Build](https://github.com/prakashgbid/caia-self-healer/actions/workflows/docker-build.yml/badge.svg)](https://github.com/prakashgbid/caia-self-healer/actions/workflows/docker-build.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)

> **Alpha** — API stability not yet guaranteed. External contributions
> welcome after the "Stable v1.0.0" milestone (see [CONTRIBUTING.md](CONTRIBUTING.md)).

Code-first detection + auto-fix daemon for 10 known operational failure
patterns, plus a durable **Postgres-backed kill-switch API** that other
services in a fleet call over HTTP to check whether automated/destructive
operations are paused. No LLM anywhere in the detect/act loop -
`/diagnose-novel-failure` is the single optional LLM leaf, gated by a hard
cost cap enforced in code, not by the model.

Extracted from `caia-platform/apps/caia-self-healer` (CP-10, STOL-1140,
parent STOL-1034). Port `:9140`.

## Why

<!-- prose drafted via OpenRouter free-tier delegation (mandatory per
     task policy), code examples below hand-verified against app/ for
     API accuracy before commit -->

This project exists because operational failures in microservices platforms
are inevitable, and reactive fixes are often too slow or brittle. Code-first
detection avoids the unpredictability and cost of LLMs by using
deterministic, pattern-specific logic tailored to 10 common failure modes.
This approach ensures reliability, low latency, and zero hallucination
risk - critical for systems where false positives or expensive API calls
could compound issues. By hardcoding rules for patterns like container
crash-loops or expired tokens, the system acts as a precise sensor, not a
guess engine.

The kill-switch is durable by design because out-of-band coordination is
non-negotiable in production. Storing the switch state in Postgres ensures
it survives container restarts, host failures, or network partitions. Redis
caching adds speed without sacrificing safety: if the database or this
service is unreachable, callers default to "paused," preventing accidental
unplanned operations. File-based or in-memory solutions would risk data loss
or inconsistency during restarts, which is unacceptable when a single
service outage could cascade across a fleet.

Escalation logic exists to prevent automation from becoming a liability. If
a failure pattern repeats excessively, auto-fix disables itself for that
pattern and alerts a human via Discord instead of retrying forever. The
threshold (3 fires/hour by default) balances automation with human
oversight - too low risks noise, too high risks unchecked degradation.

## The kill-switch API (STOL-6987) - showcase feature

This is the part of the service other CAIA/fleet components depend on most:
a **durable, fail-safe kill switch** any number of independent services can
check before doing something risky (spawning agents, writing Jira tickets,
running destructive remediation, etc.).

**Why durable matters**: an earlier version of this pattern used a file
marker (`/tmp/autofactory.paused`) or in-memory flag. Both are wiped on
container recreate, image rebuild, or host reboot - exactly the moments a
kill switch is most likely to have been engaged for a real incident. The
Postgres-backed switch survives all of those. Redis is a 5-second TTL
read-through cache on top, so hot-path checks stay cheap; Postgres is
always the authority on a cache miss.

**Fail-safe, not fail-open**: if Postgres or Redis is unreachable, `GET`
callers (both the HTTP endpoint here and the `caia_safety.KillSwitch`
client library) treat the switch as **engaged** (paused), never as
disengaged. A broken database must never silently let dangerous automation
keep running.

### API

`GET /safety/kill-switch/{name}` - read the current state. No auth (safe to
poll from any internal service).

```bash
curl -s http://localhost:9140/safety/kill-switch/autofactory
```

```json
{
  "name": "autofactory",
  "enabled": false,
  "engaged_at": null,
  "engaged_by": null,
  "reason": null,
  "updated_at": "2026-08-22T08:40:00+00:00"
}
```

`POST /safety/kill-switch/{name}` - engage or release the switch. Requires
`Authorization: Bearer <SELFHEAL_MANUAL_FIRE_TOKEN>` (the same bearer token
that guards `/manual-fire` - this is a privileged, durable write).

```bash
curl -s -X POST http://localhost:9140/safety/kill-switch/autofactory \
  -H "Authorization: Bearer $SELFHEAL_MANUAL_FIRE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": true, "engaged_by": "prakash", "reason": "investigating runaway Jira loop"}'
```

```json
{
  "name": "autofactory",
  "enabled": true,
  "engaged_at": "2026-08-22T08:41:12+00:00",
  "engaged_by": "prakash",
  "reason": "investigating runaway Jira loop",
  "updated_at": "2026-08-22T08:41:12+00:00"
}
```

Request/response models: `KillSwitchWrite` (`enabled: bool`, `engaged_by:
str`, `reason: str = ""`) in, the `KillSwitchRow` dataclass (`name, enabled,
engaged_at, engaged_by, reason, updated_at`) out - see
`app/main.py::write_kill_switch` / `app/safety_service.py::KillSwitchRow`.

### Consuming it from another service

Any switch `name` is valid - this service creates the row on first read if
it doesn't exist yet (defaulting to `enabled=false`). The `caia-safety`
package ([prakashgbid/caia-safety](https://github.com/prakashgbid/caia-safety))
is the recommended client - it wraps this HTTP API with the same fail-safe
default:

```python
from caia_safety import KillSwitch

ks = KillSwitch(base_url="http://caia-self-healer:9140")
if ks.is_engaged("autofactory"):
    raise SystemExit("autofactory is paused - refusing to run")
```

Or call the HTTP API directly from any language:

```bash
if curl -sf http://caia-self-healer:9140/safety/kill-switch/autofactory | jq -e '.enabled == true' >/dev/null; then
  echo "paused - exiting"; exit 1
fi
```

Legacy compatibility: engaging the switch also writes a JSON marker to
the file path configured by `SELFHEAL_KILL_SWITCH_FILE` (atomic
write-and-rename), so pre-STOL-6987 consumers that still poll a file see a
consistent view. Postgres remains the single source of truth; the file
sync is best-effort and its failure never blocks the durable write.

## Other endpoints

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/healthz` | none | scheduler status, kill-switch state, pattern count |
| GET | `/metrics` | none | Prometheus exposition |
| GET | `/patterns` | none | per-pattern status: cooldown, disabled, fire counts |
| POST | `/manual-fire` | bearer | force-run a pattern's detect+fix now (or `dry_run`) |
| POST | `/diagnose-novel-failure` | none | the one sanctioned LLM leaf, hard cost-capped |

## Detection patterns

10 patterns registered in `app/patterns.py` covering container
crash-loops, `/readyz` probes returning 503, disk pressure, expired
Cloudflare Access tokens, and related fleet-health conditions. Each pattern
declares `detect_interval_s`, `cooldown_s`, whether its fix is
`destructive`, and whether it `requires_confirm` (never auto-fixed, only
alerts). See `app/patterns.py` for the full registry and
`GET /patterns` for live status.

## Install

```bash
pip install "caia-self-healer @ git+https://github.com/prakashgbid/caia-self-healer@v0.1.0"
```

(PyPI trusted publishing is not yet enabled for this repo - see repo
variables. Docker images are published to GHCR on every tag - see below.)

## Run with Docker

```bash
docker pull ghcr.io/prakashgbid/caia-self-healer:v0.1.0
```

Or build locally:

```bash
docker build -t caia-self-healer:local .
```

Minimal standalone stack (Postgres + Redis + the service, exercises the
full kill-switch API without any other fleet infra):

```bash
docker compose -f docker-compose.example.yml up -d
curl -s localhost:9140/healthz
```

For the stolution production wiring (Vault AppRole secret injection,
Traefik, existing Prometheus/Alertmanager/Kafka), see
`ops/docker-compose.stolution.yml`.

## Configuration

All settings are env vars with the `SELFHEAL_` prefix (see
`app/config.py` for the full list and defaults). Secrets
(`SELFHEAL_DB_PASSWORD`, `SELFHEAL_DISCORD_WEBHOOK_URL`,
`SELFHEAL_OPENROUTER_API_KEY`, `SELFHEAL_GITHUB_TOKEN`,
`SELFHEAL_SAFETY_REDIS_PASSWORD`) are never hardcoded - `entrypoint.sh`
fetches them from HashiCorp Vault via AppRole at container start if
`VAULT_ROLE_ID`/`VAULT_SECRET_ID` are set, otherwise falls back to
whatever `SELFHEAL_*` env vars are already present (useful for
`docker-compose.example.yml`/local dev).

Key settings:

| Var | Default | Purpose |
| --- | --- | --- |
| `SELFHEAL_SAFETY_PG_DSN` | `postgresql://stolution:{password}@host.docker.internal:5432/orch` | kill-switch source of truth |
| `SELFHEAL_SAFETY_REDIS_URL` | `redis://stolution-redis:6379/13` | kill-switch read-through cache |
| `SELFHEAL_SAFETY_CACHE_TTL_SECONDS` | `5` | cache TTL |
| `SELFHEAL_MANUAL_FIRE_TOKEN` | `""` (open) | bearer token for `/manual-fire` and `POST /safety/kill-switch` - **set this in production** |
| `SELFHEAL_DEFAULT_COOLDOWN_SECONDS` | `900` | don't re-fix same pattern within this window |
| `SELFHEAL_ESCALATION_WINDOW_SECONDS` / `SELFHEAL_ESCALATION_FIRE_THRESHOLD` | `3600` / `3` | disable auto-fix + alert after N fires in the window |
| `SELFHEAL_LLM_COST_CAP_USD_PER_HOUR` | `0.50` | hard cap on `/diagnose-novel-failure` spend, enforced in code |

## Development

```bash
git clone https://github.com/prakashgbid/caia-self-healer
cd caia-self-healer
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest tests/ -q --cov=app
ruff check .
```

Tests mock every external dependency (Postgres, Redis, Kafka, Docker,
Alertmanager, Discord) - no live infra required to run the suite.

## Dependencies on other extracted CAIA packages

Per the reuse doctrine, this service consumes rather than reimplements:

- [`caia-discord-alert`](https://github.com/prakashgbid/caia-discord-alert) - escalation Discord posts (`app/integrations.py::discord_direct`).
- [`caia-safety`](https://github.com/prakashgbid/caia-safety) - the recommended **client** for consuming this service's kill-switch API from elsewhere in a fleet (this repo is the *host*, not a consumer, of that API).

## License

Apache-2.0 - see [LICENSE](LICENSE).
