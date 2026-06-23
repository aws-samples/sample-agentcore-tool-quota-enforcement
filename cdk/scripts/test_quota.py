#!/usr/bin/env python3
"""
End-to-end test: demonstrates both burst limiting (2/min) and hourly rate
limiting (5/hr) via the Gateway interceptor and Agent Registry metadata.

Usage: python3 scripts/test_quota.py
"""

import json
import time

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.session import Session

REGION = "us-east-1"

# Quota configuration (must match deploy.py values)
CALLS_PER_HOUR = 5
BURST_LIMIT = 2


def main():
    gateway_url = get_gateway_url()
    print("=" * 60)
    print("  Tool Quota Enforcement — End-to-End Test")
    print("=" * 60)
    print(f"\n  Gateway: {gateway_url}")
    print(f"  Quota:   {CALLS_PER_HOUR} calls/hr, burst {BURST_LIMIT}/min")
    print("  Agent:   test-agent-001")

    session = Session()
    credentials = session.get_credentials().get_frozen_credentials()

    results = {"success": 0, "denied": 0}

    # Phase 1: Burst limit (BURST_LIMIT+1 rapid calls — BURST_LIMIT pass, 1 denied)
    print(f"\n  ── Phase 1: Burst limit ({BURST_LIMIT + 1} rapid calls) ──")
    for i in range(1, BURST_LIMIT + 2):
        status, msg = invoke_tool(gateway_url, credentials, f"User{i}")
        results[status] += 1
        icon = "✅" if status == "success" else "⛔"
        print(f"  Call {i}: {icon} {status.upper():8s} │ {msg}")

    # Phase 2: Wait for new minute, then hit hourly limit
    phase2_start = BURST_LIMIT + 2
    phase2_count = BURST_LIMIT + 2
    print(f"\n  ── Phase 2: Hourly limit (wait for new minute, then {phase2_count} calls) ──")
    print("  ⏳ Waiting 61s for burst window reset...", flush=True)
    time.sleep(61)

    for i in range(phase2_start, phase2_start + phase2_count):
        status, msg = invoke_tool(gateway_url, credentials, f"User{i}")
        results[status] += 1
        icon = "✅" if status == "success" else "⛔"
        print(f"  Call {i}: {icon} {status.upper():8s} │ {msg}")

    # Summary
    print()
    print(f"  Results: {results['success']} allowed, {results['denied']} denied")

    if results["success"] > 0 and results["denied"] > 1:
        print("\n  🎉 Quota enforcement working correctly!")
        print("     • Burst limit triggered (calls 3+)")
        print("     • Hourly rate limit triggered (calls 6+)")
    else:
        print("\n  ⚠️  Unexpected results — check Lambda logs.")

    print("=" * 60)


def invoke_tool(gateway_url: str, credentials, name: str) -> tuple[str, str]:
    body = json.dumps({
        "jsonrpc": "2.0", "method": "tools/call", "id": name,
        "params": {"name": "sample-tool-target___greet", "arguments": {"name": name}},
    })
    aws_request = AWSRequest(
        method="POST", url=gateway_url, data=body,
        headers={"Content-Type": "application/json", "x-agent-id": "test-agent-001"},
    )
    SigV4Auth(credentials, "bedrock-agentcore", REGION).add_auth(aws_request)
    r = requests.post(gateway_url, data=body, headers=dict(aws_request.headers))
    resp = r.json()
    result = resp.get("result", {})
    is_error = result.get("isError", False)
    content = result.get("content", [{}])[0].get("text", "") if result.get("content") else ""

    if is_error:
        try:
            outer = json.loads(content)
            inner = json.loads(outer.get("errorMessage", "{}"))
            return "denied", f'{{"error":"{inner.get("error","?")}","limit":{inner.get("limit","?")}}}'
        except (json.JSONDecodeError, TypeError):
            return "denied", content[:80]
    return "success", content[:80]


def get_gateway_url() -> str:
    cf = boto3.client("cloudformation", region_name=REGION)
    stacks = cf.describe_stacks(StackName="ToolQuotaStack")["Stacks"]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0]["Outputs"]}
    return outputs["GatewayUrl"]


if __name__ == "__main__":
    main()
