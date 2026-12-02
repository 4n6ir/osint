from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as _dynamodb,
    aws_events as _events,
    aws_events_targets as _targets,
    aws_lambda as _lambda,
    aws_logs as _logs
)
from constructs import Construct


class OsintTld(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        table = _dynamodb.Table.from_table_name(self, 'table', table_name = 'tld')
        refresh = _lambda.Function(
            self, 'tld',
            runtime = _lambda.Runtime.PYTHON_3_14,
            architecture = _lambda.Architecture.ARM_64,
            code = _lambda.Code.from_asset('tld'),
            handler = 'tld.handler',
            environment = dict(TLD_TABLE = table.table_name),
            timeout = Duration.seconds(60),
            memory_size = 256,
            reserved_concurrent_executions = 1
        )
        table.grant_write_data(refresh)
        _logs.LogGroup(
            self, 'logs',
            log_group_name = '/aws/lambda/' + refresh.function_name,
            retention = _logs.RetentionDays.ONE_WEEK,
            removal_policy = RemovalPolicy.DESTROY
        )
        event = _events.Rule(
            self, 'event',
            schedule = _events.Schedule.cron(
                minute = '0', hour = '0', month = '*', week_day = '*', year = '*'
            )
        )
        event.add_target(_targets.LambdaFunction(refresh))
