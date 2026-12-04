import os
import unittest

os.environ.setdefault('JSII_RUNTIME_PACKAGE_CACHE_ROOT', os.path.expanduser('~/.jsii-package-cache'))

import aws_cdk as cdk
from aws_cdk.assertions import Template

from osint.osint_update import OsintUpdate


class UpdateStackTests(unittest.TestCase):
    def test_updater_can_read_each_regional_package(self):
        app = cdk.App()
        stack = OsintUpdate(
            app, 'Test', env=cdk.Environment(account='123456789012', region='us-east-2')
        )
        template = Template.from_stack(stack)
        policies = {
            **template.find_resources('AWS::IAM::Policy'),
            **template.find_resources('AWS::IAM::ManagedPolicy')
        }
        statements = [
            statement
            for policy in policies.values()
            for statement in policy['Properties']['PolicyDocument']['Statement']
            if statement['Effect'] == 'Allow' and 's3:GetObject*' in statement['Action']
        ]
        resources = [resource for statement in statements for resource in statement['Resource']]
        for region in ('us-east-1', 'us-east-2', 'us-west-2'):
            for name in ('attrib', 'ips', 'dns'):
                with self.subTest(region=region, name=name):
                    self.assertIn({
                        'Fn::Join': ['', [
                            'arn:', {'Ref': 'AWS::Partition'},
                            f':s3:::osint-built-{region}-123456789012/{name}.zip'
                        ]]
                    }, resources)


if __name__ == '__main__':
    unittest.main()
