import datetime

from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_lambda as _lambda,
    aws_s3 as _s3
)

from constructs import Construct


class OsintLayer(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        today = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')

        use2bucket = _s3.Bucket.from_bucket_name(
            self, 'use2',
            bucket_name = 'packages-use2-lukach-io'
        )

        self.duckdb = _lambda.LayerVersion(
            self, 'duckdb',
            layer_version_name = 'duckdb',
            description = today + ' deployment',
            code = _lambda.Code.from_bucket(
                bucket = use2bucket,
                key = 'duckdb.zip'
            ),
            compatible_architectures = [
                _lambda.Architecture.ARM_64
            ],
            compatible_runtimes = [
                _lambda.Runtime.PYTHON_3_14
            ],
            removal_policy = RemovalPolicy.DESTROY
        )
