import base64
import datetime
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
                if FunctionName == 'attrib':
                    payload = self.s3[region].put_object.call_args.kwargs['Body']
                else:
                    payload = self.packages[(region, FunctionName)]
                return {
                    'LastUpdateStatus': 'Successful',
                    'CodeSha256': base64.b64encode(hashlib.sha256(payload).digest()).decode('ascii')
                }
            self.lambdas[region].get_function_configuration.side_effect = configuration
            self.s3[region].upload_file.side_effect = (
                lambda path, bucket, key, region=region:
                self.packages.__setitem__((region, key.removesuffix('.zip')), Path(path).read_bytes())
            )
        self.packages = {}
        def download(bucket, key, path):
            Path(path).write_bytes({
                'ips.py': Path('code/ips.py').read_bytes(),
                'ips/ips.duckdb': b'example database',
                'dns.py': Path('code/dns.py').read_bytes(),
                'dns/dns.duckdb': b'example DNS database'
            }[key])
        self.s3['us-east-2'].download_file.side_effect = download
        self.s3['us-east-2'].head_object.return_value = {
            'LastModified': datetime.datetime(2026, 12, 4, 11, 6, tzinfo=datetime.timezone.utc)
        }

        self.env = patch.dict(os.environ, {
            'DYNAMODB_TABLE': 'source', 'TLD_TABLE': 'tld', 'ACCOUNT_ID': '123456789012'
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        resource = patch.object(update.boto3, 'resource')
        resource.start().return_value.Table.return_value = self.table
        self.table.get_item.return_value = {'Item': {'tlds': {'com', 'net'}}}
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
        self.table.get_item.assert_called_once_with(
            Key={'pk': 'TLD#', 'sk': 'TLD#'}, ConsistentRead=True
        )
        packages = []
        for region in update.REGIONS:
            bucket = f'osint-built-{region}-123456789012'
            upload = self.s3[region].put_object.call_args.kwargs
            self.assertEqual((upload['Bucket'], upload['Key']), (bucket, 'attrib.zip'))
            packages.append(upload['Body'])
            self.assertEqual(self.lambdas[region].update_function_code.call_args_list, [
                unittest.mock.call(FunctionName='attrib', S3Bucket=bucket, S3Key='attrib.zip'),
                unittest.mock.call(FunctionName='ips', S3Bucket=bucket, S3Key='ips.zip'),
                unittest.mock.call(FunctionName='dns', S3Bucket=bucket, S3Key='dns.zip')
            ])
            self.assertEqual(self.lambdas[region].get_waiter.return_value.wait.call_count, 3)
            self.assertEqual(self.s3[region].upload_file.call_count, 2)
            self.assertEqual(self.s3[region].upload_file.call_args.args[1:], (bucket, 'dns.zip'))
            with zipfile.ZipFile(io.BytesIO(self.packages[(region, 'ips')])) as archive:
                self.assertEqual(set(archive.namelist()), {'ips.py', 'ips.duckdb'})
                self.assertEqual(archive.read('ips.duckdb'), b'example database')
            with zipfile.ZipFile(io.BytesIO(self.packages[(region, 'dns')])) as archive:
                self.assertEqual(set(archive.namelist()), {'dns.py', 'dns.duckdb', 'tld.json'})
                self.assertEqual(archive.read('dns.duckdb'), b'example DNS database')
                self.assertEqual(json.loads(archive.read('tld.json')), ['com', 'net'])
        for name in ('ips', 'dns'):
            self.assertEqual(len({self.packages[(region, name)] for region in update.REGIONS}), 1)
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
                'addresses': {'count': 4, 'sources': [
                    {'source': 'ip-one', 'status': 'error'},
                    {'source': 'ip-two', 'status': 'error'},
                    {'source': 'disabled', 'status': 'off'},
                    {'source': 'ip-one', 'status': 'on'}
                ]},
                'domains': {'count': 2, 'sources': [
                    {'source': 'dns-one', 'status': 'error'},
                    {'source': 'dns-two', 'status': 'on'}
                ]}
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

    def test_scheduled_update_requires_both_current_hour_databases(self):
        update.handler({'source': 'aws.events', 'time': '2026-12-04T11:10:00Z'}, None)
        self.assertEqual(self.s3['us-east-2'].head_object.call_args_list, [
            unittest.mock.call(Bucket='osint-built-us-east-2-123456789012', Key='ips/ips.duckdb'),
            unittest.mock.call(Bucket='osint-built-us-east-2-123456789012', Key='dns/dns.duckdb')
        ])
        for region in update.REGIONS:
            self.assertEqual(self.lambdas[region].update_function_code.call_count, 3)

    def test_scheduled_update_never_publishes_stale_or_wrong_hour_databases(self):
        for key in ('ips/ips.duckdb', 'dns/dns.duckdb'):
            for hour in (10, 12):
                with self.subTest(key=key, hour=hour):
                    self.table.query.side_effect = None
                    self.table.query.return_value = {'Items': []}
                    self.s3['us-east-2'].head_object.side_effect = lambda Bucket, Key: {
                        'LastModified': datetime.datetime(
                            2026, 12, 4, hour if Key == key else 11, 5, tzinfo=datetime.timezone.utc
                        )
                    }
                    with self.assertRaisesRegex(RuntimeError, 'was not built for'):
                        update.handler({'source': 'aws.events', 'time': '2026-12-04T11:10:00Z'}, None)
                    for region in update.REGIONS:
                        self.s3[region].put_object.assert_not_called()
                        self.s3[region].upload_file.assert_not_called()
                        self.lambdas[region].update_function_code.assert_not_called()

    def test_missing_database_blocks_scheduled_but_not_manual_update(self):
        self.s3['us-east-2'].head_object.side_effect = RuntimeError('database unavailable')
        with self.assertRaisesRegex(RuntimeError, 'database unavailable'):
            update.handler({'source': 'aws.events', 'time': '2026-12-04T11:10:00Z'}, None)
        for region in update.REGIONS:
            self.lambdas[region].update_function_code.assert_not_called()
        self.table.query.side_effect = None
        self.table.query.return_value = {'Items': []}
        update.handler({}, None)
        for region in update.REGIONS:
            self.assertEqual(self.lambdas[region].update_function_code.call_count, 3)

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

    def test_ip_package_limit_prevents_ip_deployment_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(update.tempfile, 'tempdir', directory), patch.object(update, 'MAX_UNZIPPED_BYTES', 1):
                with self.assertRaisesRegex(ValueError, 'uncompressed size limit'):
                    update.handler({}, None)
            self.assertEqual(os.listdir(directory), [])
        for region in update.REGIONS:
            self.s3[region].upload_file.assert_not_called()

    def test_missing_tld_snapshot_prevents_search_deployments(self):
        self.table.get_item.return_value = {}
        with self.assertRaisesRegex(ValueError, 'TLD snapshot'):
            update.handler({}, None)
        for region in update.REGIONS:
            self.s3[region].upload_file.assert_not_called()


if __name__ == '__main__':
    unittest.main()
