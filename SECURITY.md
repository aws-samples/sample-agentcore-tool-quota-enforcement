# Security Policy

## Disclaimer

This project is provided as sample/educational code and is NOT intended for production use without
additional security hardening. See the "Production Hardening Recommendations" section below.

## Reporting Vulnerabilities

If you discover a security vulnerability in this project, please report it by emailing
aws-security@amazon.com. Do not report security vulnerabilities through public GitHub issues.

## AWS Services Used

- Amazon DynamoDB — sliding-window usage counters and per-agent quota overrides
- AWS Bedrock AgentCore Gateway — API gateway with REQUEST interceptor for quota enforcement
- AWS Bedrock AgentCore Agent Registry — quota metadata storage and tool discovery
- AWS Lambda — interceptor (quota check), validator (metadata validation), sample tool
- Amazon EventBridge — triggers validation on registry record submission
- Amazon CloudWatch — metrics, alarms, and dashboard for observability
- Amazon SNS — alert notifications for high denial rates

## Prerequisites and Permissions

To deploy this solution, you need:

- An AWS account with permissions to create Lambda functions, DynamoDB tables, EventBridge rules,
  SNS topics, CloudWatch dashboards, and Bedrock AgentCore resources
- CDK bootstrapped in your target account/region: `npx cdk bootstrap`
- Node.js 18+ and Python 3.12+
- AWS CLI configured with credentials (`aws sts get-caller-identity` should work)

## Known Security Considerations

| Item | Category | Rationale |
|------|----------|-----------|
| `Resource: '*'` on `bedrock-agentcore:SearchRegistryRecords` | Security Debt | Data-plane search action does not support resource-level permissions; scoped at runtime via registryIds parameter |
| DynamoDB `RemovalPolicy.DESTROY` | Security Debt | Appropriate for sample — allows clean teardown. Production should use RETAIN. |
| Caret version ranges in package.json | Security Debt | Mitigated by committed package-lock.json. Pin exact versions for production. |
| Lambda env vars use default encryption | Security Debt | Variables contain table names and ARN (not secrets). KMS encryption recommended for production. |

## Production Hardening Recommendations

Before using this code in a production environment, implement the following changes:

- **DynamoDB**: Change `removalPolicy` to `RETAIN`, enable point-in-time recovery (`pointInTimeRecovery: true`), and add encryption with a customer-managed KMS key
- **Lambda**: Add `environmentEncryption` with a customer-managed KMS key for both Lambda functions
- **SNS**: Add KMS encryption on the alert topic if alert content contains sensitive information
- **Dependencies**: Pin exact versions in package.json (remove `^` prefix) and use Dependabot or Renovate for controlled dependency upgrades
- **IAM**: When Bedrock AgentCore adds resource-level permission support for `SearchRegistryRecords`, scope the policy to the specific registry ARN
- **Monitoring**: Add CloudTrail data events for DynamoDB table access and Lambda invocations
- **Deletion protection**: Enable deletion protection on DynamoDB tables for production workloads

## Resource Cleanup

To remove all resources deployed by this project:

```bash
npm run destroy    # or: python3 scripts/destroy.py
```

This runs `cdk destroy` to remove the CloudFormation stack, then deletes the Agent Registry and its records.

**Note**: DynamoDB tables use `RemovalPolicy.DESTROY`, so they will be deleted with the stack. In production, change to `RETAIN` to prevent accidental data loss.

## Dependencies

| Dependency | Version | Notes |
|------------|---------|-------|
| aws-cdk-lib | ^2.260.0 (pinned via package-lock.json) | AWS CDK construct library |
| constructs | ^10.0.0 (pinned via package-lock.json) | CDK constructs base |
| boto3 | >=1.42.0 | AWS SDK for Python (Lambda runtime — provided by Lambda layer) |
| requests | latest (test script only) | HTTP client for end-to-end testing |
