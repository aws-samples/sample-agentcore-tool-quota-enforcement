#!/usr/bin/env bash
set -euo pipefail

SCRIPTS_DIR="$(cd "$(dirname "$0")/scripts" && pwd)"

echo "╔══════════════════════════════════════════════════════════╗"
echo "║  Tool Quota Enforcement — Full Pipeline                  ║"
echo "╚══════════════════════════════════════════════════════════╝"
echo ""

run_step() {
  local name="$1" script="$2"
  echo "▶ $name"
  if ! bash "$script"; then
    echo "✗ FAILED: $name"
    exit 1
  fi
  echo ""
}

run_step "Step 1: Setup (create registry)" "$SCRIPTS_DIR/setup.sh"
run_step "Step 2: Deploy (CDK + register tool)" "$SCRIPTS_DIR/deploy.sh"
run_step "Step 3: Test (e2e quota enforcement)" "$SCRIPTS_DIR/test.sh"

echo "╔══════════════════════════════════════════════════════════╗"
echo "║  ✅ All steps completed successfully                     ║"
echo "╚══════════════════════════════════════════════════════════╝"
