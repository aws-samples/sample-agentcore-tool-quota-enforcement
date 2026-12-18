"""Shared helpers for the sample's Agent Registry setup.

The registry holds one record per AgentCore Gateway target. The record is named exactly
like the Gateway target, describes the target's MCP server and tools in its mcpServer
descriptor, and carries the target's quota as custom metadata:

  calls_per_hour     "100"   required; "0" means unlimited
  burst_limit        "20"    optional; absent or "0" means no burst limit
  cooldown_seconds   "30"    optional; retry_after_seconds returned on an hourly denial
  cost_tier          "low"   required; low | medium | high | premium

Custom metadata values are strings (up to 128 characters) and every field must be
declared in the registry's custom metadata schema, which this module creates.
"""

import json
import os
import sys
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", os.environ.get("CDK_DEFAULT_REGION", "us-east-1"))
REGISTRY_NAME = "tool-quota-registry"
STACK_NAME = "ToolQuotaStack"

# The Gateway target the sample governs. Must match gatewayTargetName in cdk/lib/tool-quota-stack.ts.
TARGET_NAME = "sample-tool-target"
TOOL_SCHEMA = Path(__file__).resolve().parent.parent / "lambda" / "sample_tool" / "tool-schema.json"

QUOTA_FIELDS = ("calls_per_hour", "burst_limit", "cooldown_seconds", "cost_tier")
METADATA_SCHEMA = {
    "type": "object",
    "title": "Tool quota",
    "description": "Quota for the AgentCore Gateway target this record describes, per calling team",
    "properties": {field: {"type": "string"} for field in QUOTA_FIELDS},
}

ctrl = boto3.client("agent-registry-control", region_name=REGION)
discovery = boto3.client("agent-registry", region_name=REGION)


def ensure_registry() -> tuple[str, str]:
    """Create the registry (manual approval, quota metadata schema), or reuse it. Returns (arn, id)."""
    for r in ctrl.list_registries().get("registries", []):
        if r["name"] == REGISTRY_NAME:
            arn = r["registryArn"]
            _ensure_schema(arn.rsplit("/", 1)[-1])
            return arn, arn.rsplit("/", 1)[-1]
    arn = ctrl.create_registry(
        name=REGISTRY_NAME,
        description="Registry of AgentCore Gateway targets and their tool quotas",
        discoveryConfiguration={"authorizerType": "AWS_IAM"},
        approvalConfiguration={"autoApprovalRules": []},
        customMetadataSchemaConfiguration={"defaultSchema": json.dumps(METADATA_SCHEMA)},
    )["registryArn"]
    registry_id = arn.rsplit("/", 1)[-1]
    _wait(lambda: ctrl.get_registry(registryId=registry_id)["status"] != "CREATING", 120, "registry to be ready")
    return arn, registry_id


def _ensure_schema(registry_id: str):
    """Add the quota fields to an existing registry's schema (fields can be added, never removed)."""
    config = ctrl.get_registry(registryId=registry_id).get("customMetadataSchemaConfiguration") or {}
    current = json.loads(config["defaultSchema"]) if config.get("defaultSchema") else {"type": "object", "properties": {}}
    missing = [f for f in QUOTA_FIELDS if f not in current.get("properties", {})]
    if not missing:
        return
    current.setdefault("properties", {}).update({f: {"type": "string"} for f in missing})
    config = {**config, "defaultSchema": json.dumps(current)}
    ctrl.update_registry(registryId=registry_id, customMetadataSchemaConfiguration={"optionalValue": config})
    print(f"  Added quota fields to the registry schema: {', '.join(missing)}")


def target_descriptors(target: str = TARGET_NAME) -> dict:
    """mcpServer descriptor: server definition plus the tools from the target's tool schema."""
    server = {"name": f"io.example/{target}", "description": "Sample greet tool behind AgentCore Gateway",
              "version": "1.0.0"}
    tools = {"tools": json.loads(TOOL_SCHEMA.read_text())}
    return {"mcpServer": {"data": json.dumps(server), "dataSchemaVersion": "2025-12-11",
                          "additionalData": {"tools": {"data": json.dumps(tools), "dataSchemaVersion": "2025-11-25"}}}}


def register_target(registry_id: str, quota: dict, target: str = TARGET_NAME) -> str:
    """Create the target's MCP record with its quota, or update the quota of an existing record.

    Returns the record ID. A new or changed record is left in DRAFT for submit_and_wait().
    """
    metadata = {k: str(v) for k, v in quota.items() if v is not None}
    for r in _list_records(registry_id):
        if r["name"] == target:
            record = ctrl.get_registry_record(registryId=registry_id, recordId=r["recordId"])
            if record.get("customMetadata") != metadata:
                # Editing an approved record creates a new DRAFT revision; the approved one stays in force.
                ctrl.update_registry_record(registryId=registry_id, recordId=r["recordId"],
                                            customMetadata={"optionalValue": metadata})
                _wait_status(registry_id, r["recordId"], ("DRAFT",))
            return r["recordId"]
    record_id = ctrl.create_registry_record(
        registryId=registry_id, name=target, recordType="MCP",
        description=f"AgentCore Gateway target {target} and its tool quota",
        descriptors=target_descriptors(target), customMetadata=metadata,
    )["recordArn"].rsplit("/", 1)[-1]
    status = _wait_status(registry_id, record_id, ("DRAFT",))
    if status != "DRAFT":
        sys.exit(f"  ❌ Record creation failed: {status}")
    return record_id


def submit_and_wait(registry_id: str, record_id: str, target: str = TARGET_NAME, timeout: int = 60):
    """Submit the record, wait for the validator to approve it, then for search to serve it."""
    record = ctrl.get_registry_record(registryId=registry_id, recordId=record_id)
    expected = record.get("customMetadata")
    if record["status"] == "DRAFT":
        ctrl.submit_registry_record_for_approval(registryId=registry_id, recordId=record_id)
    status = _wait_status(registry_id, record_id, ("APPROVED", "REJECTED"), timeout)
    if status == "REJECTED":
        reason = ctrl.get_registry_record(registryId=registry_id, recordId=record_id).get("statusReason", "unknown")
        sys.exit(f"  ❌ Validator rejected the record: {reason}")
    if status != "APPROVED":
        sys.exit("  ❌ Timed out waiting for the validator (check the EventBridge rule and validator logs)")
    print("  ⏳ Waiting for the search index...", end="", flush=True)
    deadline = time.time() + 90
    while time.time() < deadline:
        # After an edit, search keeps serving the previous approved revision until indexing completes
        hit = find_target_record(registry_id, target)
        if hit and hit.get("customMetadata") == expected:
            print(" ready")
            return
        print(".", end="", flush=True)
        time.sleep(5)
    print(" (timed out; the test may need a second run)")


def find_target_record(registry_id: str, target: str) -> dict | None:
    """Exact lookup, as the interceptor does it: name == target, record type MCP or AGENT."""
    hits = discovery.search_discoverable_registry_records(
        registryIds=[registry_id], searchQuery=target, maxResults=1,
        filters={"$and": [{"name": {"$eq": target}}, {"recordType": {"$in": ["MCP", "AGENT"]}}]},
    ).get("registryRecords", [])
    return hits[0] if hits and hits[0].get("name") == target else None


def stack_outputs() -> dict:
    stacks = boto3.client("cloudformation", region_name=REGION).describe_stacks(StackName=STACK_NAME)["Stacks"]
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}


def put_team_override(team: str, limits: dict, target: str = TARGET_NAME):
    """Write a per-team exception for one target to the TeamQuotaOverrides table."""
    table = boto3.resource("dynamodb", region_name=REGION).Table(stack_outputs()["OverrideTable"])
    table.put_item(Item={"team_id": team, "target_name": target, **limits})


def _list_records(registry_id: str) -> list:
    try:
        return ctrl.list_registry_records(registryId=registry_id).get("registryRecords", [])
    except ClientError:
        return []


def _wait_status(registry_id: str, record_id: str, want: tuple, timeout: int = 90) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = ctrl.get_registry_record(registryId=registry_id, recordId=record_id)["status"]
        if status in want or status.endswith("FAILED"):
            return status
        time.sleep(3)
    return status


def _wait(check, timeout: int, what: str):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(3)
    sys.exit(f"  ❌ Timed out waiting for {what}")
