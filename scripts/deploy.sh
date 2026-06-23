#!/usr/bin/env bash
set -euo pipefail

CDK_DIR="$(cd "$(dirname "$0")/../cdk" && pwd)"
REGISTRY_ARN=$(cat /tmp/tool-quota-registry-arn.txt)

# Quota configuration (adjust these for your use case)
CALLS_PER_HOUR=5
BURST_LIMIT=2
COOLDOWN_SECONDS=30
COST_TIER="low"

echo "=== Deploy: CDK Stack + Tool Registration ==="
echo "  Registry: $REGISTRY_ARN"
echo "  Quota:    ${CALLS_PER_HOUR} calls/hr, burst ${BURST_LIMIT}/min, cooldown ${COOLDOWN_SECONDS}s, tier ${COST_TIER}"

# Step 1: CDK deploy
echo ""
echo "[1/2] Deploying CDK stack..."
cd "$CDK_DIR"
npm install --silent 2>/dev/null
npx cdk deploy --require-approval never -c "registryArn=${REGISTRY_ARN}"
echo "  ✅ Stack deployed"

# Step 2: Register tool and wait for validator + search index
echo ""
echo "[2/2] Registering tool and waiting for approval + search index..."

python3 -c "
import boto3, json, time, sys
from botocore.exceptions import ClientError

REGION = 'us-east-1'
RECORD_NAME = 'greet-tool'
REGISTRY_ARN = '${REGISTRY_ARN}'
REGISTRY_ID = REGISTRY_ARN.rsplit('/', 1)[-1]

ctrl = boto3.client('bedrock-agentcore-control', region_name=REGION)
rt = boto3.client('bedrock-agentcore', region_name=REGION)

# Check existing record
record_id = None
try:
    for r in ctrl.list_registry_records(registryId=REGISTRY_ID).get('registryRecords', []):
        if r['name'] == RECORD_NAME:
            record_id = r['recordId']
            print(f'  Record already exists: {record_id}')
            break
except ClientError:
    pass

if not record_id:
    quota_meta = json.dumps({
        'schema_version': '1.0',
        'quotas': {'standard': {'calls_per_hour': ${CALLS_PER_HOUR}, 'burst_limit': ${BURST_LIMIT}, 'cooldown_seconds': ${COOLDOWN_SECONDS}}},
        'cost_tier': '${COST_TIER}',
        'tool_quotas': {'greet': {'calls_per_hour': ${CALLS_PER_HOUR}, 'burst_limit': ${BURST_LIMIT}}},
    })
    resp = ctrl.create_registry_record(
        registryId=REGISTRY_ID, name=RECORD_NAME,
        description='Greet tool with quota enforcement (${CALLS_PER_HOUR} calls/hr, burst ${BURST_LIMIT}/min)',
        descriptorType='CUSTOM',
        descriptors={'custom': {'inlineContent': quota_meta}},
    )
    record_id = resp['recordArn'].rsplit('/', 1)[-1]
    print(f'  ✅ Created record: {record_id}')
    time.sleep(2)

# Submit for approval
try:
    ctrl.submit_registry_record_for_approval(registryId=REGISTRY_ID, recordId=record_id)
except ClientError:
    pass

# Wait for validator to approve
deadline = time.time() + 30
while time.time() < deadline:
    try:
        record = ctrl.get_registry_record(registryId=REGISTRY_ID, recordId=record_id)
        status = record.get('status')
        if status == 'APPROVED':
            break
        if status == 'REJECTED':
            print(f'  ❌ Validator rejected: {record.get(\"statusReason\", \"unknown\")}')
            sys.exit(1)
    except ClientError:
        pass
    time.sleep(3)
else:
    print('  ⚠️  Timed out waiting for approval')
    sys.exit(1)

# Wait for search index
print('  ⏳ Waiting for search index...', end='', flush=True)
deadline = time.time() + 90
while time.time() < deadline:
    try:
        resp = rt.search_registry_records(registryIds=[REGISTRY_ID], searchQuery='greet', maxResults=1)
        if resp.get('registryRecords'):
            print(' ready')
            print('  ✅ Record approved and discoverable')
            sys.exit(0)
    except ClientError:
        pass
    print('.', end='', flush=True)
    time.sleep(5)
print(' (timed out)')
print('  ✅ Record approved (search index may need more time)')
"

echo ""
echo "=== Deploy complete ==="
