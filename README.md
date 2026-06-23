# Tool Quota Enforcement with AWS AgentCore Gateway

Enforce per-tool usage quotas using Agent Registry custom metadata and AgentCore Gateway interceptors.

## Architecture

```
Agent → AgentCore Gateway → REQUEST Interceptor Lambda
                                   │
                   ┌───────────────┼───────────────┐
                   ▼               ▼               ▼
         Agent Registry     DynamoDB Counter    CloudWatch
         (quota metadata)   (usage tracking)   (metrics/alarms)
                                   │
                                   ▼
                          Allow → MCP Tool Lambda
                          Deny  → Error response
```

## Prerequisites

- AWS CLI configured (`aws sts get-caller-identity` should succeed)
- Node.js 18+ and npm
- Python 3.12+
- CDK bootstrapped: `npx cdk bootstrap`
- Python dependencies: `pip install -r requirements.txt`

## Quick Start

**Option A — One command:**

```bash
./run_all.sh        # setup → deploy → test
```

**Option B — Step by step (from cdk/ directory):**

```bash
cd cdk
npm install
npm run deploy      # creates registry → deploys stack → registers tool
npm test            # invokes tool 7 times, shows quota enforcement
```

## Expected Test Output

> **Note:** The test runs in two phases with a 60-second pause between them to demonstrate both burst (per-minute) and hourly rate limiting.

```
  ── Phase 1: Burst limit (3 rapid calls) ──
  Call 1: ✅ SUCCESS  │ {"greeting": "Hello, User1!"}
  Call 2: ✅ SUCCESS  │ {"greeting": "Hello, User2!"}
  Call 3: ⛔ DENIED   │ {"error":"Burst limit exceeded","limit":2}

  ── Phase 2: Hourly limit (wait for new minute, then 4 calls) ──
  ⏳ Waiting 61s for burst window reset...
  Call 4: ✅ SUCCESS  │ {"greeting": "Hello, User4!"}
  Call 5: ✅ SUCCESS  │ {"greeting": "Hello, User5!"}
  Call 6: ⛔ DENIED   │ {"error":"Burst limit exceeded","limit":2}
  Call 7: ⛔ DENIED   │ {"error":"Burst limit exceeded","limit":2}

  Results: 4 allowed, 3 denied
  🎉 Quota enforcement working correctly!
```

## Clean Up

```bash
cd cdk
npm run destroy     # tears down stack + deletes registry
```

## Project Structure

```
├── requirements.txt          # Python deps for scripts (boto3, requests)
├── run_all.sh                # One-shot: setup → deploy → test
├── scripts/
│   ├── setup.sh              # Creates the Agent Registry
│   ├── deploy.sh             # CDK deploy + tool registration
│   └── test.sh               # E2E quota enforcement test
└── cdk/
    ├── package.json          # CDK project (npm run deploy/test/destroy)
    ├── bin/app.ts            # CDK app entry point
    ├── lib/tool-quota-stack.ts   # Infrastructure definition
    ├── lambda/
    │   ├── interceptor/      # REQUEST interceptor (quota logic)
    │   ├── sample_tool/      # Greet tool (MCP target)
    │   └── validator/        # EventBridge-triggered metadata validator
    └── scripts/
        ├── deploy.py         # Programmatic deploy (npm run deploy)
        ├── test_quota.py     # Programmatic test (npm test)
        └── destroy.py        # Programmatic teardown (npm run destroy)
```

## Quota Configuration

Quotas are stored as custom metadata on Agent Registry records:

```json
{
  "schema_version": "1.0",
  "quotas": {
    "standard": { "calls_per_hour": 5, "burst_limit": 2, "cooldown_seconds": 30 }
  },
  "cost_tier": "low"
}
```

To change quota values, edit the variables at the top of the deploy and test scripts:

| File | Variables |
|------|-----------|
| `scripts/deploy.sh` | `CALLS_PER_HOUR`, `BURST_LIMIT`, `COOLDOWN_SECONDS`, `COST_TIER` |
| `cdk/scripts/deploy.py` | Same variables near the top of the file |
| `scripts/test.sh` | `CALLS_PER_HOUR`, `BURST_LIMIT` (must match deploy) |
| `cdk/scripts/test_quota.py` | Same variables near the top of the file |
```

## Security

See [SECURITY.md](SECURITY.md) for security considerations and production hardening guidance.
