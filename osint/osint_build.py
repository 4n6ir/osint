from aws_cdk import (
    Duration,
    RemovalPolicy,
    Size,
    Stack,
    aws_dynamodb as _dynamodb,
    aws_events as _events,
    aws_events_targets as _targets,
    aws_lambda as _lambda,
    aws_logs as _logs,
    aws_s3 as _s3
)

from constructs import Construct


class OsintBuild(Stack):

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        duckdb_layer: _lambda.LayerVersion,
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        account = Stack.of(self).account
        region = Stack.of(self).region

        table = _dynamodb.Table.from_table_name(self, 'source', table_name = 'source')
        addresses = _s3.Bucket.from_bucket_name(
            self, 'addresses',
            bucket_name = f'osint-addresses-{region}-{account}'
        )
        built = _s3.Bucket.from_bucket_name(
            self, 'built',
            bucket_name = f'osint-built-{region}-{account}'
        )

        build = _lambda.Function(
            self, 'build',
            runtime = _lambda.Runtime.PYTHON_3_14,
            architecture = _lambda.Architecture.ARM_64,
            code = _lambda.Code.from_asset('build'),
            handler = 'build.handler',
            layers = [duckdb_layer],
            environment = dict(
                DYNAMODB_TABLE = table.table_name,
                S3_ADDRESSES_BUCKET = addresses.bucket_name,
                S3_BUILT_BUCKET = built.bucket_name
            ),
            timeout = Duration.minutes(15),
            memory_size = 10240,
            ephemeral_storage_size = Size.mebibytes(10240),
            reserved_concurrent_executions = 1
        )

        _logs.LogGroup(
            self, 'logs',
            log_group_name = '/aws/lambda/' + build.function_name,
            retention = _logs.RetentionDays.ONE_WEEK,
            removal_policy = RemovalPolicy.DESTROY
        )

        table.grant_read_data(build)
        addresses.grant_read(build)
        built.grant_put(build, 'ips/*')

        event = _events.Rule(
            self, 'event',
            schedule = _events.Schedule.cron(
                minute = '5',
                hour = '*',
                month = '*',
                week_day = '*',
                year = '*'
            )
        )
        event.add_target(_targets.LambdaFunction(build))

        domains = _s3.Bucket.from_bucket_name(
            self, 'domains',
            bucket_name = f'osint-domains-{region}-{account}'
        )
        tld = _dynamodb.Table.from_table_name(self, 'tld', table_name = 'tld')
        dns = _lambda.Function(
            self, 'dns',
            runtime = _lambda.Runtime.PYTHON_3_14,
            architecture = _lambda.Architecture.ARM_64,
            code = _lambda.Code.from_asset('build'),
            handler = 'build.handler',
            layers = [duckdb_layer],
            environment = dict(
                BUILD_KIND = 'dns',
                TLD_TABLE = tld.table_name,
                DYNAMODB_TABLE = table.table_name,
                S3_DOMAINS_BUCKET = domains.bucket_name,
                S3_BUILT_BUCKET = built.bucket_name
            ),
            timeout = Duration.minutes(15),
            memory_size = 10240,
            ephemeral_storage_size = Size.mebibytes(10240),
            reserved_concurrent_executions = 1
        )
        _logs.LogGroup(
            self, 'dnslogs',
            log_group_name = '/aws/lambda/' + dns.function_name,
            retention = _logs.RetentionDays.ONE_WEEK,
            removal_policy = RemovalPolicy.DESTROY
        )
        table.grant_read_data(dns)
        tld.grant_read_data(dns)
        domains.grant_read(dns)
        built.grant_put(dns, 'dns/*')
        event.add_target(_targets.LambdaFunction(dns))
