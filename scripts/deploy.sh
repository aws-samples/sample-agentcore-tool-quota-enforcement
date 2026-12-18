#!/usr/bin/env bash
set -euo pipefail

CDK_DIR="$(cd "$(dirname "$0")/../cdk" && pwd)"
REGISTRY_ARN=$(cat "$(cd "$(dirname "$0")/.." && pwd)/.registry-arn")
# The value ends up in the CDK context and in Python as data, so check its shape first
[[ "$REGISTRY_ARN" =~ ^arn:aws[a-z-]*:agent-registry:[a-z0-9-]+:[0-9]{12}:registry/[A-Za-z0-9]+$ ]] \
  || { echo "Unexpected registry ARN: $REGISTRY_ARN" >&2; exit 1; }

# Quota for the sample Gateway target, per calling team (adjust these for your use case)
CALLS_PER_HOUR=5
BURST_LIMIT=2
COOLDOWN_SECONDS=30
COST_TIER="low"
# Demo exception: one team gets higher limits on this target (team = path segment after role/teams/)
OVERRIDE_TEAM="demo-other-team"
OVERRIDE_CALLS_PER_HOUR=20
OVERRIDE_BURST_LIMIT=5
OVERRIDE_COOLDOWN_SECONDS=10

echo "=== Deploy: CDK Stack + Target Registration ==="
echo "  Registry: $REGISTRY_ARN"
echo "  Quota:    ${CALLS_PER_HOUR} calls/hr, burst ${BURST_LIMIT}/min, cooldown ${COOLDOWN_SECONDS}s, cost tier ${COST_TIER}"

# Step 1: CDK deploy
echo ""
echo "[1/2] Deploying CDK stack..."
cd "$CDK_DIR"
npm install --silent 2>/dev/null
npx cdk deploy --require-approval never -c "registryArn=${REGISTRY_ARN}"
echo "  ✅ Stack deployed"

# Step 2: Register the target with its quota, wait for approval, add the demo override.
# Uses the same helpers as cdk/scripts/deploy.py.
echo ""
echo "[2/2] Registering the Gateway target and waiting for approval + search index..."
PYTHONPATH="$CDK_DIR/scripts" REGISTRY_ARN="$REGISTRY_ARN" \
  CALLS_PER_HOUR="$CALLS_PER_HOUR" BURST_LIMIT="$BURST_LIMIT" COOLDOWN_SECONDS="$COOLDOWN_SECONDS" COST_TIER="$COST_TIER" \
  OVERRIDE_TEAM="$OVERRIDE_TEAM" OVERRIDE_CALLS_PER_HOUR="$OVERRIDE_CALLS_PER_HOUR" \
  OVERRIDE_BURST_LIMIT="$OVERRIDE_BURST_LIMIT" OVERRIDE_COOLDOWN_SECONDS="$OVERRIDE_COOLDOWN_SECONDS" \
  python3 -c '
import os
import quota_registry as qr
env = os.environ
registry_id = env["REGISTRY_ARN"].rsplit("/", 1)[-1]
record_id = qr.register_target(registry_id, {
    "calls_per_hour": int(env["CALLS_PER_HOUR"]), "burst_limit": int(env["BURST_LIMIT"]),
    "cooldown_seconds": int(env["COOLDOWN_SECONDS"]), "cost_tier": env["COST_TIER"],
})
qr.submit_and_wait(registry_id, record_id)
print(f"  ✅ Record {record_id} approved and discoverable")
team = env["OVERRIDE_TEAM"]
qr.put_team_override(team, {
    "calls_per_hour": int(env["OVERRIDE_CALLS_PER_HOUR"]), "burst_limit": int(env["OVERRIDE_BURST_LIMIT"]),
    "cooldown_seconds": int(env["OVERRIDE_COOLDOWN_SECONDS"]),
})
print(f"  ✅ Override for {team} added")
'
echo ""
echo "=== Deploy complete ==="
