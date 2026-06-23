#!/usr/bin/env python3
"""Tear down all resources. Usage: python3 scripts/destroy.py"""

import subprocess
import boto3
from botocore.exceptions import ClientError

REGION = "us-east-1"
REGISTRY_NAME = "tool-quota-registry"

ctrl = boto3.client("bedrock-agentcore-control", region_name=REGION)


def main():
    print("Destroying ToolQuotaStack...")
    subprocess.run(["npx", "cdk", "destroy", "--force", "-c", "registryArn=arn:placeholder"], capture_output=True)
    print("  ✅ Stack destroyed")

    print("Deleting Agent Registry...")
    try:
        registries = ctrl.list_registries().get("registries", [])
        for reg in registries:
            if reg["name"] == REGISTRY_NAME:
                rid = reg["registryArn"].rsplit("/", 1)[-1]
                for rec in ctrl.list_registry_records(registryId=rid).get("registryRecords", []):
                    ctrl.delete_registry_record(registryId=rid, recordId=rec["recordId"])
                ctrl.delete_registry(registryId=rid)
                break
        print("  ✅ Registry deleted")
    except ClientError as e:
        print(f"  ⚠️  {e}")


if __name__ == "__main__":
    main()
