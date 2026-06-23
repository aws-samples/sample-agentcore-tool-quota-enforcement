#!/usr/bin/env bash
set -euo pipefail

# Quota configuration (must match deploy.sh values)
CALLS_PER_HOUR=5
BURST_LIMIT=2

echo "=== Test: Quota Enforcement E2E ==="

python3 -c "
import json, time, sys, os
import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.session import Session

REGION = os.environ.get('AWS_REGION', os.environ.get('CDK_DEFAULT_REGION', 'us-east-1'))
AGENT_ID = 'test-agent-001'
CALLS_PER_HOUR = ${CALLS_PER_HOUR}
BURST_LIMIT = ${BURST_LIMIT}

cf = boto3.client('cloudformation', region_name=REGION)
outputs = {o['OutputKey']: o['OutputValue'] for o in cf.describe_stacks(StackName='ToolQuotaStack')['Stacks'][0]['Outputs']}
gateway_url = outputs['GatewayUrl']

print(f'  Gateway: {gateway_url}')
print(f'  Quota:   {CALLS_PER_HOUR} calls/hr, burst {BURST_LIMIT}/min')
print(f'  Agent:   {AGENT_ID}')

session = Session()
creds = session.get_credentials().get_frozen_credentials()
results = {'success': 0, 'denied': 0}

def call(name):
    body = json.dumps({'jsonrpc':'2.0','method':'tools/call','id':name,
        'params':{'name':'sample-tool-target___greet','arguments':{'name':name}}})
    req = AWSRequest(method='POST', url=gateway_url, data=body,
        headers={'Content-Type':'application/json','x-agent-id':AGENT_ID})
    SigV4Auth(creds, 'bedrock-agentcore', REGION).add_auth(req)
    r = requests.post(gateway_url, data=body, headers=dict(req.headers))
    resp = r.json()
    result = resp.get('result', {})
    content = result.get('content', [{}])[0].get('text', '') if result.get('content') else ''
    is_error = result.get('isError', False)
    if is_error:
        try:
            outer = json.loads(content)
            inner = json.loads(outer.get('errorMessage', '{}'))
            return 'denied', json.dumps({'error': inner.get('error','?'), 'limit': inner.get('limit','?')})
        except (json.JSONDecodeError, TypeError):
            return 'denied', content[:80]
    return 'success', content[:80]

# Phase 1: Burst limit
print()
print(f'  ── Phase 1: Burst limit ({BURST_LIMIT + 1} rapid calls) ──')
for i in range(1, BURST_LIMIT + 2):
    status, msg = call(f'User{i}')
    results[status] += 1
    icon = '✅' if status == 'success' else '⛔'
    print(f'  Call {i}: {icon} {status.upper():8s} │ {msg}')

# Phase 2: Hourly limit
print()
print(f'  ── Phase 2: Hourly limit (wait for new minute, then {BURST_LIMIT + 2} calls) ──')
print('  ⏳ Waiting 61s for burst window reset...', flush=True)
time.sleep(61)

phase2_start = BURST_LIMIT + 2
phase2_end = phase2_start + BURST_LIMIT + 1
for i in range(phase2_start, phase2_end + 1):
    status, msg = call(f'User{i}')
    results[status] += 1
    icon = '✅' if status == 'success' else '⛔'
    print(f'  Call {i}: {icon} {status.upper():8s} │ {msg}')

print()
print(f'  Results: {results[\"success\"]} allowed, {results[\"denied\"]} denied')

if results['success'] > 0 and results['denied'] > 1:
    print()
    print('  🎉 Quota enforcement working correctly!')
    sys.exit(0)
else:
    print()
    print('  ⚠️  Unexpected results — check Lambda logs')
    sys.exit(1)
"

echo "=== Test complete ==="
