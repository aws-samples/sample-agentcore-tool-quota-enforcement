"""EventBridge-triggered Lambda that validates quota metadata on registry records."""

import json
import logging
import os

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGISTRY_ARN = os.environ["REGISTRY_ARN"]
REGISTRY_ID = REGISTRY_ARN.rsplit("/", 1)[-1]
VALID_COST_TIERS = {"low", "medium", "high", "premium"}

client = boto3.client("bedrock-agentcore-control")


def handler(event, context):
    detail = event.get("detail", {})
    record_id = detail.get("registryRecordId")
    registry_id = detail.get("registryId", REGISTRY_ID)
    if not record_id:
        return

    try:
        record = client.get_registry_record(registryId=registry_id, recordId=record_id)
    except ClientError as e:
        logger.error(f"Failed to fetch record {record_id}: {e}")
        return

    content = record.get("descriptors", {}).get("custom", {}).get("inlineContent", "{}")
    try:
        metadata = json.loads(content) if content else {}
    except json.JSONDecodeError:
        metadata = {}

    errors = _validate(metadata)
    if errors:
        feedback = "Quota validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        client.update_registry_record_status(registryId=registry_id, recordId=record_id, status="REJECTED", statusReason=feedback[:1000])
        logger.info(f"REJECTED {record_id}: {feedback}")
    else:
        client.update_registry_record_status(registryId=registry_id, recordId=record_id, status="APPROVED", statusReason="Quota metadata valid")
        logger.info(f"APPROVED {record_id}")


def _validate(metadata: dict) -> list[str]:
    errors = []
    if "schema_version" not in metadata:
        errors.append("Missing: schema_version")
    quotas = metadata.get("quotas", {})
    if not quotas:
        errors.append("Missing: quotas")
    else:
        if not any(isinstance(t, dict) and t.get("calls_per_hour", 0) > 0 for t in quotas.values()):
            errors.append("At least one quota tier must have calls_per_hour > 0")
        for name, tier in quotas.items():
            if isinstance(tier, dict) and tier.get("burst_limit", 0) > tier.get("calls_per_hour", 0) > 0:
                errors.append(f"Tier '{name}': burst_limit > calls_per_hour")
    cost_tier = metadata.get("cost_tier")
    if not cost_tier:
        errors.append("Missing: cost_tier")
    elif cost_tier not in VALID_COST_TIERS:
        errors.append(f"Invalid cost_tier: '{cost_tier}'")
    return errors
