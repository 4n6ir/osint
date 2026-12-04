import base64
import hashlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from update import update


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.table = Mock()
        self.table.query.side_effect = [
            {
                'Items': [
                    {'kind': 'ip', 'attrib': 'ip-one', 'run': 'yes'},
                    {'kind': 'ip', 'attrib': 'disabled', 'run': 'no'},
                    {'kind': 'dns', 'attrib': 'dns-one', 'run': '2026-12-01'}
                ],
                'LastEvaluatedKey': {'pk': 'DL#', 'sk': 'first'}
            },
            {'Items': [
                {'kind': 'ip', 'attrib': 'ip-two'},
                {'kind': 'ip', 'attrib': 'ip-one'},
                {'kind': 'dns', 'attrib': 'dns-two', 'run': 'yes'},
                {'kind': 'other', 'attrib': 'ignored'}
            ]}
        ]
        self.s3 = {region: Mock() for region in update.REGIONS}
        self.lambdas = {region: Mock() for region in update.REGIONS}
        source = Path('code/attrib.py').read_bytes()
        self.s3['us-east-2'].get_object.return_value = {'Body': io.BytesIO(source)}
        for region in update.REGIONS:
            def configuration(FunctionName, region=region):
                payload = self.s3[region].put_object.call_args.kwargs['Body']
                return {
                    'LastUpdateStatus': 'Successful',
                    'CodeSha256': base64.b64encode(hashlib.sha256(payload).digest()).decode('ascii')
                }
            self.lambdas[region].get_function_configuration.side_effect = configuration

        self.env = patch.dict(os.environ, {'DYNAMODB_TABLE': 'source', 'ACCOUNT_ID': '123456789012'})
        self.env.start()
        self.addCleanup(self.env.stop)
        resource = patch.object(update.boto3, 'resource')
        resource.start().return_value.Table.return_value = self.table
        self.addCleanup(resource.stop)
        client = patch.object(
            update.boto3, 'client',
            side_effect=lambda service, region_name: (
                self.s3[region_name] if service == 's3' else self.lambdas[region_name]
            )
        )
        client.start()
        self.addCleanup(client.stop)

    def test_packages_snapshot_and_deploys_to_each_region(self):
        update.handler({}, None)
        self.assertEqual(self.table.query.call_count, 2)
        condition = self.table.query.call_args_list[0].kwargs['KeyConditionExpression'].get_expression()
        self.assertEqual(condition['values'][0].name, 'pk')
        self.assertEqual(condition['values'][1], 'DL#')
        self.assertEqual(self.table.query.call_args.kwargs['ExclusiveStartKey'], {'pk': 'DL#', 'sk': 'first'})
        self.s3['us-east-2'].get_object.assert_called_once_with(
            Bucket='osint-built-us-east-2-123456789012', Key='attrib.py'
        )
        packages = []
        for region in update.REGIONS:
            bucket = f'osint-built-{region}-123456789012'
            upload = self.s3[region].put_object.call_args.kwargs
            self.assertEqual((upload['Bucket'], upload['Key']), (bucket, 'attrib.zip'))
            packages.append(upload['Body'])
            self.lambdas[region].update_function_code.assert_called_once_with(
                FunctionName='attrib', S3Bucket=bucket, S3Key='attrib.zip'
            )
            self.lambdas[region].get_waiter.return_value.wait.assert_called_once_with(FunctionName='attrib')
        self.assertTrue(all(payload == packages[0] for payload in packages))
        with zipfile.ZipFile(io.BytesIO(packages[0])) as archive, tempfile.TemporaryDirectory() as directory:
            self.assertEqual(set(archive.namelist()), {'attrib.py', 'attrib.json'})
            for name in archive.namelist():
                Path(directory, name).write_bytes(archive.read(name))
            spec = importlib.util.spec_from_file_location('packaged_attrib', Path(directory, 'attrib.py'))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            result = module.handler({}, None)
        self.assertEqual(result['headers']['Content-Type'], 'application/json')
        self.assertEqual(result['body'], json.dumps({
            'attribution': {
                'addresses': {'count': 3, 'sources': ['ip-one', 'ip-two', 'ip-one']},
                'domains': {'count': 2, 'sources': ['dns-one', 'dns-two']}
            }
        }, indent=2))

    def test_empty_sources_have_zero_counts(self):
        self.table.query.side_effect = None
        self.table.query.return_value = {'Items': []}
        update.handler({}, None)
        payload = self.s3['us-east-1'].put_object.call_args.kwargs['Body']
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            attribution = json.loads(archive.read('attrib.json'))
        self.assertEqual(attribution, {'attribution': {
            'addresses': {'count': 0, 'sources': []},
            'domains': {'count': 0, 'sources': []}
        }})

    def test_failed_or_mismatched_update_is_reported(self):
        self.lambdas['us-east-1'].get_function_configuration.side_effect = None
        self.lambdas['us-east-1'].get_function_configuration.return_value = {
            'LastUpdateStatus': 'Successful', 'CodeSha256': 'wrong'
        }
        with self.assertRaisesRegex(RuntimeError, 'hash in us-east-1'):
            update.handler({}, None)
        self.s3['us-east-2'].put_object.assert_not_called()

    def test_source_read_failure_does_not_deploy(self):
        self.s3['us-east-2'].get_object.side_effect = RuntimeError('source unavailable')
        with self.assertRaisesRegex(RuntimeError, 'source unavailable'):
            update.handler({}, None)
        for region in update.REGIONS:
            self.s3[region].put_object.assert_not_called()

    def test_failed_update_status_is_reported(self):
        self.lambdas['us-east-1'].get_function_configuration.side_effect = None
        self.lambdas['us-east-1'].get_function_configuration.return_value = {
            'LastUpdateStatus': 'Failed', 'LastUpdateStatusReason': 'bad package'
        }
        with self.assertRaisesRegex(RuntimeError, 'bad package'):
            update.handler({}, None)


if __name__ == '__main__':
    unittest.main()
