#!/usr/bin/env python3
"""
Reset the quota time windows by deleting usage counters from the counter table.

After a reset, the burst (per-minute) and hourly (sliding-window) counters start
from zero, so callers get their full quota again. Quota policies (Agent Registry)
and per-team overrides (TeamQuotaOverrides table) are NOT touched.

Usage:
  python3 scripts/reset_quota.py                      # reset every team (asks to confirm)
  python3 scripts/reset_quota.py --team demo-team     # reset one team
  python3 scripts/reset_quota.py --target sample-tool-target   # reset one Gateway target for every team
  python3 scripts/reset_quota.py --dry-run            # show what would be deleted
  python3 scripts/reset_quota.py --yes                # skip the confirmation prompt
"""

import argparse
import os
import sys

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", os.environ.get("CDK_DEFAULT_REGION", "us-east-1"))
STACK_NAME = "ToolQuotaStack"


def main():
    args = parse_args()
    table_name = get_counter_table_name()
    table = boto3.resource("dynamodb", region_name=REGION).Table(table_name)

    print("=" * 60)
    print("  Tool Quota Enforcement — Reset Time Windows")
    print("=" * 60)
    print(f"\n  Region:  {REGION}")
    print(f"  Table:   {table_name}")
    print(f"  Team:    {args.team or 'ALL teams'}")
    print(f"  Target:  {args.target or 'ALL targets'}")

    keys = find_counter_keys(table, args.team, args.target)
    print(f"\n  Counters matched: {len(keys)}")

    if not keys:
        print("  Nothing to reset.")
        return
    if args.dry_run:
        for k in keys[:20]:
            print(f"    {k['pk']}  [{k['sk']}]")
        if len(keys) > 20:
            print(f"    ... and {len(keys) - 20} more")
        print("\n  Dry run: nothing deleted.")
        return
    if not args.yes and input("\n  Delete these counters? [y/N] ").strip().lower() != "y":
        print("  Aborted.")
        sys.exit(1)

    delete_counters(table, keys)
    print(f"\n  ✅ Reset {len(keys)} counters. Teams have their full quota again.")


def parse_args():
    p = argparse.ArgumentParser(description="Reset quota counters (burst and hourly windows).")
    p.add_argument("--team", help="Only reset this team (the path segment after role/teams/ in its role ARNs)")
    p.add_argument("--target", help="Only reset this Gateway target (exact name, e.g. sample-tool-target)")
    p.add_argument("--dry-run", action="store_true", help="List matching counters without deleting")
    p.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")
    return p.parse_args()


def find_counter_keys(table, team: str | None, target: str | None) -> list[dict]:
    """Return the primary keys of counter items matching the filters (exact team and target).

    Counter keys are 'team#{team}#{target}' (hourly) and 'team#{team}#{target}#burst' (burst).
    """
    kwargs = {"ProjectionExpression": "pk, sk"}
    if team:
        kwargs["FilterExpression"] = Attr("pk").begins_with(f"team#{team}#")
    keys = []
    try:
        while True:
            resp = table.scan(**kwargs)
            for item in resp.get("Items", []):
                parts = item["pk"].split("#")  # ["team", <team>, <target>] or [..., "burst"]
                if len(parts) < 3 or parts[0] != "team":
                    continue
                if (team and parts[1] != team) or (target and parts[2] != target):
                    continue
                keys.append({"pk": item["pk"], "sk": item["sk"]})
            if "LastEvaluatedKey" not in resp:
                return keys
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    except ClientError as e:
        print(f"\n  ❌ Could not read the counter table: {e}")
        sys.exit(1)


def delete_counters(table, keys: list[dict]) -> None:
    with table.batch_writer() as batch:
        for k in keys:
            batch.delete_item(Key=k)


def get_counter_table_name() -> str:
    cf = boto3.client("cloudformation", region_name=REGION)
    try:
        stacks = cf.describe_stacks(StackName=STACK_NAME)["Stacks"]
    except ClientError as e:
        print(f"  ❌ Could not find stack {STACK_NAME} in {REGION}: {e}")
        sys.exit(1)
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}
    if "CounterTable" not in outputs:
        print(f"  ❌ Stack {STACK_NAME} has no CounterTable output.")
        sys.exit(1)
    return outputs["CounterTable"]


if __name__ == "__main__":
    main()
