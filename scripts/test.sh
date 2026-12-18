#!/usr/bin/env bash
set -euo pipefail

# Quota configuration (must match deploy.sh values)
CALLS_PER_HOUR=5
BURST_LIMIT=2

echo "=== Test: Quota Enforcement E2E ==="

# Single source of truth for the test logic: cdk/scripts/test_quota.py
CALLS_PER_HOUR="$CALLS_PER_HOUR" BURST_LIMIT="$BURST_LIMIT" \
  python3 "$(cd "$(dirname "$0")/../cdk/scripts" && pwd)/test_quota.py"

echo "=== Test complete ==="
