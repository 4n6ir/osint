from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as _dynamodb,
    aws_events as _events,
    aws_events_targets as _targets,
    aws_iam as _iam,
    aws_lambda as _lambda,
    aws_logs as _logs,
    aws_s3 as _s3
)
from constructs import Construct


class OsintUpdate(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        table = _dynamodb.Table.from_table_name(self, 'source', table_name='source')
        update = _lambda.Function(
            self, 'update',
            function_name='update',
            runtime=_lambda.Runtime.PYTHON_3_14,
            architecture=_lambda.Architecture.ARM_64,
            code=_lambda.Code.from_asset('update'),
            handler='update.handler',
            environment=dict(DYNAMODB_TABLE=table.table_name, TLD_TABLE='tld', ACCOUNT_ID=self.account),
            timeout=Duration.minutes(5),
            memory_size=512,
            reserved_concurrent_executions=1
        )
        _logs.LogGroup(
            self, 'logs',
            log_group_name='/aws/lambda/' + update.function_name,
            retention=_logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY
        )
        table.grant_read_data(update)
        tld = _dynamodb.Table.from_table_name(self, 'tld', table_name='tld')
        tld.grant_read_data(update)
        event = _events.Rule(
            self, 'event',
            schedule=_events.Schedule.cron(
                minute='10', hour='*', month='*', week_day='*', year='*'
            )
        )
        event.add_target(_targets.LambdaFunction(update))
        for region in ('us-east-1', 'us-east-2', 'us-west-2'):
            bucket = _s3.Bucket.from_bucket_name(
                self, f'built-{region}',
                bucket_name=f'osint-built-{region}-{self.account}'
            )
            bucket.grant_put(update, 'attrib.zip')
            bucket.grant_read(update, 'attrib.zip')
            bucket.grant_put(update, 'ips.zip')
            bucket.grant_read(update, 'ips.zip')
            bucket.grant_put(update, 'dns.zip')
            bucket.grant_read(update, 'dns.zip')
            if region == 'us-east-2':
                bucket.grant_read(update, 'attrib.py')
                bucket.grant_read(update, 'ips.py')
                bucket.grant_read(update, 'ips/ips.duckdb')
                bucket.grant_read(update, 'dns.py')
                bucket.grant_read(update, 'dns/dns.duckdb')
            update.add_to_role_policy(_iam.PolicyStatement(
                actions=['lambda:UpdateFunctionCode', 'lambda:GetFunction', 'lambda:GetFunctionConfiguration'],
                resources=[
                    f'arn:{self.partition}:lambda:{region}:{self.account}:function:{name}'
                    for name in ('attrib', 'ips', 'dns')
                ]
            ))
