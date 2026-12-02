from aws_cdk import (
    RemovalPolicy,
    Stack,
    aws_dynamodb as _dynamodb
)

from constructs import Construct

class OsintDb(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        _dynamodb.TableV2(
            self, 'source',
            table_name = 'source',
            partition_key = _dynamodb.Attribute(
                name = 'pk',
                type = _dynamodb.AttributeType.STRING
            ),
            sort_key = _dynamodb.Attribute(
                name = 'sk',
                type = _dynamodb.AttributeType.STRING
            ),
            billing = _dynamodb.Billing.on_demand(),
            point_in_time_recovery_specification = _dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled = True
            ),
            removal_policy = RemovalPolicy.RETAIN
        )

        _dynamodb.TableV2(
            self, 'tld',
            table_name = 'tld',
            partition_key = _dynamodb.Attribute(name = 'pk', type = _dynamodb.AttributeType.STRING),
            sort_key = _dynamodb.Attribute(name = 'sk', type = _dynamodb.AttributeType.STRING),
            billing = _dynamodb.Billing.on_demand(),
            removal_policy = RemovalPolicy.RETAIN
        )
