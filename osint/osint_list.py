from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as _dynamodb,
    aws_events as _events,
    aws_events_targets as _targets,
    aws_lambda as _lambda,
    aws_logs as _logs,
    aws_sqs as _sqs
)

from constructs import Construct

class OsintList(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        table = _dynamodb.Table.from_table_name(
            self, 'source',
            table_name = 'source'
        )

        dlq = _sqs.Queue(
            self, 'dlq',
            queue_name = 'osint-download-dlq',
            retention_period = Duration.days(14),
            enforce_ssl = True
        )

        queue = _sqs.Queue(
            self, 'queue',
            queue_name = 'osint-download',
            visibility_timeout = Duration.minutes(15),
            enforce_ssl = True,
            dead_letter_queue = _sqs.DeadLetterQueue(
                max_receive_count = 3,
                queue = dlq
            )
        )

        listfn = _lambda.Function(
            self, 'list',
            runtime = _lambda.Runtime.PYTHON_3_14,
            architecture = _lambda.Architecture.ARM_64,
            code = _lambda.Code.from_asset('list'),
            handler = 'list.handler',
            environment = dict(
                DYNAMODB_TABLE = 'source',
                SQS_QUEUE_URL = queue.queue_url
            ),
            timeout = Duration.seconds(60),
            memory_size = 256
        )

        _logs.LogGroup(
            self, 'logs',
            log_group_name = '/aws/lambda/' + listfn.function_name,
            retention = _logs.RetentionDays.ONE_WEEK,
            removal_policy = RemovalPolicy.DESTROY
        )

        table.grant_read_data(listfn)
        queue.grant_send_messages(listfn)

        event = _events.Rule(
            self, 'event',
            schedule = _events.Schedule.cron(
                minute = '0',
                hour = '*',
                month = '*',
                week_day = '*',
                year = '*'
            )
        )

        event.add_target(_targets.LambdaFunction(listfn))
