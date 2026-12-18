"""EventBridge-triggered Lambda that validates the quota on submitted Gateway target records."""

import logging
import os

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

REGISTRY_ARN = os.environ["REGISTRY_ARN"]
REGISTRY_ID = REGISTRY_ARN.rsplit("/", 1)[-1]
VALID_COST_TIERS = {"low", "medium", "high", "premium"}
TARGET_RECORD_TYPES = {"MCP", "AGENT"}

client = boto3.client("agent-registry-control")


def handler(event, context):
    detail = event.get("detail", {})
    record_id = detail.get("registryRecordId")
    registry_id = detail.get("registryId", REGISTRY_ID)
    if not record_id:
        return
    if registry_id not in (REGISTRY_ID, REGISTRY_ARN):
        # The rule only matches this registry; this keeps the function safe if it is reused.
        logger.info(f"Ignoring record {record_id} from another registry: {registry_id}")
        return

    try:
        # Returns the latest revision, which is the one waiting for approval
        record = client.get_registry_record(registryId=registry_id, recordId=record_id)
    except ClientError as e:
        logger.error(f"Failed to fetch record {record_id}: {e}")
        return

    errors = _validate(record)
    if errors:
        feedback = "Quota validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        client.update_registry_record_status(registryId=registry_id, recordId=record_id, status="REJECTED", statusReason=feedback[:1000])
        logger.info(f"REJECTED {record_id}: {feedback}")
    else:
        client.update_registry_record_status(registryId=registry_id, recordId=record_id, status="APPROVED", statusReason="Quota metadata valid")
        logger.info(f"APPROVED {record_id}")


def _validate(record: dict) -> list[str]:
    errors = []
    if record.get("recordType") not in TARGET_RECORD_TYPES:
        errors.append(f"Record type must be one of {sorted(TARGET_RECORD_TYPES)} (one record per Gateway target)")
    metadata = record.get("customMetadata") or {}

    def number(field, required=False):
        value = metadata.get(field)
        if value is None or value == "":
            if required:
                errors.append(f"Missing: {field}")
            return None
        if not (str(value).isascii() and str(value).isdecimal()):
            errors.append(f"{field} must be a whole number of 0 or more, got '{value}'")
            return None
        return int(value)

    calls_per_hour = number("calls_per_hour", required=True)
    burst_limit = number("burst_limit")
    number("cooldown_seconds")
    if calls_per_hour and burst_limit and burst_limit > calls_per_hour:
        errors.append("burst_limit > calls_per_hour")
    cost_tier = metadata.get("cost_tier")
    if not cost_tier:
        errors.append("Missing: cost_tier")
    elif cost_tier not in VALID_COST_TIERS:
        errors.append(f"Invalid cost_tier: '{cost_tier}' (expected one of {sorted(VALID_COST_TIERS)})")
    return errors
