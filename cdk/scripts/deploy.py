#!/usr/bin/env python3
"""
Deploy script: creates the Agent Registry, deploys the CDK stack,
and registers a sample tool with quota metadata. Run once.

Usage: python3 scripts/deploy.py
"""

import json
import subprocess
import sys
import time

import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
REGISTRY_NAME = "tool-quota-registry"
RECORD_NAME = "greet-tool"

# Quota configuration (adjust these for your use case)
CALLS_PER_HOUR = 5
BURST_LIMIT = 2
COOLDOWN_SECONDS = 30
COST_TIER = "low"

ctrl = boto3.client("bedrock-agentcore-control", region_name=REGION)


def main():
    print("=" * 60)
    print("  Tool Quota Enforcement — Deployment")
    print("=" * 60)

    # Step 1: Create or find the Agent Registry
    print("\n[1/4] Creating Agent Registry...")
    registry_arn, registry_id = create_registry()
    print(f"  ✅ Registry: {registry_arn}")

    # Step 2: CDK deploy
    print("\n[2/4] Deploying CDK stack...")
    run_cdk_deploy(registry_arn)
    print("  ✅ Stack deployed")

    # Step 3: Register sample tool with quota metadata
    print("\n[3/4] Registering sample tool with quota metadata...")
    record_id = register_tool(registry_id)
    print(f"  ✅ Record: {record_id}")

    # Step 4: Submit for approval — validator Lambda auto-approves valid metadata
    print("\n[4/4] Submitting for approval (validator Lambda will approve)...")
    wait_for_approval(registry_id, record_id)
    print("  ✅ Record approved and discoverable")

    print("\n" + "=" * 60)
    print("  Deployment complete!")
    print("  Run: npm test  (or: python3 scripts/test_quota.py)")
    print("=" * 60)


def create_registry() -> tuple[str, str]:
    try:
        resp = ctrl.create_registry(
            name=REGISTRY_NAME,
            description="Registry for tools with quota metadata enforcement",
            authorizerType="AWS_IAM",
            approvalConfiguration={"autoApproval": False},
        )
        return resp["registryArn"], resp["registryArn"].rsplit("/", 1)[-1]
    except ClientError as e:
        if "ConflictException" in str(type(e)):
            for r in ctrl.list_registries().get("registries", []):
                if r["name"] == REGISTRY_NAME:
                    return r["registryArn"], r["registryArn"].rsplit("/", 1)[-1]
        raise


def run_cdk_deploy(registry_arn: str):
    result = subprocess.run(
        ["npx", "cdk", "deploy", "--require-approval", "never", "-c", f"registryArn={registry_arn}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(result.stdout[-2000:] if result.stdout else "")
        print(result.stderr[-1000:] if result.stderr else "")
        sys.exit(1)


def register_tool(registry_id: str) -> str:
    quota_metadata = json.dumps({
        "schema_version": "1.0",
        "quotas": {
            "standard": {"calls_per_hour": CALLS_PER_HOUR, "burst_limit": BURST_LIMIT, "cooldown_seconds": COOLDOWN_SECONDS}
        },
        "cost_tier": COST_TIER,
        "tool_quotas": {
            "greet": {"calls_per_hour": CALLS_PER_HOUR, "burst_limit": BURST_LIMIT}
        },
    })

    # Check if record already exists
    try:
        records = ctrl.list_registry_records(registryId=registry_id).get("registryRecords", [])
        for r in records:
            if r["name"] == RECORD_NAME:
                return r["recordId"]
    except ClientError:
        pass

    resp = ctrl.create_registry_record(
        registryId=registry_id,
        name=RECORD_NAME,
        description=f"Greet tool with quota enforcement ({CALLS_PER_HOUR} calls/hr, burst {BURST_LIMIT}/min)",
        descriptorType="CUSTOM",
        descriptors={"custom": {"inlineContent": quota_metadata}},
    )
    time.sleep(2)
    return resp["recordArn"].rsplit("/", 1)[-1]


def wait_for_approval(registry_id: str, record_id: str, timeout: int = 30):
    """Submit record for approval and wait for validator Lambda to approve it."""
    try:
        ctrl.submit_registry_record_for_approval(registryId=registry_id, recordId=record_id)
    except ClientError:
        pass  # May already be submitted or already approved

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            record = ctrl.get_registry_record(registryId=registry_id, recordId=record_id)
            status = record.get("status")
            if status == "APPROVED":
                _wait_for_search_index(registry_id)
                return
            if status == "REJECTED":
                reason = record.get("statusReason", "unknown")
                print(f"  ❌ Validator rejected: {reason}")
                sys.exit(1)
        except ClientError:
            pass
        time.sleep(3)

    print("  ⚠️  Timed out waiting for validator approval (check EventBridge/Lambda logs)")
    sys.exit(1)


def _wait_for_search_index(registry_id: str, timeout: int = 90):
    """Poll until the record is discoverable via search."""
    import boto3 as _boto3
    rt = _boto3.client("bedrock-agentcore", region_name=REGION)
    print("  ⏳ Waiting for search index...", end="", flush=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            resp = rt.search_registry_records(registryIds=[registry_id], searchQuery="greet", maxResults=1)
            if resp.get("registryRecords"):
                print(" ready")
                return
        except ClientError:
            pass
        print(".", end="", flush=True)
        time.sleep(5)
    print(" (timed out, test may need a second run)")


if __name__ == "__main__":
    main()
