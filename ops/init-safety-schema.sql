-- Minimal schema for the STOL-6987 durable kill-switch, for local dev via
-- docker-compose.example.yml. Production deployments should manage this
-- via the platform's normal migration tooling.
CREATE SCHEMA IF NOT EXISTS safety;

CREATE TABLE IF NOT EXISTS safety.kill_switch (
    name        text PRIMARY KEY,
    enabled     boolean NOT NULL DEFAULT false,
    engaged_at  timestamptz,
    engaged_by  text,
    reason      text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- app/safety_service.py's set_kill_switch() relies on updated_at reflecting
-- the moment of the last write (it's returned to callers as the row's
-- freshness signal); a DEFAULT only fires on INSERT, so bump it on every
-- UPDATE too.
CREATE OR REPLACE FUNCTION safety.bump_kill_switch_updated_at()
RETURNS trigger AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_kill_switch_updated_at ON safety.kill_switch;
CREATE TRIGGER trg_kill_switch_updated_at
    BEFORE UPDATE ON safety.kill_switch
    FOR EACH ROW
    EXECUTE FUNCTION safety.bump_kill_switch_updated_at();
