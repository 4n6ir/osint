from aws_cdk import (
    Duration,
    IgnoreMode,
    RemovalPolicy,
    Stack,
    aws_s3 as _s3,
    aws_s3_deployment as _deployment
)

from constructs import Construct

class OsintS3(Stack):

    def __init__(self, scope: Construct, construct_id: str, built_only: bool = False, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        account = Stack.of(self).account
        region = Stack.of(self).region

        for name in (('built',) if built_only else ('domains', 'addresses', 'built')):

            bucket = _s3.Bucket(
                self, name,
                bucket_name = f'osint-{name}-{region}-{account}',
                encryption = _s3.BucketEncryption.S3_MANAGED,
                block_public_access = _s3.BlockPublicAccess.BLOCK_ALL,
                enforce_ssl = True,
                versioned = False,
                removal_policy = RemovalPolicy.DESTROY,
                auto_delete_objects = True,
                lifecycle_rules = [] if name == 'built' else [
                    _s3.LifecycleRule(
                        expiration = Duration.days(1)
                    )
                ]
            )

            if name == 'built' and region == 'us-east-2':
                _deployment.BucketDeployment(
                    self, 'code',
                    sources = [_deployment.Source.asset(
                        'code',
                        exclude = ['*', '!ips.py', '!dns.py', '!attrib.py'],
                        ignore_mode = IgnoreMode.GIT
                    )],
                    destination_bucket = bucket,
                    prune = False,
                    retain_on_delete = True
                )
