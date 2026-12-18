"""Gateway REQUEST interceptor that enforces per-team quotas on AgentCore Gateway targets.

Each Gateway target has an MCP (or AGENT) record in AWS Agent Registry, named exactly like
the target. The record's custom metadata holds the target's quota, which applies to each
calling team separately:

  calls_per_hour (required; "0" = unlimited), burst_limit (optional; absent/"0" = none),
  cooldown_seconds (optional), cost_tier

The calling team comes from the IAM path of the role that signed the request
(role/teams/<team>/...). A per-team exception for one target can be stored in the
TeamQuotaOverrides table. Usage is counted per team and target.
"""

import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

COUNTER_TABLE = os.environ["COUNTER_TABLE"]
REGISTRY_ARN = os.environ["REGISTRY_ARN"]
CACHE_TTL = int(os.environ.get("QUOTA_CACHE_TTL_SECONDS", "60"))
REGISTRY_ID = REGISTRY_ARN.rsplit("/", 1)[-1]
OVERRIDE_TABLE = os.environ.get("OVERRIDE_TABLE", "")
METRICS_NAMESPACE = "ToolQuota"
# Team roles live under role/<TEAM_PATH_PREFIX>/<team>/ (default: role/teams/<team>/).
TEAM_PATH_PREFIX = [p for p in os.environ.get("TEAM_PATH_PREFIX", "teams").strip("/").split("/") if p]
# Only roles in these accounts are mapped to teams (comma-separated; the stack sets its own account).
TRUSTED_ACCOUNT_IDS = {a.strip() for a in os.environ.get("TRUSTED_ACCOUNT_IDS", "").split(",") if a.strip()}
TEAM_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
# What to do when the quota can't be checked (no approved record for the target, invalid quota,
# or a registry/DynamoDB error): "closed" denies the call, "open" allows it. Identity checks
# always fail closed. Anything other than "open" is treated as "closed".
FAIL_OPEN = os.environ.get("FAIL_MODE", "closed").strip().lower() == "open"
TARGET_RECORD_TYPES = ["MCP", "AGENT"]

# Short timeouts and few retries so an unreachable or slow dependency becomes a handled
# QuotaCheckError (and FAIL_MODE applies) well inside the 10-second Lambda timeout.
_DEPENDENCY_CONFIG = Config(connect_timeout=1, read_timeout=2, retries={"mode": "standard", "total_max_attempts": 2})
_METRIC_CONFIG = Config(connect_timeout=1, read_timeout=1, retries={"mode": "standard", "total_max_attempts": 1})

dynamodb = boto3.resource("dynamodb", config=_DEPENDENCY_CONFIG)
table = dynamodb.Table(COUNTER_TABLE)
override_table = dynamodb.Table(OVERRIDE_TABLE) if OVERRIDE_TABLE else None
registry = boto3.client("agent-registry", config=_DEPENDENCY_CONFIG)
cloudwatch = boto3.client("cloudwatch", config=_METRIC_CONFIG)

_quota_cache: dict = {}


class QuotaDenied(Exception):
    """Raised to deny the call; handler() turns it into the response the Gateway returns."""

    def __init__(self, payload: dict):
        super().__init__(payload.get("error", "denied"))
        self.payload = payload


class QuotaCheckError(Exception):
    """The quota couldn't be determined or counted. `reason` is a short, fixed metric value."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def handler(event, context):
    request_body = event.get("mcp", {}).get("gatewayRequest", {}).get("body", {})
    try:
        return _handle(event)
    except QuotaDenied as d:
        return _deny_response(request_body, d.payload)


def _handle(event):
    mcp_data = event.get("mcp", {})
    gateway_request = mcp_data.get("gatewayRequest", {})
    request_body = gateway_request.get("body", {})
    mcp_method = request_body.get("method", "unknown")
    if mcp_method != "tools/call":
        return _allow(request_body)
    tool_name = request_body.get("params", {}).get("name", "")
    # Gateway tool names are <target>___<tool>. A name without a target prefix (for example the
    # Gateway's built-in search tool) is looked up under its own name.
    target = tool_name.split("___", 1)[0] if "___" in tool_name else tool_name
    # The team comes from the IAM path of the role that signed the request, as resolved by the
    # Gateway. It never comes from a caller-supplied header or body field.
    team, principal = _caller_team(gateway_request)
    try:
        return _enforce(request_body, tool_name, target, team, principal)
    except QuotaCheckError as e:
        _put_metric("QuotaCheckFailure", reason=e.reason)
        if FAIL_OPEN:
            logger.warning(f"QUOTA CHECK FAILED ({e.reason}), FAIL_MODE=open, ALLOWED: {tool_name} for team {team}: {e}")
            return _allow(request_body)
        logger.error(f"QUOTA CHECK FAILED ({e.reason}), FAIL_MODE=closed, DENIED: {tool_name} for team {team}: {e}")
        message = ("No approved quota for this target" if e.reason == "NoQuota"
                   else "Quota check unavailable")
        _deny(tool_name, 0, 0, message)


def _enforce(request_body, tool_name, target, team, principal):
    quota = _get_target_quota(target)
    if quota is None:
        raise QuotaCheckError("NoQuota", f"no approved MCP/AGENT record named '{target}' with a quota")
    # Published only for a target with an approved record, so caller-chosen tool names can't
    # create new Target dimension values.
    _put_metric("ToolInvocationCount", target, team)
    override = _get_team_override(team, target)
    if override:
        quota = {**quota, **override}
    calls_per_hour = quota["calls_per_hour"]
    if calls_per_hour == 0:
        logger.info(f"ALLOWED (unlimited): {tool_name} for team {team} via {principal}")
        return _allow(request_body)
    # Burst check (per-minute) — atomic increment-then-check to handle concurrency
    burst_limit = quota.get("burst_limit") or 0
    if burst_limit:
        minute_count = _atomic_increment_burst(team, target)
        if minute_count > burst_limit:
            logger.info(f"BURST DENIED: {tool_name} for team {team} via {principal} ({minute_count}/{burst_limit})")
            _put_metric("QuotaDenialCount", target, team, "BurstLimit")
            _deny(tool_name, burst_limit, 60, "Burst limit exceeded")
    # Hourly rate check — sliding window (weighted current + previous hour)
    # Atomic increment-then-check; `>` so a limit of N allows exactly N calls per window.
    _atomic_increment_hourly(team, target)
    usage = _get_sliding_window_usage(team, target)
    if usage > calls_per_hour:
        # Roll back this call's increment so denied calls don't consume quota
        # (otherwise retries while blocked inflate the count and extend the lockout).
        try:
            _atomic_increment_hourly(team, target, delta=-1)
        except QuotaCheckError as e:
            logger.warning(f"Could not roll back the hourly counter: {e}")
        logger.info(f"RATE DENIED: {tool_name} for team {team} via {principal} ({usage}/{calls_per_hour})")
        _put_metric("QuotaDenialCount", target, team, "HourlyRate")
        _deny(tool_name, calls_per_hour, quota.get("cooldown_seconds", 30), "Rate limit exceeded")
    logger.info(f"ALLOWED: {tool_name} for team {team} via {principal} ({usage}/{calls_per_hour})")
    return _allow(request_body)


def _caller_team(gateway_request: dict) -> tuple[str, str]:
    """Return (team, principal ARN) for the IAM role that signed this request.

    For gateways with AWS_IAM inbound auth, the Gateway passes the caller's role ARN,
    including its IAM path, in context.identity.awsPrincipalArn. A team role looks like
    arn:aws:iam::<account>:role/<TEAM_PATH_PREFIX>/<team>/[<more path>/]<role-name>.
    The path is fixed when the role is created and can't be changed, and an SCP or
    permissions boundary controls who can create roles under each team's path.

    Fails closed: the request is denied if there is no authenticated principal, the
    principal is not an IAM role in a trusted account, or the role is not under a
    team path. There is no fallback to a shared or caller-chosen identity.
    """
    identity = (gateway_request.get("context") or {}).get("identity") or {}
    arn = identity.get("awsPrincipalArn") or ""
    parts = arn.split(":", 5)
    if len(parts) != 6 or parts[0] != "arn" or parts[2] != "iam":
        logger.error(f"DENIED: no authenticated IAM principal in interceptor event ({arn or 'none'})")
        _deny("", 0, 0, "Caller identity unavailable")
    account, resource = parts[4], parts[5]
    if TRUSTED_ACCOUNT_IDS and account not in TRUSTED_ACCOUNT_IDS:
        logger.error(f"DENIED: principal {arn} is not in a trusted account")
        _deny("", 0, 0, "Caller account is not trusted for team quotas")
    segments = resource.split("/")  # ["role", <path segments...>, <role-name>]
    prefix_len = len(TEAM_PATH_PREFIX)
    path = segments[1:-1]
    if (segments[0] != "role" or len(path) <= prefix_len
            or path[:prefix_len] != TEAM_PATH_PREFIX or not TEAM_NAME.fullmatch(path[prefix_len])):
        logger.error(f"DENIED: principal {arn} is not a team role (expected role/{'/'.join(TEAM_PATH_PREFIX)}/<team>/...)")
        _deny("", 0, 0, "Caller is not a team role")
    return path[prefix_len], arn


def _allow(request_body):
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": request_body}}}


def _deny(tool_name, limit, retry_after, reason):
    raise QuotaDenied({"error": reason, "tool": tool_name, "limit": limit, "retry_after_seconds": retry_after})


def _deny_response(request_body: dict, payload: dict) -> dict:
    """Answer the call directly with an MCP tool error; the Gateway doesn't call the target.

    Returning transformedGatewayResponse (instead of raising) lets the caller see the reason
    without turning on the Gateway's DEBUG exception level.
    """
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": {
        "statusCode": 200,
        "body": {"jsonrpc": "2.0", "id": request_body.get("id"),
                 "result": {"isError": True, "content": [{"type": "text", "text": json.dumps(payload)}]}},
    }}}


# --- CloudWatch Metrics (Epic 4) ---

def _put_metric(metric_name: str, target: str = None, team: str = None, reason: str = None):
    dimensions = []
    if target is not None:
        dimensions.append({"Name": "Target", "Value": target})
    if team is not None:
        dimensions.append({"Name": "Team", "Value": team})
    if reason:
        dimensions.append({"Name": "Reason", "Value": reason})
    # Each metric is published twice: with its dimensions (for per-target and per-team views) and
    # without dimensions (the total, which the stack's alarm and dashboard read). CloudWatch
    # doesn't add up dimensioned series on its own.
    data = [{"MetricName": metric_name, "Value": 1, "Unit": "Count", "Dimensions": dimensions}]
    if dimensions:
        data.append({"MetricName": metric_name, "Value": 1, "Unit": "Count"})
    try:
        cloudwatch.put_metric_data(Namespace=METRICS_NAMESPACE, MetricData=data)
    except (ClientError, BotoCoreError) as e:
        logger.warning(f"Failed to publish metric {metric_name}: {e}")


# --- Registry lookup: the target's own record, by exact name ---

def _get_target_quota(target: str) -> dict | None:
    """Return the target's approved quota (cached), or None if there is no approved record.

    Raises QuotaCheckError if the registry can't be queried or the quota is invalid.
    """
    now = time.time()
    cached = _quota_cache.get(target)
    if cached and cached[1] > now:
        if isinstance(cached[0], QuotaCheckError):
            # A record that is invalid (bad values, duplicate names) stays invalid until the TTL
            # ends; answer from the cache with the same reason instead of searching on every call.
            raise QuotaCheckError(cached[0].reason, str(cached[0]))
        return cached[0]
    try:
        resp = registry.search_discoverable_registry_records(
            registryIds=[REGISTRY_ID], searchQuery=target, maxResults=2,
            filters={"$and": [{"name": {"$eq": target}}, {"recordType": {"$in": TARGET_RECORD_TYPES}}]},
        )
    except (ClientError, BotoCoreError) as e:
        raise QuotaCheckError("RegistryError", f"registry search failed: {e}")
    records = [r for r in resp.get("registryRecords", []) if r.get("name") == target]
    try:
        if len(records) > 1:
            # Two approved records with the same name: don't guess which one is the real quota.
            raise QuotaCheckError("InvalidQuota", f"{len(records)} approved records are named '{target}'; expected one")
        quota = _parse_quota(target, records[0].get("customMetadata") or {}) if records else None
    except QuotaCheckError as e:
        _quota_cache[target] = (e, now + CACHE_TTL)  # registry errors above are not cached
        raise
    _quota_cache[target] = (quota, now + CACHE_TTL)
    return quota


def _parse_quota(target: str, metadata: dict) -> dict:
    """Turn the record's string metadata into numbers. A record without calls_per_hour has no quota."""
    def number(field, required=False):
        value = metadata.get(field)
        if value is None or value == "":
            if required:
                raise QuotaCheckError("InvalidQuota", f"record '{target}' has no {field}")
            return None
        if not (str(value).isascii() and str(value).isdecimal()):
            raise QuotaCheckError("InvalidQuota", f"record '{target}' has a non-numeric {field}: {value!r}")
        return int(value)

    quota = {"calls_per_hour": number("calls_per_hour", required=True)}
    for field in ("burst_limit", "cooldown_seconds"):
        value = number(field)
        if value is not None:
            quota[field] = value
    return quota


# --- Team override lookup (Epic 5) ---

def _to_number(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def _get_team_override(team: str, target: str) -> dict | None:
    if not override_table:
        return None
    try:
        item = override_table.get_item(Key={"team_id": team, "target_name": target}).get("Item")
    except (ClientError, BotoCoreError) as e:
        raise QuotaCheckError("OverrideError", f"override lookup failed: {e}")
    if not item:
        return None
    # DynamoDB returns numbers as Decimal; convert so limits work in comparisons and JSON responses
    return {k: _to_number(v) for k, v in item.items()
            if k in ("calls_per_hour", "burst_limit", "cooldown_seconds")}


# --- DynamoDB counters (atomic increment-then-check), per team and target ---

def _atomic_increment_burst(team: str, target: str) -> int:
    """Atomically increment the burst counter and return the new value."""
    now = datetime.now(timezone.utc)
    return _add(f"team#{team}#{target}#burst", now.strftime("%Y-%m-%dT%H:%M"), 1,
                int((now + timedelta(minutes=2)).timestamp()))


def _atomic_increment_hourly(team: str, target: str, delta: int = 1) -> int:
    """Atomically add `delta` to the hourly counter (default +1; -1 rolls back a denied call)."""
    now = datetime.now(timezone.utc)
    return _add(f"team#{team}#{target}", now.strftime("%Y-%m-%dT%H:00"), delta,
                int((now + timedelta(hours=2)).timestamp()))


def _add(pk: str, sk: str, delta: int, ttl: int) -> int:
    try:
        resp = table.update_item(
            Key={"pk": pk, "sk": sk},
            UpdateExpression="ADD #c :inc SET #t = :ttl",
            ExpressionAttributeNames={"#c": "count", "#t": "ttl"},
            ExpressionAttributeValues={":inc": delta, ":ttl": ttl},
            ReturnValues="UPDATED_NEW",
        )
    except (ClientError, BotoCoreError) as e:
        raise QuotaCheckError("CounterError", f"counter update failed: {e}")
    return int(resp["Attributes"]["count"])


def _get_sliding_window_usage(team: str, target: str) -> int:
    """Sliding-window estimate: current hour count + weighted previous hour count."""
    now = datetime.now(timezone.utc)
    pk = f"team#{team}#{target}"
    current = _get_counter(pk, now.strftime("%Y-%m-%dT%H:00"))
    previous = _get_counter(pk, (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:00"))
    weight = 1 - (now.minute / 60.0)
    return int(previous * weight + current)


def _get_counter(pk: str, sk: str) -> int:
    try:
        item = table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item", {})
    except (ClientError, BotoCoreError) as e:
        raise QuotaCheckError("CounterError", f"counter read failed: {e}")
    return int(item.get("count", 0))
