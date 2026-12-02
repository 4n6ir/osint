import datetime
import os
import shutil
import tempfile
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

import duckdb

from build import build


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
        client = patch.object(build.boto3, 'client', return_value=self.s3)
        client.start()
        self.addCleanup(client.stop)

    def assert_clean(self):
        self.assertFalse(any(name.startswith(build.TEMP_PREFIX) for name in os.listdir(self.directory.name)))

    def test_build_join_ranges_and_cleanup(self):
        before = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        build.handler({}, None)
        after = datetime.datetime.now(datetime.timezone.utc)
        self.s3.upload_file.assert_called_once()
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


if __name__ == '__main__':
    unittest.main()
