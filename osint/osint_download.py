from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as _dynamodb,
    aws_lambda as _lambda,
    aws_lambda_event_sources as _sources,
    aws_logs as _logs,
    aws_s3 as _s3,
    aws_sqs as _sqs
)

from constructs import Construct

class OsintDownload(Stack):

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

        table = _dynamodb.Table.from_table_name(
            self, 'source',
            table_name = 'source'
        )

        queue = _sqs.Queue.from_queue_arn(
            self, 'queue',
            queue_arn = f'arn:aws:sqs:{region}:{account}:osint-download'
        )

        domains = _s3.Bucket.from_bucket_name(
            self, 'domains',
            bucket_name = f'osint-domains-{region}-{account}'
        )

        addresses = _s3.Bucket.from_bucket_name(
            self, 'addresses',
            bucket_name = f'osint-addresses-{region}-{account}'
        )

        download = _lambda.Function(
            self, 'download',
            runtime = _lambda.Runtime.PYTHON_3_14,
            architecture = _lambda.Architecture.ARM_64,
            code = _lambda.Code.from_asset('download'),
            handler = 'download.handler',
            environment = dict(
                DYNAMODB_TABLE = 'source',
                S3_DOMAINS_BUCKET = domains.bucket_name,
                S3_ADDRESSES_BUCKET = addresses.bucket_name,
                GITHUB_URL = 'https://github.com/jblukach/osint'
            ),
            timeout = Duration.minutes(15),
            memory_size = 1024
        )

        _logs.LogGroup(
            self, 'logs',
            log_group_name = '/aws/lambda/' + download.function_name,
            retention = _logs.RetentionDays.ONE_WEEK,
            removal_policy = RemovalPolicy.DESTROY
        )

        table.grant_write_data(download)
        domains.grant_put(download)
        addresses.grant_put(download)

        download.add_event_source(
            _sources.SqsEventSource(
                queue,
                batch_size = 1
            )
        )
