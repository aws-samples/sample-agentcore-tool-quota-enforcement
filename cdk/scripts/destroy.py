#!/usr/bin/env python3
"""Tear down all resources: the CDK stack, then the Agent Registry and its records.

Usage: python3 scripts/destroy.py
"""

import subprocess
import sys
import time

from botocore.exceptions import ClientError

import quota_registry as qr


def main():
    print("Destroying ToolQuotaStack...")
    result = subprocess.run(["npx", "cdk", "destroy", "--force", "-c", "registryArn=arn:placeholder"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stdout[-2000:] if result.stdout else "")
        print(result.stderr[-2000:] if result.stderr else "")
        sys.exit("  ❌ cdk destroy failed (see the output above); the registry was not deleted")
    print("  ✅ Stack destroyed")

    print("Deleting Agent Registry...")
    try:
        registry = next((r for r in qr.ctrl.list_registries().get("registries", []) if r["name"] == qr.REGISTRY_NAME), None)
        if not registry:
            print("  ✅ No registry to delete")
            return
        registry_id = registry["registryArn"].rsplit("/", 1)[-1]
        for rec in qr.ctrl.list_registry_records(registryId=registry_id).get("registryRecords", []):
            qr.ctrl.delete_registry_record(registryId=registry_id, recordId=rec["recordId"])
        # Record and registry deletion are asynchronous
        _wait(lambda: not qr.ctrl.list_registry_records(registryId=registry_id).get("registryRecords"), "records")
        qr.ctrl.delete_registry(registryId=registry_id)
        _wait(lambda: all(r["name"] != qr.REGISTRY_NAME for r in qr.ctrl.list_registries().get("registries", [])), "registry")
        print("  ✅ Registry deleted")
    except ClientError as e:
        sys.exit(f"  ❌ Registry deletion failed: {e}")


def _wait(done, what: str, timeout: int = 180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if done():
            return
        time.sleep(5)
    sys.exit(f"  ❌ Timed out waiting for the {what} to be deleted")


if __name__ == "__main__":
    main()
