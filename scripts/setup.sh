#!/usr/bin/env bash
set -euo pipefail

echo "=== Setup: Creating Agent Registry ==="

# Single source of truth for the registry and its quota metadata schema: cdk/scripts/quota_registry.py
SCRIPTS_DIR="$(cd "$(dirname "$0")/../cdk/scripts" && pwd)"
# The registry ARN is handed to deploy.sh through a file in the repo (not a shared /tmp path)
ARN_FILE="$(cd "$(dirname "$0")/.." && pwd)/.registry-arn"
PYTHONPATH="$SCRIPTS_DIR" ARN_FILE="$ARN_FILE" python3 -c '
import os
import quota_registry as qr
arn, _ = qr.ensure_registry()
print(f"  Registry: {arn}")
with open(os.environ["ARN_FILE"], "w") as f:
    f.write(arn)
'
echo "=== Setup complete ==="
