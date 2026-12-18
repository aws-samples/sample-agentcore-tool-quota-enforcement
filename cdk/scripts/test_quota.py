#!/usr/bin/env python3
"""
End-to-end test of per-team quotas on a Gateway target through the interceptor.

The target's quota (calls_per_hour, burst_limit, ...) is custom metadata on its Agent Registry
record and applies to each team separately. The stack creates three demo agent roles:
  role/teams/demo-team/...        x2  (agent A and agent B: the target's quota)
  role/teams/demo-other-team/...  x1  (higher limits through an override item the deploy script adds)

The test shows that:
  1. Two agents of the same team share one team quota (burst and hourly limits).
  2. Another team has its own counters, and its override gives it higher limits on the same target.
  3. A caller whose role is not under a team path is denied.

Calls are spread across enough one-minute windows that the standard hourly quota
is exceeded (the burst limit alone caps calls at BURST_LIMIT per minute).

Usage: python3 scripts/test_quota.py
"""

import json
import uuid
import math
import os
import sys
import time

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.session import Session

import reset_quota  # sibling script (cdk/scripts/reset_quota.py)

REGION = os.environ.get("AWS_REGION", os.environ.get("CDK_DEFAULT_REGION", "us-east-1"))

# The target's quota (must match deploy values). Env vars let scripts/test.sh pass its own.
CALLS_PER_HOUR = int(os.environ.get("CALLS_PER_HOUR", "5"))
BURST_LIMIT = int(os.environ.get("BURST_LIMIT", "2"))

TEAM = "demo-team"
OTHER_TEAM = "demo-other-team"


def main():
    outputs = get_stack_outputs()
    gateway_url = outputs["GatewayUrl"]
    # Each window allows at most BURST_LIMIT calls; we need CALLS_PER_HOUR + 1
    # burst-allowed calls to cross the hourly limit.
    windows = math.ceil((CALLS_PER_HOUR + 1) / BURST_LIMIT)
    calls_per_window = BURST_LIMIT + 1  # one extra per window to show the burst limit

    print("=" * 66)
    print("  Tool Quota Enforcement — Per-Team End-to-End Test")
    print("=" * 66)
    print(f"\n  Gateway: {gateway_url}")
    print(f"  Target:  {outputs['TargetName']}  (FAIL_MODE={outputs.get('FailMode', 'closed')})")
    print(f"  Quota:   {TEAM}: {CALLS_PER_HOUR}/hr, burst {BURST_LIMIT}/min (from the target's registry record)")
    print(f"           {OTHER_TEAM}: higher limits (override item)")
    print(f"  Plan:    {windows} one-minute windows; per window {calls_per_window} calls from "
          f"{TEAM} (agents A and B alternating) and {calls_per_window} from {OTHER_TEAM}")

    # Counters are kept up to 2 hours by DynamoDB TTL; clear the demo teams' counters so
    # the test can be re-run immediately. Set SKIP_RESET=1 to skip this.
    if os.environ.get("SKIP_RESET") != "1":
        reset_team_counters([TEAM, OTHER_TEAM])

    agents = {
        "A": assume(outputs["DemoTeamAgentARoleArn"]),
        "B": assume(outputs["DemoTeamAgentBRoleArn"]),
        "P": assume(outputs["OtherTeamAgentRoleArn"]),
    }
    team_results = {"success": 0, "burst": 0, "rate": 0, "other": 0}
    other_results = {"success": 0, "burst": 0, "rate": 0, "other": 0}
    n = 0

    for w in range(1, windows + 1):
        if w > 1:
            print("\n  ⏳ Waiting 61s for the next burst window...", flush=True)
            time.sleep(61)
        print(f"\n  ── Window {w}/{windows} ──")
        for i in range(calls_per_window):
            n += 1
            agent = "A" if n % 2 else "B"
            status, msg = invoke_tool(gateway_url, agents[agent], f"User{n}")
            team_results[status] += 1
            print_call(n, f"{TEAM} / agent {agent}", status, msg)
        for i in range(calls_per_window):
            n += 1
            status, msg = invoke_tool(gateway_url, agents["P"], f"User{n}")
            other_results[status] += 1
            print_call(n, f"{OTHER_TEAM}", status, msg)

    print("\n  ── Caller without a team role ──")
    own = Session().get_credentials().get_frozen_credentials()
    caller = boto3.client("sts", region_name=REGION).get_caller_identity()["Arn"]
    status, msg = invoke_tool(gateway_url, own, "NoTeam")
    print_call(n + 1, "your credentials", status, msg)
    no_team_denied = status == "identity"

    # The reported bypass: one caller rotating a self-reported x-agent-id header to get a fresh
    # quota bucket on every call. The interceptor doesn't read headers, so every call from the
    # exhausted team must still be denied.
    print("\n  ── Same role, rotating x-agent-id header ──")
    rotating = []
    for i in range(3):
        rotate_status, msg = invoke_tool(gateway_url, agents["A"], f"Rotate{i}", {"x-agent-id": f"rotating-{uuid.uuid4()}"})
        rotating.append(rotate_status)
        print_call(n + 2 + i, f"{TEAM} / agent A + new x-agent-id", rotate_status, msg)
    header_bypass_closed = all(st in ("burst", "rate") for st in rotating)
    print()
    print(f"  {TEAM}: {team_results['success']} allowed, {team_results['burst']} burst-denied, "
          f"{team_results['rate']} hourly-denied, {team_results['other']} other")
    print(f"  {OTHER_TEAM}: {other_results['success']} allowed, "
          f"{other_results['burst'] + other_results['rate']} denied, {other_results['other']} other")
    print(f"  No-team caller ({caller}): {'denied' if no_team_denied else status}")

    team_ok = (team_results["success"] == CALLS_PER_HOUR and team_results["burst"] >= 1
               and team_results["rate"] >= 1 and team_results["other"] == 0)
    other_ok = other_results["success"] == windows * calls_per_window
    ok = team_ok and other_ok and no_team_denied and header_bypass_closed
    if ok:
        print("\n  🎉 Per-team quota enforcement working correctly!")
        print(f"     • Agents A and B shared one {TEAM} quota (exactly {CALLS_PER_HOUR} calls allowed)")
        print(f"     • Burst limit enforced for {TEAM} ({BURST_LIMIT}/min)")
        print(f"     • {OTHER_TEAM} had its own counters and its override's higher limits")
        print("     • A caller without a team role was denied")
        print("     • Rotating the x-agent-id header from one role did not create new quota")
    else:
        print("\n  ⚠  Unexpected results. Expected: "
              f"{TEAM} exactly {CALLS_PER_HOUR} allowed with burst and hourly denials; "
              f"{OTHER_TEAM} all {windows * calls_per_window} allowed; no-team caller denied "
              "(if your own role is under role/teams/, that check fails by design). "
              "Check the interceptor Lambda logs.")
    print("=" * 66)
    sys.exit(0 if ok else 1)


def print_call(n: int, who: str, status: str, msg: str):
    icon = {"success": "✅", "burst": "⛔", "rate": "🛑", "identity": "🚫"}.get(status, "❓")
    label = {"success": "SUCCESS", "burst": "BURST", "rate": "HOURLY", "identity": "NO TEAM"}.get(status, "OTHER")
    print(f"  Call {n:2d}: {icon} {label:8s} │ {who:28s} │ {msg}")


def assume(role_arn: str) -> Credentials:
    c = boto3.client("sts", region_name=REGION).assume_role(
        RoleArn=role_arn, RoleSessionName=f"quota-test-{int(time.time())}")["Credentials"]
    return Credentials(c["AccessKeyId"], c["SecretAccessKey"], c["SessionToken"])


def reset_team_counters(teams: list[str]):
    table = boto3.resource("dynamodb", region_name=REGION).Table(reset_quota.get_counter_table_name())
    keys = [k for team in teams for k in reset_quota.find_counter_keys(table, team, None)]
    reset_quota.delete_counters(table, keys)
    print(f"  Reset:   cleared {len(keys)} leftover counters for {', '.join(teams)}")


def invoke_tool(gateway_url: str, credentials, name: str, extra_headers: dict | None = None) -> tuple[str, str]:
    body = json.dumps({
        "jsonrpc": "2.0", "method": "tools/call", "id": name,
        "params": {"name": "sample-tool-target___greet", "arguments": {"name": name}},
    })
    aws_request = AWSRequest(
        method="POST", url=gateway_url, data=body,
        headers={"Content-Type": "application/json", **(extra_headers or {})},
    )
    # Signing service is the Gateway's (bedrock-agentcore), not Agent Registry's.
    SigV4Auth(credentials, "bedrock-agentcore", REGION).add_auth(aws_request)
    r = requests.post(gateway_url, data=body, headers=dict(aws_request.headers), timeout=30)
    result = r.json().get("result", {})
    content = result.get("content", [{}])[0].get("text", "") if result.get("content") else ""

    if not result.get("isError", False):
        return "success", content[:60]
    try:
        inner = json.loads(content)  # the interceptor's denial: {"error", "tool", "limit", "retry_after_seconds"}
        if not isinstance(inner, dict):
            raise TypeError
    except (json.JSONDecodeError, TypeError):
        return "other", content[:60]
    error = inner.get("error", "")
    msg = json.dumps({"error": error, "limit": inner.get("limit")})
    if error.startswith("Burst"):
        return "burst", msg
    if error.startswith("Rate"):
        return "rate", msg
    if error.startswith("Caller"):
        return "identity", json.dumps({"error": error})
    return "other", msg


def get_stack_outputs() -> dict:
    cf = boto3.client("cloudformation", region_name=REGION)
    stacks = cf.describe_stacks(StackName="ToolQuotaStack")["Stacks"]
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0]["Outputs"]}


if __name__ == "__main__":
    main()
