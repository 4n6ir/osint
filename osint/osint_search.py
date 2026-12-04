from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_iam as _iam,
    aws_lambda as _lambda,
    aws_logs as _logs,
    aws_ssm as _ssm
)
from constructs import Construct


class OsintSearch(Stack):

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        duckdb_layer: _lambda.LayerVersion,
        **kwargs
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        accounts = {
            name: _ssm.StringParameter.value_for_string_parameter(self, f'/account/{name}')
            for name in ('api', 'beta', 'agent')
        }
        for name in ('ips', 'dns', 'attrib'):
            function = _lambda.Function(
                self, name,
                function_name = name,
                runtime = _lambda.Runtime.PYTHON_3_14,
                architecture = _lambda.Architecture.ARM_64,
                code = _lambda.Code.from_asset('code'),
                handler = f'{name}.handler',
                layers = [duckdb_layer],
                timeout = Duration.seconds(30),
                memory_size = {'ips': 512, 'dns': 1024, 'attrib': 256}[name]
            )
            _logs.LogGroup(
                self, name + 'logs',
                log_group_name = '/aws/lambda/' + name,
                retention = _logs.RetentionDays.ONE_WEEK,
                removal_policy = RemovalPolicy.DESTROY
            )
            for caller, account in accounts.items():
                function.add_permission(
                    caller,
                    principal = _iam.AccountPrincipal(account),
                    action = 'lambda:InvokeFunction'
                )
                function.add_permission(
                    caller + 'Gateway',
                    principal = _iam.ServicePrincipal('apigateway.amazonaws.com'),
                    action = 'lambda:InvokeFunction',
                    source_account = account,
                    source_arn = f'arn:{self.partition}:execute-api:{self.region}:{account}:*/*/*/*'
                )
