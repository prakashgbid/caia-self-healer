#!/bin/sh
# Fetches secrets from Vault at container start (per all-credentials-in-vault
# hard rule - nothing hardcoded in image/env/compose). Only the AppRole
# role_id/secret_id bootstrap pair may be passed as env (the documented
# bootstrap exception); every other secret is resolved here.
set -eu

if [ -n "${VAULT_ROLE_ID:-}" ] && [ -n "${VAULT_SECRET_ID:-}" ]; then
  TOKEN=$(curl -sk --request POST \
    --data "{\"role_id\":\"${VAULT_ROLE_ID}\",\"secret_id\":\"${VAULT_SECRET_ID}\"}" \
    "${SELFHEAL_VAULT_ADDR:-http://stolution-vault:8200}/v1/auth/approle/login" \
    | python3 -c 'import json,sys;print(json.load(sys.stdin)["auth"]["client_token"])' 2>/dev/null || true)

  if [ -n "$TOKEN" ]; then
    fetch() {
      curl -sk -H "X-Vault-Token: $TOKEN" \
        "${SELFHEAL_VAULT_ADDR:-http://stolution-vault:8200}/v1/secret/data/stolution/prod/$1" \
        | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['data']['data'].get('$2',''))" 2>/dev/null || true
    }
    export SELFHEAL_DB_PASSWORD="$(fetch database password)"
    export SELFHEAL_DISCORD_WEBHOOK_URL="$(fetch webhooks/factory-alerts url)"
    export SELFHEAL_OPENROUTER_API_KEY="$(fetch openrouter api_key)"
    export SELFHEAL_GITHUB_TOKEN="$(fetch github-admin token)"
    export SELFHEAL_SAFETY_REDIS_PASSWORD="$(fetch cache password)"
  else
    echo "WARN: vault approle login failed - starting with whatever SELFHEAL_* env vars are already set" >&2
  fi
else
  echo "WARN: VAULT_ROLE_ID/VAULT_SECRET_ID not set - skipping Vault fetch, using existing env" >&2
fi

exec "$@"
