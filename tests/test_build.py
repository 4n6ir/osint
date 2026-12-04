import datetime
import os
import shutil
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import duckdb

from build import build
from tld import tld


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = os.path.join(self.directory.name, 'result.duckdb')
        self.table = Mock()
        self.table.query.side_effect = [
            {'Items': [{'id': Decimal(1), 'attrib': 'first'}], 'LastEvaluatedKey': {'pk': 'DL#'}},
            {'Items': [{'id': '2', 'attrib': 'second'}]}
        ]
        self.s3 = Mock()
        self.s3.get_paginator.return_value.paginate.return_value = [{
            'Contents': [{'Key': 'one.csv', 'Size': 50}, {'Key': 'two.csv', 'Size': 25}]
        }]
        self.feeds = {
            'one.csv': '1.2.3.4,4,1\n2001:db8::1,6,2\n::ffff:102:304,6,1\n',
            'two.csv': '1.2.3.5,4,2\n1.2.3.4,4,2\n'
        }

        def download(bucket, key, path):
            with open(path, 'w') as stream:
                stream.write(self.feeds[key])

        self.s3.download_file.side_effect = download
        self.s3.upload_file.side_effect = lambda path, bucket, key: shutil.copyfile(path, self.output)
        self.env = patch.dict(os.environ, {
            'DYNAMODB_TABLE': 'source',
            'S3_ADDRESSES_BUCKET': 'addresses',
            'S3_BUILT_BUCKET': 'built'
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.tempdir = patch.object(build.tempfile, 'tempdir', self.directory.name)
        self.tempdir.start()
        self.addCleanup(self.tempdir.stop)
        resource = patch.object(build.boto3, 'resource')
        resource.start().return_value.Table.return_value = self.table
        self.addCleanup(resource.stop)
        client = patch.object(
            build.boto3, 'client',
            side_effect=lambda service: {'s3': self.s3}[service]
        )
        self.client = client.start()
        self.addCleanup(client.stop)

    def assert_clean(self):
        self.assertFalse(any(name.startswith(build.TEMP_PREFIX) for name in os.listdir(self.directory.name)))

    def test_build_join_ranges_and_cleanup(self):
        before = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        build.handler({}, None)
        after = datetime.datetime.now(datetime.timezone.utc)
        self.s3.upload_file.assert_called_once()
        self.client.assert_called_once_with('s3')
        self.assertEqual(self.s3.upload_file.call_args.args[1:], ('built', 'ips/ips.duckdb'))
        self.assert_clean()
        with duckdb.connect(self.output, read_only=True) as db:
            rows = db.execute("""
                SELECT ip, source.attrib FROM ips JOIN source USING (id)
                WHERE ip BETWEEN ? AND ? ORDER BY ip, source.attrib
            """, [build.pack_ip('1.2.3.4'), build.pack_ip('1.2.3.5')]).fetchall()
            self.assertEqual(rows, [
                (build.pack_ip('1.2.3.4'), 'first'),
                (build.pack_ip('1.2.3.4'), 'second'),
                (build.pack_ip('1.2.3.5'), 'second')
            ])
            self.assertEqual(db.execute('SELECT count(*) FROM ips').fetchone()[0], 5)
            self.assertNotEqual(build.pack_ip('1.2.3.4'), build.pack_ip('::ffff:102:304'))
            metadata = db.execute('SELECT last_updated FROM metadata').fetchall()
            self.assertEqual(db.execute('SELECT source_count FROM metadata').fetchone()[0], 2)
            self.assertEqual(len(metadata), 1)
            timestamp = metadata[0][0]
            self.assertRegex(timestamp, r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
            updated = datetime.datetime.strptime(timestamp, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)
            self.assertLessEqual(before, updated)
            self.assertLessEqual(updated, after)

    def test_missing_source_does_not_publish_and_cleans_up(self):
        self.feeds['two.csv'] = '1.2.3.5,4,99\n'
        with self.assertRaisesRegex(ValueError, 'No IP attribution for source id 99'):
            build.handler({}, None)
        self.s3.upload_file.assert_not_called()
        self.assert_clean()

    def test_cleans_abandoned_temporary_directory(self):
        abandoned = os.path.join(self.directory.name, build.TEMP_PREFIX + 'abandoned')
        os.mkdir(abandoned)
        self.feeds['one.csv'] = 'bad-ip,4,1\n'
        with self.assertRaises(Exception):
            build.handler({}, None)
        self.s3.upload_file.assert_not_called()
        self.assert_clean()

    def test_deadline_prevents_publication(self):
        context = Mock()
        context.get_remaining_time_in_millis.return_value = 30000
        with self.assertRaises(TimeoutError):
            build.handler({}, context)
        self.s3.upload_file.assert_not_called()

    def test_deadline_during_build_cleans_up(self):
        context = Mock()
        context.get_remaining_time_in_millis.side_effect = [60000, 60000, 60000, 30000]
        with self.assertRaises(TimeoutError):
            build.handler({}, context)
        self.s3.upload_file.assert_not_called()
        self.assert_clean()

    def test_dns_filters_tlds_deduplicates_and_keeps_attributions(self):
        self.feeds = {
            'one.csv': 'example.com,0,1\nexample.com,0,1\nmail.example.com,0,1\nbad.invalid,0,1\ncom,0,1\n',
            'two.csv': 'example.com,0,2\nexample.xn--p1ai,0,2\napi.mail.example.com,0,2\n'
        }
        with patch.dict(os.environ, {'BUILD_KIND': 'dns', 'S3_DOMAINS_BUCKET': 'domains'}):
            with patch.object(build, 'tlds', return_value={'com', 'xn--p1ai'}):
                with self.assertLogs(level='WARNING') as logs:
                    build.handler({}, None)
        self.assertIn('rejected 2 rows', logs.output[0])
        self.assertEqual(self.s3.upload_file.call_args.args[1:], ('built', 'dns/dns.duckdb'))
        self.client.assert_called_once_with('s3')
        self.assert_clean()
        with duckdb.connect(self.output, read_only=True) as db:
            self.assertEqual(db.execute(
                'SELECT sub, sld, tld, id FROM dns_records ORDER BY sld, sub, tld, id'
            ).fetchall(), [
                ('', 'example', 'com', 1), ('', 'example', 'com', 2),
                ('', 'example', 'xn--p1ai', 2), ('api.mail', 'example', 'com', 2),
                ('mail', 'example', 'com', 1)
            ])
            self.assertEqual(db.execute('SELECT domain, attrib FROM dns JOIN source USING (id) ORDER BY domain, attrib').fetchall(), [
                ('api.mail.example.com', 'second'), ('example.com', 'first'), ('example.com', 'second'),
                ('example.xn--p1ai', 'second'), ('mail.example.com', 'first')
            ])
            self.assertEqual(db.execute('SELECT count(*) FROM metadata').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT source_count FROM metadata').fetchone()[0], 2)

    def test_source_count_counts_csv_files_across_pages_only(self):
        self.feeds['third.csv'] = '1.2.3.6,4,1\n'
        self.s3.get_paginator.return_value.paginate.return_value = [
            {'Contents': [{'Key': 'one.csv', 'Size': 50}, {'Key': 'notes.txt', 'Size': 10}]},
            {'Contents': [{'Key': 'two.csv', 'Size': 25}, {'Key': 'third.csv', 'Size': 12}]}
        ]
        build.handler({}, None)
        with duckdb.connect(self.output, read_only=True) as db:
            self.assertEqual(db.execute('SELECT source_count FROM metadata').fetchone()[0], 3)

    def test_tld_fetch_failure_prevents_publication(self):
        with patch.dict(os.environ, {'BUILD_KIND': 'dns', 'S3_DOMAINS_BUCKET': 'domains'}):
            with patch.object(build, 'tlds', side_effect=RuntimeError('IANA unavailable')):
                with self.assertRaisesRegex(RuntimeError, 'IANA unavailable'):
                    build.handler({}, None)
        self.s3.upload_file.assert_not_called()
        self.assert_clean()

    def test_dns_all_invalid_tlds_does_not_publish(self):
        self.feeds = {'one.csv': 'bad.invalid,0,1\n', 'two.csv': 'other.invalid,0,2\n'}
        with patch.dict(os.environ, {'BUILD_KIND': 'dns', 'S3_DOMAINS_BUCKET': 'domains'}):
            with patch.object(build, 'tlds', return_value={'com'}):
                with self.assertLogs(level='WARNING'), self.assertRaisesRegex(ValueError, 'No dns indicators'):
                    build.handler({}, None)
        self.s3.upload_file.assert_not_called()
        self.assert_clean()

    def test_iana_response_validation(self):
        cases = [
            (200, b'# Version 20261202\nCOM\nXN--P1AI\n', {'com', 'xn--p1ai'}),
            (503, b'Unavailable', None),
            (200, b'<html>Error</html>', None),
            (200, b'# Version 20261202\n', None),
            (200, b'# Version 20261202\nCOM\nbad.label\n', None)
        ]
        for status, data, expected in cases:
            with self.subTest(status=status, data=data):
                with patch.object(tld.urllib3, 'PoolManager') as pool:
                    pool.return_value.request.return_value = Mock(status=status, data=data)
                    if expected is None:
                        with self.assertRaises((RuntimeError, ValueError)):
                            tld.fetch_tlds()
                    else:
                        self.assertEqual(tld.fetch_tlds(), expected)

    def test_tld_refresh_atomically_writes_snapshot(self):
        with patch.dict(os.environ, {'TLD_TABLE': 'tld'}):
            with patch.object(tld, 'fetch_tlds', return_value={'com', 'org'}):
                tld.handler({}, None)
        item = self.table.put_item.call_args.kwargs['Item']
        self.assertEqual(item['tlds'], {'com', 'org'})
        self.assertEqual(item['pk'], 'TLD#')
        self.assertEqual(item['sk'], 'TLD#')

    def test_failed_refresh_does_not_write(self):
        with patch.object(tld, 'fetch_tlds', side_effect=RuntimeError('IANA unavailable')):
            with self.assertRaises(RuntimeError):
                tld.handler({}, None)
        self.table.put_item.assert_not_called()

    def test_tlds_read_snapshot_or_fail_when_uninitialized(self):
        with patch.dict(os.environ, {'TLD_TABLE': 'tld'}):
            self.table.get_item.return_value = {'Item': {'tlds': {'com', 'org'}}}
            self.assertEqual(build.tlds(), {'com', 'org'})
            self.table.get_item.assert_called_with(
                Key={'pk': 'TLD#', 'sk': 'TLD#'}, ConsistentRead=True
            )
            self.table.get_item.return_value = {}
            with self.assertRaisesRegex(ValueError, 'not initialized'):
                build.tlds()


if __name__ == '__main__':
    unittest.main()
