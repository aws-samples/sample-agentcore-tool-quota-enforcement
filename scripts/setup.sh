#!/usr/bin/env bash
set -euo pipefail

echo "=== Setup: Creating Agent Registry ==="

REGION="${AWS_REGION:-${CDK_DEFAULT_REGION:-us-east-1}}"

python3 -c "
import boto3, json, os
from botocore.exceptions import ClientError

REGION = os.environ.get('AWS_REGION', os.environ.get('CDK_DEFAULT_REGION', 'us-east-1'))
NAME = 'tool-quota-registry'
ctrl = boto3.client('bedrock-agentcore-control', region_name=REGION)

# Check existing
for r in ctrl.list_registries().get('registries', []):
    if r['name'] == NAME:
        print(f'  Registry already exists: {r[\"registryArn\"]}')
        open('/tmp/tool-quota-registry-arn.txt','w').write(r['registryArn'])
        raise SystemExit(0)

resp = ctrl.create_registry(
    name=NAME,
    description='Registry for tools with quota metadata enforcement',
    authorizerType='AWS_IAM',
    approvalConfiguration={'autoApproval': False},
)
arn = resp['registryArn']
print(f'  Created registry: {arn}')
open('/tmp/tool-quota-registry-arn.txt','w').write(arn)
"

echo "=== Setup complete ==="
