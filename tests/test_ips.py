import base64
import importlib.util
import ipaddress
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb


spec = importlib.util.spec_from_file_location('ips_search', Path('code/ips.py'))
ips = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ips)


class IpsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        module_path = patch.object(ips, '__file__', str(Path(self.directory.name, 'ips.py')))
        module_path.start()
        self.addCleanup(module_path.stop)
        with duckdb.connect(str(Path(self.directory.name, 'ips.duckdb'))) as db:
            db.execute('CREATE TABLE ips (ip BLOB, id BIGINT)')
            db.execute('CREATE TABLE source (id BIGINT, attrib VARCHAR)')
            db.execute('CREATE TABLE metadata (last_updated VARCHAR, source_count BIGINT)')
            db.execute("INSERT INTO source VALUES (1, 'one'), (2, 'two')")
            db.execute("INSERT INTO metadata VALUES ('2026-12-01T00:00:00Z', 7)")
            rows = [
                ('1.2.3.7', 1), ('1.2.3.8', 1),
                ('1.2.3.20', 1), ('1.2.3.20', 1), ('1.2.3.20', 2),
                ('1.2.3.33', 2), ('1.2.3.34', 1),
                ('::', 1), ('::d', 2), ('::e', 1),
                ('::ffff:102:314', 2), ('ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff', 1)
            ]
            db.executemany('INSERT INTO ips VALUES (?, ?)', [
                (ips._key(ipaddress.ip_address(address)), source) for address, source in rows
            ])

    def test_exact_neighbors_multiple_invalid_and_boundaries(self):
        result = ips.handler({'ips': ['1.2.3.20', '::', 'invalid', '1.2.3.20']}, None)
        self.assertEqual(result['requested_count'], 4)
        self.assertEqual(result['last_updated'], '2026-12-01T00:00:00Z')
        self.assertEqual(result['source_count'], 7)
        self.assertEqual(result['results'][0], {
            'ip': '1.2.3.20', 'attribution': ['one', 'two'],
            'neighbors': [
                {'ip': '1.2.3.7', 'attribution': ['one']},
                {'ip': '1.2.3.8', 'attribution': ['one']},
                {'ip': '1.2.3.33', 'attribution': ['two']}
            ]
        })
        self.assertEqual(result['results'][1], {
            'ip': '::', 'attribution': ['one'],
            'neighbors': [{'ip': '::d', 'attribution': ['two']}]
        })
        self.assertIn('error', result['results'][2])
        self.assertEqual(result['results'][3], result['results'][0])
        last = ips.handler({'ip': 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'}, None)
        self.assertEqual(last['results'][0]['attribution'], ['one'])
        self.assertEqual(last['results'][0]['neighbors'], [])
        scoped = ips.handler({'ip': 'fe80::1%eth0'}, None)
        self.assertIn('error', scoped['results'][0])

    def test_http_paths_query_body_and_source_ip(self):
        events = [
            {'rawPath': '/ips/1.2.3.20'},
            {'rawPath': '/ips', 'rawQueryString': 'ip=1.2.3.20'},
            {'body': json.dumps({'ip': '1.2.3.20'})},
            {'body': base64.b64encode(b'["1.2.3.20"]').decode(), 'isBase64Encoded': True},
            {'rawPath': '/ips', 'requestContext': {'http': {'method': 'GET', 'sourceIp': '1.2.3.20'}}}
        ]
        for event in events:
            with self.subTest(event=event):
                result = ips.handler(event, None)
                self.assertEqual(result['statusCode'], 200)
                self.assertEqual(json.loads(result['body'])['results'][0]['ip'], '1.2.3.20')

    def test_mcp_lookup_and_validation(self):
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                   'params': {'name': 'ips_lookup', 'arguments': {'ip': '1.2.3.20'}}}
        response = json.loads(ips.handler({'body': json.dumps(request)}, None)['body'])
        self.assertEqual(response['result']['structuredContent']['results'][0]['attribution'], ['one', 'two'])
        request['method'] = 'tools/list'
        response = json.loads(ips.handler({'body': json.dumps(request)}, None)['body'])
        self.assertEqual(response['result']['tools'][0]['name'], 'ips_lookup')
        self.assertEqual(ips.handler({'body': '{'}, None)['statusCode'], 400)
        self.assertEqual(ips.handler({'body': 'x' * (ips.MAX_BODY_BYTES + 1)}, None)['statusCode'], 413)
        self.assertIn('error', ips.handler({'ips': ['1.2.3.4'] * 301}, None))
        self.assertIn('error', ips.handler({}, None))
        context = Mock()
        context.get_remaining_time_in_millis.return_value = 1000
        self.assertEqual(ips.handler({'rawPath': '/ips/1.2.3.20'}, context)['statusCode'], 503)

    def test_osint_source_ip_fallback_only_for_get_without_input(self):
        event = {
            'rawPath': '/osint/ips',
            'requestContext': {'http': {'method': 'GET', 'sourceIp': '1.2.3.20'}}
        }
        for path in ('/osint/ips', '/osint/ips/'):
            event['rawPath'] = path
            response = ips.handler(event, None)
            self.assertEqual(response['statusCode'], 200)
            self.assertEqual(json.loads(response['body'])['results'][0]['ip'], '1.2.3.20')
        event['rawQueryString'] = 'ip=1.2.3.33'
        self.assertEqual(json.loads(ips.handler(event, None)['body'])['results'][0]['ip'], '1.2.3.33')
        del event['rawQueryString']
        event['requestContext']['http']['method'] = 'POST'
        self.assertEqual(ips.handler(event, None)['statusCode'], 400)
        event['requestContext']['http']['method'] = 'GET'
        event['rawPath'] = '/other/ips'
        self.assertEqual(ips.handler(event, None)['statusCode'], 400)


if __name__ == '__main__':
    unittest.main()
