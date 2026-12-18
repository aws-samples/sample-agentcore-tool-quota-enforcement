import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as agentcore from 'aws-cdk-lib/aws-bedrockagentcore';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cw_actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as path from 'path';

export interface ToolQuotaStackProps extends cdk.StackProps {
  registryArn: string;
}

/**
 * Team roles live under this IAM path: role/teams/<team>/<role-name>.
 * Quotas are counted per team, so every role under a team's path shares the team's quota.
 */
export const TEAM_PATH_PREFIX = 'teams';

/** The sample's Gateway target. Its Agent Registry record must have exactly this name. */
export const TARGET_NAME = 'sample-tool-target';

export class ToolQuotaStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ToolQuotaStackProps) {
    super(scope, id, props);

    // What the interceptor does when it can't check a quota (no approved record for the target,
    // an invalid quota, or a registry/DynamoDB error): 'closed' (default) denies, 'open' allows.
    // Log groups owned by the stack, so they are deleted with it (Lambda would otherwise create
    // /aws/lambda/<function> groups that outlive the stack and never expire).
    const logGroup = (id: string) => new logs.LogGroup(this, id, {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const failMode = this.node.tryGetContext('failMode') ?? 'closed';
    if (failMode !== 'closed' && failMode !== 'open') {
      throw new Error(`Invalid context failMode=${failMode}: use 'closed' or 'open'`);
    }

    // --- DynamoDB: sliding-window usage counters ---
    const counterTable = new dynamodb.Table(this, 'QuotaCounters', {
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'ttl',
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // --- DynamoDB: per-team exceptions to a target's quota (Epic 5) ---
    const overrideTable = new dynamodb.Table(this, 'TeamQuotaOverrides', {
      partitionKey: { name: 'team_id', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'target_name', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // --- Lambda: REQUEST interceptor (quota enforcement) ---
    const interceptorFn = new lambda.Function(this, 'QuotaInterceptor', {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'interceptor.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'interceptor'), {
        bundling: {
          image: lambda.Runtime.PYTHON_3_12.bundlingImage,
          local: {
            tryBundle(outputDir: string) {
              const { execSync } = require('child_process');
              const src = path.join(__dirname, '..', 'lambda', 'interceptor');
              execSync(`pip3 install -r ${src}/requirements.txt -t ${outputDir} --quiet`);
              execSync(`cp -r ${src}/*.py ${outputDir}/`);
              return true;
            },
          },
          command: ['bash', '-c', 'pip install -r requirements.txt -t /asset-output && cp -au . /asset-output'],
        },
      }),
      timeout: cdk.Duration.seconds(10),
      logGroup: logGroup('QuotaInterceptorLogs'),
      environment: {
        COUNTER_TABLE: counterTable.tableName,
        OVERRIDE_TABLE: overrideTable.tableName,
        REGISTRY_ARN: props.registryArn,
        QUOTA_CACHE_TTL_SECONDS: '60',
        TEAM_PATH_PREFIX,
        // Only roles in this account are mapped to teams. Add the IDs of other accounts
        // governed by the team-path SCP (comma-separated) to accept their team roles.
        TRUSTED_ACCOUNT_IDS: this.account,
        FAIL_MODE: failMode,
      },
    });
    // Only the actions the interceptor calls: counters are read and atomically updated,
    // team exceptions are only read.
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:GetItem', 'dynamodb:UpdateItem'],
      resources: [counterTable.tableArn],
    }));
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['dynamodb:GetItem'],
      resources: [overrideTable.tableArn],
    }));
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['agent-registry:SearchDiscoverableRegistryRecords'],
      resources: [props.registryArn],
    }));
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'ToolQuota' } },
    }));

    // --- Epic 4: CloudWatch Alarm + SNS for high denial rate ---
    // The topic is encrypted with a customer managed key. CloudWatch alarms can't publish to a
    // topic encrypted with the AWS managed key (alias/aws/sns), so the key policy lets the
    // CloudWatch service use this key. The default key policy still gives the account's IAM
    // policies access; in production, scope key administration to your deployment role.
    const alertKey = new kms.Key(this, 'QuotaAlertKey', {
      description: 'Encrypts the tool quota alert topic',
      enableKeyRotation: true,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      pendingWindow: cdk.Duration.days(7),
    });
    alertKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
      actions: ['kms:Decrypt', 'kms:GenerateDataKey*'],
      resources: ['*'],
      conditions: { StringEquals: { 'aws:SourceAccount': this.account } },
    }));
    const alertTopic = new sns.Topic(this, 'QuotaAlertTopic', {
      displayName: 'Tool Quota Denial Alerts',
      masterKey: alertKey,
      enforceSSL: true,
    });
    // enforceSSL gives the topic an explicit policy, which replaces SNS's default one, so allow
    // this account's CloudWatch alarms to publish.
    alertTopic.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
      actions: ['sns:Publish'],
      resources: [alertTopic.topicArn],
      conditions: {
        StringEquals: { 'aws:SourceAccount': this.account },
        ArnLike: { 'aws:SourceArn': `arn:${this.partition}:cloudwatch:${this.region}:${this.account}:alarm:*` },
      },
    }));

    const denialMetric = new cloudwatch.Metric({
      namespace: 'ToolQuota',
      metricName: 'QuotaDenialCount',
      statistic: 'Sum',
      period: cdk.Duration.minutes(5),
    });

    const denialAlarm = new cloudwatch.Alarm(this, 'HighDenialRateAlarm', {
      metric: denialMetric,
      threshold: 10,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      alarmDescription: 'High quota denial rate — more than 10 denials in 5 minutes',
    });
    denialAlarm.addAlarmAction(new cw_actions.SnsAction(alertTopic));

    // Quota checks that failed (no approved record for a target, an invalid quota, or a registry
    // or DynamoDB error). With FAIL_MODE=closed these calls were denied; with open they were allowed.
    const checkFailureMetric = new cloudwatch.Metric({
      namespace: 'ToolQuota',
      metricName: 'QuotaCheckFailure',
      statistic: 'Sum',
      period: cdk.Duration.minutes(5),
    });
    const checkFailureAlarm = new cloudwatch.Alarm(this, 'QuotaCheckFailureAlarm', {
      metric: checkFailureMetric,
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      alarmDescription: 'Quota checks failed in the last 5 minutes (unregistered target, invalid quota, or registry/DynamoDB error)',
    });
    checkFailureAlarm.addAlarmAction(new cw_actions.SnsAction(alertTopic));

    // --- Epic 4: CloudWatch Dashboard ---
    const invocationMetric = new cloudwatch.Metric({
      namespace: 'ToolQuota',
      metricName: 'ToolInvocationCount',
      statistic: 'Sum',
      period: cdk.Duration.minutes(5),
    });

    new cloudwatch.Dashboard(this, 'QuotaDashboard', {
      dashboardName: 'ToolQuota-Overview',
      widgets: [
        [
          new cloudwatch.GraphWidget({
            title: 'Tool Invocations (5min)',
            left: [invocationMetric],
            width: 12,
          }),
          new cloudwatch.GraphWidget({
            title: 'Quota Denials (5min)',
            left: [denialMetric],
            width: 12,
          }),
        ],
        [
          new cloudwatch.AlarmWidget({
            title: 'High Denial Rate Alarm',
            alarm: denialAlarm,
            width: 12,
          }),
          new cloudwatch.SingleValueWidget({
            title: 'Total Denials (last hour)',
            metrics: [denialMetric.with({ statistic: 'Sum', period: cdk.Duration.hours(1) })],
            width: 12,
          }),
        ],
        [
          new cloudwatch.AlarmWidget({
            title: 'Quota Check Failure Alarm',
            alarm: checkFailureAlarm,
            width: 12,
          }),
          new cloudwatch.GraphWidget({
            title: 'Quota Check Failures (5min)',
            left: [checkFailureMetric],
            width: 12,
          }),
        ],
      ],
    });

    // --- Gateway with IAM auth and REQUEST interceptor ---
    const gateway = new agentcore.Gateway(this, 'QuotaGateway', {
      gatewayName: 'tool-quota-gw',
      description: 'Gateway with quota enforcement via Agent Registry metadata',
      authorizerConfiguration: agentcore.GatewayAuthorizer.usingAwsIam(),
      interceptorConfigurations: [
        agentcore.LambdaInterceptor.forRequest(interceptorFn),
      ],
    });

    // --- Demo team roles (for the end-to-end test) ---
    // Two agents of the same team (they share one team quota) and one agent of another team
    // (its own counters; the deploy script gives it higher limits through an override item).
    // Any principal in this account that is allowed sts:AssumeRole can assume them. Each role
    // can only invoke this gateway. In production, roles under role/teams/<team>/ are created
    // by the platform team, and an SCP stops other teams from creating roles under that path.
    const demoRoles: Record<string, iam.Role> = {
      DemoTeamAgentA: this.teamRole('DemoTeamAgentA', 'demo-team'),
      DemoTeamAgentB: this.teamRole('DemoTeamAgentB', 'demo-team'),
      OtherTeamAgent: this.teamRole('OtherTeamAgent', 'demo-other-team'),
    };
    for (const role of Object.values(demoRoles)) {
      gateway.grantInvoke(role);
    }

    // --- Sample tool Lambda (for testing) ---
    const sampleToolFn = new lambda.Function(this, 'SampleTool', {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'sample_tool.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'sample_tool')),
      timeout: cdk.Duration.seconds(10),
      logGroup: logGroup('SampleToolLogs'),
    });
    gateway.addLambdaTarget('SampleToolTarget', {
      gatewayTargetName: TARGET_NAME,
      lambdaFunction: sampleToolFn,
      toolSchema: agentcore.ToolSchema.fromLocalAsset(
        path.join(__dirname, '..', 'lambda', 'sample_tool', 'tool-schema.json'),
      ),
    });

    // --- Lambda: Quota validation workflow ---
    const validatorFn = new lambda.Function(this, 'QuotaValidator', {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'validator.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'validator'), {
        bundling: {
          image: lambda.Runtime.PYTHON_3_12.bundlingImage,
          local: {
            tryBundle(outputDir: string) {
              const { execSync } = require('child_process');
              const src = path.join(__dirname, '..', 'lambda', 'validator');
              execSync(`pip3 install -r ${src}/requirements.txt -t ${outputDir} --quiet`);
              execSync(`cp -r ${src}/*.py ${outputDir}/`);
              return true;
            },
          },
          command: ['bash', '-c', 'pip install -r requirements.txt -t /asset-output && cp -au . /asset-output'],
        },
      }),
      timeout: cdk.Duration.seconds(30),
      logGroup: logGroup('QuotaValidatorLogs'),
      environment: { REGISTRY_ARN: props.registryArn },
    });
    validatorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['agent-registry:GetRegistryRecord', 'agent-registry:UpdateRegistryRecordStatus'],
      resources: [`${props.registryArn}/record/*`],
    }));

    // --- EventBridge: trigger validation on record submission ---
    new events.Rule(this, 'RecordSubmittedRule', {
      eventPattern: {
        source: ['aws.agent-registry'],
        detailType: ['Registry Record State changed to Pending Approval'],
        // Only this stack's registry (the event carries the registry's ID or ARN)
        detail: { registryId: [props.registryArn.split('/').pop()!, props.registryArn] },
      },
      targets: [new targets.LambdaFunction(validatorFn)],
    });

    // --- Outputs ---
    new cdk.CfnOutput(this, 'GatewayId', { value: gateway.gatewayId });
    new cdk.CfnOutput(this, 'GatewayUrl', { value: `https://${gateway.gatewayId}.gateway.bedrock-agentcore.${this.region}.amazonaws.com/mcp` });
    new cdk.CfnOutput(this, 'CounterTable', { value: counterTable.tableName });
    new cdk.CfnOutput(this, 'OverrideTable', { value: overrideTable.tableName });
    new cdk.CfnOutput(this, 'AlertTopic', { value: alertTopic.topicArn });
    new cdk.CfnOutput(this, 'DashboardUrl', { value: `https://${this.region}.console.aws.amazon.com/cloudwatch/home?region=${this.region}#dashboards/dashboard/ToolQuota-Overview` });
    new cdk.CfnOutput(this, 'RegistryArn', { value: props.registryArn });
    new cdk.CfnOutput(this, 'TargetName', { value: TARGET_NAME });
    new cdk.CfnOutput(this, 'FailMode', { value: failMode });
    for (const [name, role] of Object.entries(demoRoles)) {
      new cdk.CfnOutput(this, `${name}RoleArn`, { value: role.roleArn });
    }
  }

  /** An IAM role under the team path role/teams/<team>/ that agents of that team use. */
  private teamRole(id: string, team: string): iam.Role {
    return new iam.Role(this, id, {
      path: `/${TEAM_PATH_PREFIX}/${team}/`,
      assumedBy: new iam.AccountPrincipal(this.account),
      description: `Demo agent role for team ${team} (tool quota sample)`,
      maxSessionDuration: cdk.Duration.hours(1),
    });
  }
}
