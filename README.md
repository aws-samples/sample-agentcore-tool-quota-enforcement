# Tool Quota Enforcement with Amazon Bedrock AgentCore Gateway

Enforce per-team quotas on AgentCore Gateway targets, using AWS Agent Registry custom metadata and an AgentCore Gateway interceptor.

Each Gateway target is registered in Agent Registry, and its quota (calls per hour, burst limit) is custom metadata on that record, so the quota is approved together with the target. The quota applies to each calling team separately, no matter how many agents, apps or roles the team runs. A team that needs different limits on a target gets an exception in an Amazon DynamoDB table.

## Architecture

```
Agent (IAM role under role/teams/<team>/)
   │  SigV4-signed tools/call  <target>___<tool>
   ▼
AgentCore Gateway (AWS_IAM auth) ── passes the caller's role ARN ──► REQUEST Interceptor Lambda
                                                                          │  team = path segment after role/teams/
                                              ┌───────────────────────────┼─────────────────────┐
                                              ▼                           ▼                     ▼
                                     Agent Registry               DynamoDB                  CloudWatch
                                     (record named <target>:      (usage counters per       (metrics/alarms)
                                      quota in custom metadata)    team + target; team
                                                                   exceptions)
                                                                          │
                                                                          ▼
                                                                 Allow → MCP Tool Lambda
                                                                 Deny  → Error response
```

## How it works

1. **The target's record.** Each Gateway target has an `MCP` (or `AGENT`) record in Agent Registry whose name is exactly the Gateway target name (`sample-tool-target`). Its `mcpServer` descriptor describes the server and its tools, and its custom metadata holds the quota:

   | Field | Example | Meaning |
   |---|---|---|
   | `calls_per_hour` | `"5"` | Required. Calls per hour, per team. `"0"` means unlimited. |
   | `burst_limit` | `"2"` | Optional. Calls per minute, per team. Absent or `"0"` means no burst limit. |
   | `cooldown_seconds` | `"30"` | Optional. `retry_after_seconds` returned when the hourly limit denies a call. |
   | `cost_tier` | `"low"` | Required. `low`, `medium`, `high` or `premium`. |

   The registry's custom metadata schema declares these fields. Changing a quota edits the record, which creates a new draft revision; the validator AWS Lambda function approves or rejects it, and the interceptor only ever sees approved revisions.
2. **The calling team.** The interceptor takes the team from the IAM path of the role that signed the request (see below).
3. **The lookup.** For a call to `<target>___<tool>`, the interceptor finds the record named `<target>` with an exact-name search (record type `MCP` or `AGENT`), and caches it for 60 seconds.
4. **Exceptions.** If the `TeamQuotaOverrides` table has an item for the team and target, its values replace the record's for that team.
5. **Counting.** Usage is counted per team and target, across all of the target's tools, with a per-minute burst counter and a sliding-window hourly counter.

## How teams are identified

The team comes from the IAM path of the role that signed the request:

```
arn:aws:iam::111122223333:role/teams/payments/orders-agent     → team "payments"
arn:aws:iam::111122223333:role/teams/payments/refunds-agent    → team "payments" (same quota)
arn:aws:iam::111122223333:role/teams/search/indexer            → team "search"
```

- For gateways with `AWS_IAM` inbound auth, the Gateway gives the interceptor the signing role's ARN, including its path, in `context.identity.awsPrincipalArn`. Every session of a role resolves to the same role ARN.
- The interceptor never reads identity from request headers or the request body. The interceptor configuration doesn't pass request headers at all.
- Requests are denied when the caller isn't an IAM role under `role/teams/<team>/`, or the role is in an account that isn't trusted (by default only the stack's own account).
- An IAM path is set when the role is created and can't be changed. **Who may create roles under each team's path is what makes the team identity trustworthy**: in production, use an SCP or permissions boundary so that only your platform team (or each team, for its own path only) can create and modify roles under `role/teams/`. See [SECURITY.md](SECURITY.md).

## When the quota can't be checked: `FAIL_MODE`

The interceptor can't check a quota when the target has no approved record (never registered, rejected or deprecated), the record's quota is invalid, or Agent Registry or DynamoDB returns an error. What happens then is set at deploy time:

| `FAIL_MODE` | Behavior |
|---|---|
| `closed` (default) | The call is denied (`No approved quota for this target` or `Quota check unavailable`). |
| `open` | The call is allowed, so agents keep working during an outage, but without any limit. |

```bash
npx cdk deploy -c registryArn=<arn> -c failMode=open    # opt in to fail-open
```

In both modes, the interceptor logs the failure and publishes a `QuotaCheckFailure` metric with a `Reason` dimension (`NoQuota`, `InvalidQuota`, `RegistryError`, `OverrideError`, `CounterError`), and an Amazon CloudWatch alarm notifies the stack's Amazon Simple Notification Service (Amazon SNS) topic. Identity checks always fail closed. If the interceptor Lambda function itself fails or times out, the Gateway doesn't call the target and returns a generic error, whatever `FAIL_MODE` is set to. Under `closed`, every target called through the Gateway needs an approved record; this includes the Gateway's built-in `x_amz_bedrock_agentcore_search` tool, which is looked up under its own name. To leave a target unlimited, register it with `calls_per_hour` `"0"`.

## What a denied caller sees

The interceptor answers a denied call itself, and the Gateway doesn't call the target. The caller gets a normal MCP tool error (HTTP 200):

```json
{"jsonrpc": "2.0", "id": 3, "result": {"isError": true, "content": [{"type": "text",
  "text": "{\"error\": \"Burst limit exceeded\", \"tool\": \"sample-tool-target___greet\", \"limit\": 2, \"retry_after_seconds\": 60}"}]}}
```

The other messages are `Rate limit exceeded`, `No approved quota for this target`, `Quota check unavailable`, and, for callers that aren't team roles, `Caller is not a team role`, `Caller account is not trusted for team quotas`, or `Caller identity unavailable`. The gateway's debug exception level is off, so callers never see internal error details.

## Prerequisites

- AWS CLI configured (`aws sts get-caller-identity` should succeed)
- Node.js 18+ and npm
- Python 3.12+
- CDK bootstrapped: `npx cdk bootstrap`
- Python dependencies: `pip install -r requirements.txt` (Boto3 1.43.104 or later, for Agent Registry custom metadata)
- Permission to assume roles in the account (`sts:AssumeRole`). The test assumes the demo team roles the stack creates.

## Quick Start

**Option A — One command:**

```bash
./run_all.sh        # setup → deploy → test
```

**Option B — Step by step (from cdk/ directory):**

```bash
cd cdk
npm install
npm run deploy      # creates registry → deploys stack → registers the target with its quota → adds a demo override
npm test            # calls the target as two teams over 3 minutes, shows per-team enforcement
```

## Expected Test Output

The stack creates three demo agent roles: agents A and B under `role/teams/demo-team/`, and one agent under `role/teams/demo-other-team/`. `demo-team` gets the target's quota from its registry record (5 calls/hr, burst 2/min). The deploy script adds an override item that gives `demo-other-team` 20 calls/hr and a burst of 5/min on the same target. The test calls the target as each of them, then once with your own credentials.

> **Note:** The burst limit (2/min) caps how many calls can count toward the hourly limit, so the test spreads calls across three one-minute windows (two 61-second pauses, ~2.5 minutes total) to exceed the hourly quota of 5. The test first clears the demo teams' leftover counters (the same as `npm run reset`), so it can be re-run immediately; set `SKIP_RESET=1` to skip that. The last check expects your own credentials not to be a team role.

```
  ── Window 1/3 ──
  Call  1: ✅ SUCCESS  │ demo-team / agent A          │ {"greeting": "Hello, User1!"}
  Call  2: ✅ SUCCESS  │ demo-team / agent B          │ {"greeting": "Hello, User2!"}
  Call  3: ⛔ BURST    │ demo-team / agent A          │ {"error": "Burst limit exceeded", "limit": 2}
  Call  4: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User4!"}
  Call  5: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User5!"}
  Call  6: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User6!"}

  ⏳ Waiting 61s for the next burst window...

  ── Window 2/3 ──
  Call  7: ✅ SUCCESS  │ demo-team / agent A          │ {"greeting": "Hello, User7!"}
  Call  8: ✅ SUCCESS  │ demo-team / agent B          │ {"greeting": "Hello, User8!"}
  Call  9: ⛔ BURST    │ demo-team / agent A          │ {"error": "Burst limit exceeded", "limit": 2}
  Call 10: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User10!"}
  Call 11: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User11!"}
  Call 12: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User12!"}

  ⏳ Waiting 61s for the next burst window...

  ── Window 3/3 ──
  Call 13: ✅ SUCCESS  │ demo-team / agent A          │ {"greeting": "Hello, User13!"}
  Call 14: 🛑 HOURLY   │ demo-team / agent B          │ {"error": "Rate limit exceeded", "limit": 5}
  Call 15: ⛔ BURST    │ demo-team / agent A          │ {"error": "Burst limit exceeded", "limit": 2}
  Call 16: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User16!"}
  Call 17: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User17!"}
  Call 18: ✅ SUCCESS  │ demo-other-team              │ {"greeting": "Hello, User18!"}

  ── Caller without a team role ──
  Call 19: 🚫 NO TEAM  │ your credentials             │ {"error": "Caller is not a team role"}

  demo-team: 5 allowed, 3 burst-denied, 1 hourly-denied, 0 other
  demo-other-team: 9 allowed, 0 denied, 0 other

  🎉 Per-team quota enforcement working correctly!
```

Agents A and B are different roles, but they share the `demo-team` quota: 5 calls in total, not 5 each. `demo-other-team` has its own counters and its override's limits.

## Reset Quota Windows

Counters are kept for up to 2 hours. To give teams their full quota again (from `cdk/`):

```bash
npm run reset -- --dry-run                       # show what would be deleted
npm run reset -- --team demo-team                # reset one team (asks to confirm)
npm run reset -- --target sample-tool-target     # reset one target for every team
npm run reset -- --yes                           # reset every team without asking
```

## Clean Up

```bash
cd cdk
npm run destroy     # tears down the stack (including the demo team roles and the Lambda log groups) + deletes the registry
```

## Project Structure

```
├── requirements.txt          # Python deps for scripts (boto3, requests)
├── run_all.sh                # One-shot: setup → deploy → test
├── scripts/
│   ├── setup.sh              # Creates the Agent Registry (with its quota metadata schema)
│   ├── deploy.sh             # CDK deploy + target registration + demo override
│   └── test.sh               # E2E quota enforcement test
└── cdk/
    ├── package.json          # CDK project (npm run deploy/test/reset/destroy)
    ├── bin/app.ts            # CDK app entry point
    ├── lib/tool-quota-stack.ts   # Infrastructure definition (incl. demo team roles)
    ├── lambda/
    │   ├── interceptor/      # REQUEST interceptor (team identity + quota logic)
    │   ├── sample_tool/      # Greet tool (MCP target) and its tool schema
    │   └── validator/        # EventBridge-triggered quota validator
    └── scripts/
        ├── quota_registry.py # Registry, metadata schema and target record helpers (used by all scripts)
        ├── deploy.py         # Programmatic deploy (npm run deploy)
        ├── test_quota.py     # Programmatic test (npm test)
        ├── reset_quota.py    # Clear usage counters (npm run reset)
        └── destroy.py        # Programmatic teardown (npm run destroy)
```

## Quota Configuration

A target's quota is custom metadata on its registry record (values are strings):

```json
{ "calls_per_hour": "5", "burst_limit": "2", "cooldown_seconds": "30", "cost_tier": "low" }
```

A per-team exception is an item in the `TeamQuotaOverrides` DynamoDB table, keyed by `team_id` and `target_name`; any of `calls_per_hour`, `burst_limit` and `cooldown_seconds` it sets replace the record's values for that team:

```json
{ "team_id": "demo-other-team", "target_name": "sample-tool-target", "calls_per_hour": 20, "burst_limit": 5, "cooldown_seconds": 10 }
```

To change quota values, edit the variables at the top of the deploy and test scripts:

| File | Variables |
|------|-----------|
| `scripts/deploy.sh` | `CALLS_PER_HOUR`, `BURST_LIMIT`, `COOLDOWN_SECONDS`, `COST_TIER`, `OVERRIDE_*` |
| `cdk/scripts/deploy.py` | Same variables near the top of the file |
| `scripts/test.sh` | `CALLS_PER_HOUR`, `BURST_LIMIT` (the target's quota; must match deploy) |
| `cdk/scripts/test_quota.py` | Same variables near the top of the file |

Re-running the deploy with changed values edits the record's quota and submits it for approval again.

The team path prefix (`teams`) is set by `TEAM_PATH_PREFIX` in `cdk/lib/tool-quota-stack.ts`, and the Gateway target name by `TARGET_NAME` (it must match `TARGET_NAME` in `cdk/scripts/quota_registry.py`). The interceptor accepts team roles only from the accounts in its `TRUSTED_ACCOUNT_IDS` environment variable (set in the same file; the stack's own account by default). Add another account only if the same SCP governs it. The sample has been tested with callers in the stack's own account only.

## Extending to other target types

The sample governs one MCP target. The same approach works for any AgentCore Gateway target, because it only relies on the target's registry record name and its custom metadata, which every record type has: register the target as an `MCP` or `AGENT` record (an agent that exposes MCP tools uses the `mcpServer` descriptor; an A2A agent uses an `a2aAgentCard` descriptor) and give it the same quota fields. For HTTP targets (for example AgentCore Runtime agents), note that the interceptor input uses an `http` payload with the target in the request path instead of a `<target>___<tool>` name, and, per the AgentCore Gateway documentation, doesn't include the caller's IAM identity, so the team would have to come from a signed claim on a gateway with JWT inbound authorization. The sample doesn't implement these cases.

## Security

See [SECURITY.md](SECURITY.md) for security considerations and production hardening guidance.
