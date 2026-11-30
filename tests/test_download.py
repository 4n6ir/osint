import json
import os
import unittest
from unittest.mock import Mock, patch

from download import download


class DownloadTests(unittest.TestCase):
    def test_shared_dns_formats(self):
        cases = {
            'Example.COM.': 'example.com',
            '*.Example.COM': 'example.com',
            '0.0.0.0 Example.COM': 'example.com',
            '::1 Example.COM': 'example.com',
            '123\tExample.COM\t2026-11-30T00:00:00Z': 'example.com',
            'example.com,Possible C2 domain': 'example.com',
            '123,"https://user:pass@Example.COM:8443/path,a?x=1",https://report.example.org/123': 'example.com',
            'https://Example.COM/path#fragment': 'example.com',
            'BÜCHER.de': 'xn--bcher-kva.de',
            'mail._domainkey.example.com': 'mail._domainkey.example.com',
        }
        for line, expected in cases.items():
            with self.subTest(line=line):
                self.assertEqual(download.parse_dns(line), expected)

    def test_rejects_non_domains(self):
        for line in (
            '127.0.0.1', '127.0.0.1 localhost.localdomain', 'https://127.0.0.1/path,https://report.example.org',
            'https://[2001:db8::1]/', 'https://[broken/', 'phish_id,url,submission_time',
            'user@example.com', 'example..com', '-bad.example', 'bad-.example',
            'example.com/path', '<html>example.com</html>', 'a' * 64 + '.com',
        ):
            with self.subTest(line=line):
                self.assertIsNone(download.parse_dns(line))

    def test_single_ips_still_normalized(self):
        for line, expected in (
            ('1.2.3.4/32', '1.2.3.4'), ('2001:db8::1/128', '2001:db8::1'),
            ('193.47.62.153\t10', '193.47.62.153'),
            ('2026-11-30\t2026-11-30\t1.2.3.4\tminer', '1.2.3.4'),
        ):
            with self.subTest(line=line):
                self.assertEqual(str(download.parse_ip(line)), expected)
        self.assertIsNone(download.parse_ip('1.2.3.0/24'))

    def test_handler_routes_deduplicates_and_summarizes(self):
        item = {'pk': 'DL#', 'sk': 'DL#test', 'fname': 'test', 'id': 33, 'kind': 'dns', 'run': 'yes', 'link': 'https://feed.example'}
        resources = {'dynamodb': Mock(), 's3': Mock()}
        uploads = []

        def fetch(link, headers, path):
            with open(path, 'w') as stream:
                stream.write('\ufeff  # comment\n! comment\n0.0.0.0 Example.COM # inline\nhttps://example.com/path\n*.Other.COM\ninvalid\n127.0.0.1\n')

        def upload(path, bucket, name, **kwargs):
            with open(path) as stream:
                uploads.append((bucket, name, stream.read()))

        resources['s3'].meta.client.upload_file.side_effect = upload
        with patch.dict(os.environ, {'GITHUB_URL': 'https://github.com/jblukach/osint', 'DYNAMODB_TABLE': 'source', 'S3_DOMAINS_BUCKET': 'domains'}):
            with patch.object(download.boto3, 'resource', side_effect=lambda name: resources[name]), patch.object(download, 'download', side_effect=fetch):
                with self.assertLogs(level='WARNING') as logs:
                    download.handler({'Records': [{'body': json.dumps(item)}]}, None)
        self.assertEqual(uploads, [('domains', 'test.csv', 'example.com,0,33\nother.com,0,33\n')])
        self.assertEqual(len(logs.output), 1)
        self.assertIn('FORMAT DL#test 2 skipped, first: invalid', logs.output[0])

    def test_empty_result_does_not_upload(self):
        item = {'pk': 'DL#', 'sk': 'DL#test', 'fname': 'test', 'id': 33, 'kind': 'dns', 'link': 'https://feed.example'}
        resources = Mock()

        def fetch(link, headers, path):
            with open(path, 'w') as stream:
                stream.write('invalid\n')

        with patch.dict(os.environ, {'GITHUB_URL': 'https://github.com/jblukach/osint', 'DYNAMODB_TABLE': 'source', 'S3_DOMAINS_BUCKET': 'domains'}):
            with patch.object(download.boto3, 'resource', return_value=resources), patch.object(download, 'download', side_effect=fetch):
                with self.assertLogs(level='ERROR'), self.assertRaisesRegex(ValueError, 'No valid indicators'):
                    download.handler({'Records': [{'body': json.dumps(item)}]}, None)
        resources.meta.client.upload_file.assert_not_called()


if __name__ == '__main__':
    unittest.main()
