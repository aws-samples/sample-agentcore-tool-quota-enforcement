#!/usr/bin/env python3
"""
Deploy script: creates the Agent Registry, deploys the CDK stack, registers the
sample Gateway target with its quota, and adds a demo team override. Run once.

Usage: python3 scripts/deploy.py
"""

import subprocess
import sys

import quota_registry as qr

# Quota for the sample Gateway target, per calling team (adjust these for your use case)
CALLS_PER_HOUR = 5
BURST_LIMIT = 2
COOLDOWN_SECONDS = 30
COST_TIER = "low"

# Demo exception: one team gets higher limits on this target (team = path segment after role/teams/)
OVERRIDE_TEAM = "demo-other-team"
OVERRIDE_LIMITS = {"calls_per_hour": 20, "burst_limit": 5, "cooldown_seconds": 10}


def main():
    print("=" * 60)
    print("  Tool Quota Enforcement — Deployment")
    print("=" * 60)

    print("\n[1/4] Creating Agent Registry...")
    registry_arn, registry_id = qr.ensure_registry()
    print(f"  ✅ Registry: {registry_arn}")

    print("\n[2/4] Deploying CDK stack...")
    run_cdk_deploy(registry_arn)
    print("  ✅ Stack deployed")

    print(f"\n[3/4] Registering Gateway target '{qr.TARGET_NAME}' with its quota...")
    record_id = qr.register_target(registry_id, {
        "calls_per_hour": CALLS_PER_HOUR, "burst_limit": BURST_LIMIT,
        "cooldown_seconds": COOLDOWN_SECONDS, "cost_tier": COST_TIER,
    })
    print(f"  ✅ Record: {record_id}")
    print("  Submitting for approval (the validator Lambda approves valid quotas)...")
    qr.submit_and_wait(registry_id, record_id)
    print("  ✅ Record approved and discoverable")

    print(f"\n[4/4] Adding demo override for team '{OVERRIDE_TEAM}'...")
    qr.put_team_override(OVERRIDE_TEAM, OVERRIDE_LIMITS)
    print(f"  ✅ {OVERRIDE_TEAM}: {OVERRIDE_LIMITS['calls_per_hour']} calls/hr, burst {OVERRIDE_LIMITS['burst_limit']}/min")

    print("\n" + "=" * 60)
    print("  Deployment complete!")
    print("  Run: npm test  (or: python3 scripts/test_quota.py)")
    print("=" * 60)


def run_cdk_deploy(registry_arn: str):
    result = subprocess.run(
        ["npx", "cdk", "deploy", "--require-approval", "never", "-c", f"registryArn={registry_arn}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(result.stdout[-2000:] if result.stdout else "")
        print(result.stderr[-1000:] if result.stderr else "")
        sys.exit(1)


if __name__ == "__main__":
    main()
