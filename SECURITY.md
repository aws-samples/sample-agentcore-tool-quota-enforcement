# Security Policy

## Disclaimer

This project is provided as sample/educational code and is NOT intended for production use without
additional security hardening. See the "Production Hardening Recommendations" section below.

## Reporting Vulnerabilities

If you discover a security vulnerability in this project, please report it by emailing
aws-security@amazon.com. Do not report security vulnerabilities through public GitHub issues.

## AWS Services Used

- Amazon DynamoDB — sliding-window usage counters (per team and Gateway target) and per-team quota exceptions
- Amazon Bedrock AgentCore Gateway — MCP gateway with a REQUEST interceptor for quota enforcement
- AWS Agent Registry — one record per Gateway target, holding the target's quota as custom metadata, with an approval workflow
- AWS Lambda — interceptor (quota check), validator (metadata validation), sample tool
- Amazon EventBridge — triggers validation on registry record submission
- Amazon CloudWatch — metrics, alarms, and dashboard for observability
- Amazon SNS — alert notifications for high denial rates and failed quota checks

## Prerequisites and Permissions

To deploy this solution, you need:

- An AWS account with permissions to create Lambda functions, DynamoDB tables, EventBridge rules,
  SNS topics, CloudWatch alarms and dashboards, IAM roles, Amazon Bedrock AgentCore Gateway resources,
  and AWS Agent Registry resources (`agent-registry:*` or the `AgentRegistryFullAccess` managed policy)
- CDK bootstrapped in your target account/region: `npx cdk bootstrap`
- Node.js 18+ and Python 3.12+
- AWS CLI configured with credentials (`aws sts get-caller-identity` should work)

## Team Identity and Quota Attribution

Quotas are counted per team. The interceptor derives the team from the IAM path of the role that
signed the request (`arn:aws:iam::<account>:role/teams/<team>/<role-name>`), which AgentCore Gateway
passes to the interceptor as `context.identity.awsPrincipalArn` for gateways with `AWS_IAM` inbound auth.

- **No caller-supplied identity.** The interceptor doesn't read identity from request headers or the
  request body, and the interceptor configuration doesn't pass request headers.
- **Fails closed on identity.** Requests are denied when there is no authenticated principal, the
  principal isn't an IAM role under `role/teams/<team>/`, or the role's account isn't in
  `TRUSTED_ACCOUNT_IDS` (default: the stack's own account). IAM users, the root path, service roles and
  IAM Identity Center roles (`role/aws-reserved/...`) are not team roles.
- **The team path is only as trustworthy as role creation.** An IAM path is set when a role is created and
  can't be changed, but anyone allowed to create a role under `role/teams/<team>/` can spend that team's
  quota, and anyone allowed to create a role under a new team path gets a new quota bucket. Anyone who can
  change a team role's trust policy can assume it. In production, restrict these actions with an SCP
  (or a permissions boundary on the roles that teams use to create roles), for example:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "OnlyPlatformManagesTeamRoles",
      "Effect": "Deny",
      "Action": [
        "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateAssumeRolePolicy",
        "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
        "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary"
      ],
      "Resource": "arn:aws:iam::*:role/teams/*",
      "Condition": {
        "ArnNotLike": { "aws:PrincipalArn": "arn:aws:iam::*:role/<your-platform-admin-role>" }
      }
    }
  ]
}
```

  Allow the role that deploys team roles (for example, your CDK or pipeline execution role) in the
  condition as well. SCPs don't apply to the organization's management account, so don't run team
  workloads there. To let each team manage only its own roles, scope a similar statement per team path.
- **Demo roles.** The stack creates three demo team roles for the end-to-end test. Any principal in the
  account that is allowed `sts:AssumeRole` on them can assume them, and each can only invoke this
  gateway. Remove them (or restrict their trust policies) outside of a test account.

## Quota Governance and Failure Behavior

- **Only approved quotas are enforced.** A target's quota is custom metadata on its Agent Registry record.
  Editing it creates a new draft revision; the interceptor reads the discovery API, which serves only
  approved revisions, so an unapproved edit has no effect until the validator approves it. Restrict
  `agent-registry:UpdateRegistryRecordStatus` (approval) to the validator and platform operators.
  In the sample, the validator approves valid records automatically so that the sample runs end to
  end, so while it does, the permissions to create, update and submit records are quota-setting
  permissions: grant them only to platform operators. In a production deployment, approval follows your
  organization's governance process.
- **Quotas apply to calls through the gateway.** Make the gateway the only path to each target: for
  example, allow only the gateway execution role to invoke a Lambda target, and keep MCP servers private
  to the gateway. A caller that can reach a target directly isn't counted.
- **Exact lookup.** The interceptor finds a target's record by exact name and record type (`MCP` or
  `AGENT`), never by a fuzzy text match, so another record can't supply a target's quota. If more than one
  approved record has the same name, the interceptor doesn't pick one: it treats the quota as invalid
  (`InvalidQuota`) and applies `FAIL_MODE`.
- **Fails closed by default.** With `FAIL_MODE=closed` (the default), a call is denied when the target has
  no approved record (never registered, rejected or deprecated), the quota is invalid, or Agent Registry
  or DynamoDB returns an error. `FAIL_MODE=open` allows such calls without any limit, so agents keep
  working during an outage; choose it only if that risk is acceptable. Both modes publish a
  `QuotaCheckFailure` metric, and an alarm notifies the SNS topic when any check fails. Identity checks
  fail closed in both modes.
- **If the interceptor itself fails, the Gateway blocks the call.** When the interceptor Lambda function
  errors or times out, AgentCore Gateway doesn't call the target and returns a generic error
  ("An internal error occurred. Please retry later.", HTTP 500), whatever `FAIL_MODE` is set to.
- **Denials don't need debug output.** The interceptor denies by returning the response itself (an MCP
  tool error with the reason, limit, and `retry_after_seconds`), so the gateway's exception level stays
  off and callers never see Lambda error details.
- **Unlimited access is explicit.** Only `calls_per_hour` `"0"` on an approved record (or `0` in an
  exception item) means unlimited. A missing or invalid `calls_per_hour` is a failure, not unlimited.
- **Exceptions bypass registry approval.** Per-team exceptions are items in the `TeamQuotaOverrides`
  DynamoDB table and take effect immediately. Restrict write access to that table to platform operators,
  and enable CloudTrail data events on it if you need an audit trail.

## Known Security Considerations

| Item | Category | Rationale |
|------|----------|-----------|
| DynamoDB `RemovalPolicy.DESTROY` | Security Debt | Appropriate for sample — allows clean teardown. Production should use RETAIN. |
| Caret version ranges in package.json | Security Debt | Mitigated by committed package-lock.json. Pin exact versions for production. |
| Team identity depends on who can create roles under `role/teams/<team>/` | Security Debt | The sample creates the demo team roles itself. Production must restrict role creation and trust-policy changes under the team path (see above). |
| Demo team roles trust the whole account | Security Debt | Lets the test assume them. Restrict or remove outside a test account. |
| Per-team exceptions live in DynamoDB, outside registry approval | Security Debt | Restrict write access to the table (see above). |
| Alert topic key policy keeps the CDK default | Security Debt | The default key policy lets the account's IAM policies manage the key. Scope key administration to the deployment role in production. |
| Lambda env vars use default encryption | Security Debt | Variables contain table names and ARN (not secrets). KMS encryption recommended for production. |

## Production Hardening Recommendations

Before using this code in a production environment, implement the following changes:

- **DynamoDB**: Change `removalPolicy` to `RETAIN`, enable point-in-time recovery (`pointInTimeRecovery: true`), and add encryption with a customer-managed KMS key
- **Lambda**: Add `environmentEncryption` with a customer-managed KMS key for the Lambda functions
- **SNS**: The sample encrypts the alert topic with a customer managed KMS key (with rotation) and requires TLS. The key policy lets CloudWatch alarms use the key; the CDK default also grants the account's IAM policies access, so scope key administration to your deployment role. Alarms can't publish to a topic encrypted with the AWS managed `alias/aws/sns` key, so keep a customer managed key if you change this
- **Dependencies**: Pin exact versions in package.json (remove `^` prefix) and use Dependabot or Renovate for controlled dependency upgrades
- **IAM**: Apply an SCP (or permissions boundaries) that restricts who can create and modify roles under `role/teams/` (see Team Identity and Quota Attribution)
- **Monitoring**: Add CloudTrail data events for DynamoDB table access and Lambda invocations
- **Deletion protection**: Enable deletion protection on DynamoDB tables for production workloads

## Resource Cleanup

To remove all resources deployed by this project:

```bash
npm run destroy    # or: python3 scripts/destroy.py
```

This runs `cdk destroy` to remove the CloudFormation stack, including the Lambda functions' log groups (kept for 30 days while the stack exists), then deletes the Agent Registry and its records. The script stops with an error if `cdk destroy` fails, and waits until the registry is deleted.

**Note**: DynamoDB tables use `RemovalPolicy.DESTROY`, so they will be deleted with the stack. In production, change to `RETAIN` to prevent accidental data loss.

## Dependencies

| Dependency | Version | Notes |
|------------|---------|-------|
| aws-cdk-lib | ^2.279.0 (pinned via package-lock.json) | AWS CDK construct library |
| aws-cdk | ^2.1151.0 (pinned via package-lock.json) | AWS CDK CLI; must be new enough to read the library's cloud assembly (2.1149.0 or later for aws-cdk-lib 2.279.0) |
| constructs | ^10.0.0 (pinned via package-lock.json) | CDK constructs base |
| boto3 | >=1.43.104 | AWS SDK for Python, bundled into both Lambda functions (the GA `agent-registry` clients and record custom metadata need 1.43.104 or later) |
| requests | >=2.31.0 (test script only) | HTTP client for end-to-end testing |
