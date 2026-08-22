# Contributing to caia-self-healer

This project is pre-1.0 (Alpha) and currently maintained by the core team
only. External PRs are welcome as issues/discussion for now; we'll open up
direct external contributions once the "Stable v1.0.0" milestone ships
(tracked in the repo milestones) and the public API (detection pattern
interface, `/safety/kill-switch` contract, `/manual-fire` contract) is
frozen.

## Development setup

```bash
git clone https://github.com/prakashgbid/caia-self-healer
cd caia-self-healer
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest tests/ -q
```

## Running locally

The service expects a handful of already-deployed infra pieces (Postgres,
Redis, Prometheus, Alertmanager, Docker socket) - see `ops/docker-compose.example.yml`
for a self-contained local stack, and `README.md` for the full env var
reference. Tests mock all external calls (Postgres/Redis/Kafka/Docker/HTTP)
so `pytest` never needs any of that running.

## Adding a new failure pattern

Patterns live in `app/patterns.py` as a `Pattern(id, description,
detect_interval_s, cooldown_s, destructive, requires_confirm, detect, fix)`
tuple registered in the `PATTERNS` list. `detect` and `fix` must be pure
code - no LLM calls anywhere in this path (see `README.md` "Why" section).
Add a corresponding test in `tests/test_selfheal.py`.

## Code style

`ruff` (config in `pyproject.toml`, line-length 100, target py311). Run
`ruff check .` before opening a PR.

## Commit / PR conventions

Conventional-commit-style subject lines preferred (`fix:`, `feat:`,
`docs:`, `test:`). Reference the relevant issue number. Keep PRs scoped -
one pattern, one bugfix, or one infra change per PR.

## Reporting bugs / requesting features

Use the issue templates. For security issues, see `SECURITY.md` instead
of opening a public issue.
