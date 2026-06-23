"""Gateway REQUEST interceptor that enforces tool usage quotas."""

import json
import logging
import os
import time
from datetime import datetime, timezone, timedelta

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

COUNTER_TABLE = os.environ["COUNTER_TABLE"]
REGISTRY_ARN = os.environ["REGISTRY_ARN"]
CACHE_TTL = int(os.environ.get("QUOTA_CACHE_TTL_SECONDS", "60"))
REGISTRY_ID = REGISTRY_ARN.rsplit("/", 1)[-1]
OVERRIDE_TABLE = os.environ.get("OVERRIDE_TABLE", "")
METRICS_NAMESPACE = "ToolQuota"

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(COUNTER_TABLE)
override_table = dynamodb.Table(OVERRIDE_TABLE) if OVERRIDE_TABLE else None
agentcore = boto3.client("bedrock-agentcore")
cloudwatch = boto3.client("cloudwatch")

_quota_cache: dict = {}


def handler(event, context):
    mcp_data = event.get("mcp", {})
    gateway_request = mcp_data.get("gatewayRequest", {})
    request_body = gateway_request.get("body", {})
    headers = gateway_request.get("headers", {})
    mcp_method = request_body.get("method", "unknown")

    if mcp_method != "tools/call":
        return _allow(request_body)

    params = request_body.get("params", {})
    tool_name = params.get("name", "")
    search_name = tool_name.split("___")[-1] if "___" in tool_name else tool_name
    agent_id = headers.get("x-agent-id", "unknown-agent")

    # Publish invocation metric
    _put_metric("ToolInvocationCount", 1, tool_name, agent_id)

    # Get quota (checks DEPRECATED status)
    quota = _get_quota(search_name)
    if quota is None:
        return _allow(request_body)

    # Epic 5: Handle DEPRECATED tools
    if quota.get("_deprecated"):
        _put_metric("ToolDeprecatedInvocation", 1, tool_name, agent_id)
        _deny(tool_name, 0, 0, "Tool has been deprecated; contact your platform team")

    # Epic 5: Agent-specific overrides take priority
    agent_override = _get_agent_override(agent_id, search_name)
    if agent_override:
        quota = {**quota, **agent_override}

    calls_per_hour = quota.get("calls_per_hour", 0)
    if calls_per_hour <= 0:
        return _allow(request_body)

    # Burst check (per-minute) — atomic increment-then-check to handle concurrency
    burst_limit = quota.get("burst_limit")
    if burst_limit:
        minute_count = _atomic_increment_burst(agent_id, tool_name)
        if minute_count > burst_limit:
            logger.info(f"BURST DENIED: {tool_name} for {agent_id} ({minute_count}/{burst_limit})")
            _put_metric("QuotaDenialCount", 1, tool_name, agent_id, "BurstLimit")
            _deny(tool_name, burst_limit, 60, "Burst limit exceeded")

    # Hourly rate check — sliding window (weighted current + previous hour)
    _atomic_increment_hourly(agent_id, tool_name)
    usage = _get_sliding_window_usage(agent_id, tool_name)
    if usage >= calls_per_hour:
        logger.info(f"RATE DENIED: {tool_name} for {agent_id} ({usage}/{calls_per_hour})")
        _put_metric("QuotaDenialCount", 1, tool_name, agent_id, "HourlyRate")
        _deny(tool_name, calls_per_hour, quota.get("cooldown_seconds", 30), "Rate limit exceeded")

    # Allow
    logger.info(f"ALLOWED: {tool_name} for {agent_id} ({usage}/{calls_per_hour})")
    return _allow(request_body)


def _allow(request_body):
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": request_body}}}


def _deny(tool_name, limit, retry_after, reason):
    raise Exception(json.dumps({"error": reason, "tool": tool_name, "limit": limit, "retry_after_seconds": retry_after}))


# --- CloudWatch Metrics (Epic 4) ---

def _put_metric(metric_name: str, value: float, tool_name: str, agent_id: str, reason: str = None):
    dimensions = [{"Name": "ToolName", "Value": tool_name}, {"Name": "AgentId", "Value": agent_id}]
    if reason:
        dimensions.append({"Name": "Reason", "Value": reason})
    try:
        cloudwatch.put_metric_data(Namespace=METRICS_NAMESPACE, MetricData=[{
            "MetricName": metric_name, "Value": value, "Unit": "Count", "Dimensions": dimensions,
        }])
    except ClientError as e:
        logger.warning(f"Failed to publish metric {metric_name}: {e}")


# --- Registry lookup ---

def _get_quota(tool_name: str) -> dict | None:
    now = time.time()
    cached = _quota_cache.get(tool_name)
    if cached and cached[1] > now:
        return cached[0]
    try:
        resp = agentcore.search_registry_records(registryIds=[REGISTRY_ID], searchQuery=tool_name, maxResults=1)
        records = resp.get("registryRecords", [])
        if not records:
            return None

        record = records[0]

        # Epic 5: Check for DEPRECATED status
        if record.get("status") == "DEPRECATED":
            result = {"_deprecated": True}
            _quota_cache[tool_name] = (result, now + CACHE_TTL)
            return result

        content = record.get("descriptors", {}).get("custom", {}).get("inlineContent", "{}")
        metadata = json.loads(content) if content else {}
        quota = metadata.get("quotas", {}).get("standard", {})
        tool_overrides = metadata.get("tool_quotas", {}).get(tool_name, {})
        if tool_overrides:
            quota = {**quota, **tool_overrides}
        _quota_cache[tool_name] = (quota, now + CACHE_TTL)
        return quota
    except ClientError as e:
        logger.error(f"Registry query failed: {e}")
        return None


# --- Agent override lookup (Epic 5) ---

def _get_agent_override(agent_id: str, tool_name: str) -> dict | None:
    if not override_table:
        return None
    try:
        item = override_table.get_item(Key={"agent_id": agent_id, "tool_name": tool_name}).get("Item")
        if item:
            return {k: v for k, v in item.items() if k not in ("agent_id", "tool_name", "ttl")}
    except ClientError:
        pass
    return None


# --- DynamoDB counters (atomic increment-then-check) ---

def _atomic_increment_burst(agent_id: str, tool_name: str) -> int:
    """Atomically increment burst counter and return new value."""
    now = datetime.now(timezone.utc)
    pk = f"{agent_id}#{tool_name}#burst"
    sk = now.strftime("%Y-%m-%dT%H:%M")
    ttl = int((now + timedelta(minutes=2)).timestamp())
    try:
        resp = table.update_item(
            Key={"pk": pk, "sk": sk},
            UpdateExpression="ADD #c :inc SET #t = :ttl",
            ExpressionAttributeNames={"#c": "count", "#t": "ttl"},
            ExpressionAttributeValues={":inc": 1, ":ttl": ttl},
            ReturnValues="UPDATED_NEW",
        )
        return int(resp["Attributes"]["count"])
    except ClientError:
        return 0


def _atomic_increment_hourly(agent_id: str, tool_name: str) -> int:
    """Atomically increment hourly counter and return new value."""
    now = datetime.now(timezone.utc)
    pk = f"{agent_id}#{tool_name}"
    sk = now.strftime("%Y-%m-%dT%H:00")
    ttl = int((now + timedelta(hours=2)).timestamp())
    try:
        resp = table.update_item(
            Key={"pk": pk, "sk": sk},
            UpdateExpression="ADD #c :inc SET #t = :ttl",
            ExpressionAttributeNames={"#c": "count", "#t": "ttl"},
            ExpressionAttributeValues={":inc": 1, ":ttl": ttl},
            ReturnValues="UPDATED_NEW",
        )
        return int(resp["Attributes"]["count"])
    except ClientError:
        return 0


def _get_sliding_window_usage(agent_id: str, tool_name: str) -> int:
    """Sliding-window estimate: current hour count + weighted previous hour count."""
    now = datetime.now(timezone.utc)
    pk = f"{agent_id}#{tool_name}"
    current = int(_get_counter(pk, now.strftime("%Y-%m-%dT%H:00")))
    previous = int(_get_counter(pk, (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")))
    weight = 1 - (now.minute / 60.0)
    return int(previous * weight + current)


def _get_counter(pk: str, sk: str) -> int:
    try:
        return table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item", {}).get("count", 0)
    except ClientError:
        return 0
