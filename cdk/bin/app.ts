#!/usr/bin/env node
import 'source-map-support/register';
import * as cdk from 'aws-cdk-lib';
import { ToolQuotaStack } from '../lib/tool-quota-stack';

const app = new cdk.App();
const registryArn = app.node.tryGetContext('registryArn');
if (!registryArn) {
  throw new Error('Missing context: registryArn. Use: npm run deploy');
}

cdk.Tags.of(app).add('project', 'tool-quota-enforcement');
new ToolQuotaStack(app, 'ToolQuotaStack', {
  registryArn,
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
