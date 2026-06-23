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
import * as path from 'path';

export interface ToolQuotaStackProps extends cdk.StackProps {
  registryArn: string;
}

export class ToolQuotaStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: ToolQuotaStackProps) {
    super(scope, id, props);

    // --- DynamoDB: sliding-window usage counters ---
    const counterTable = new dynamodb.Table(this, 'QuotaCounters', {
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'ttl',
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // --- DynamoDB: per-agent quota overrides (Epic 5) ---
    const overrideTable = new dynamodb.Table(this, 'QuotaOverrides', {
      partitionKey: { name: 'agent_id', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'tool_name', type: dynamodb.AttributeType.STRING },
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
      environment: {
        COUNTER_TABLE: counterTable.tableName,
        OVERRIDE_TABLE: overrideTable.tableName,
        REGISTRY_ARN: props.registryArn,
        QUOTA_CACHE_TTL_SECONDS: '60',
      },
    });
    counterTable.grantReadWriteData(interceptorFn);
    overrideTable.grantReadData(interceptorFn);
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:SearchRegistryRecords'],
      resources: ['*'],
    }));
    interceptorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'ToolQuota' } },
    }));

    // --- Epic 4: CloudWatch Alarm + SNS for high denial rate ---
    const alertTopic = new sns.Topic(this, 'QuotaAlertTopic', {
      displayName: 'Tool Quota Denial Alerts',
    });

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
      ],
    });

    // --- Gateway with IAM auth and REQUEST interceptor ---
    const gateway = new agentcore.Gateway(this, 'QuotaGateway', {
      gatewayName: 'tool-quota-gw',
      description: 'Gateway with quota enforcement via Agent Registry metadata',
      authorizerConfiguration: agentcore.GatewayAuthorizer.usingAwsIam(),
      exceptionLevel: agentcore.GatewayExceptionLevel.DEBUG,
      interceptorConfigurations: [
        agentcore.LambdaInterceptor.forRequest(interceptorFn, { passRequestHeaders: true }),
      ],
    });

    // --- Sample tool Lambda (for testing) ---
    const sampleToolFn = new lambda.Function(this, 'SampleTool', {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'sample_tool.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'sample_tool')),
      timeout: cdk.Duration.seconds(10),
    });
    gateway.addLambdaTarget('SampleToolTarget', {
      gatewayTargetName: 'sample-tool-target',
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
      environment: { REGISTRY_ARN: props.registryArn },
    });
    validatorFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-agentcore:GetRegistryRecord', 'bedrock-agentcore:UpdateRegistryRecordStatus'],
      resources: [`${props.registryArn}/*`],
    }));

    // --- EventBridge: trigger validation on record submission ---
    new events.Rule(this, 'RecordSubmittedRule', {
      eventPattern: {
        source: ['aws.bedrock-agentcore'],
        detailType: ['Registry Record State changed to Pending Approval'],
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
  }
}
