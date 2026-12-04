import base64
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import duckdb


spec = importlib.util.spec_from_file_location('dns_search', Path('code/dns.py'))
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)


class DnsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        module_path = patch.object(dns, '__file__', str(Path(self.directory.name, 'dns.py')))
        module_path.start()
        self.addCleanup(module_path.stop)
        Path(self.directory.name, 'tld.json').write_text('["com", "net", "uk"]')
        self.path = str(Path(self.directory.name, 'dns.duckdb'))
        with duckdb.connect(self.path) as db:
            db.execute('CREATE TABLE dns_records (sub VARCHAR, sld VARCHAR, tld VARCHAR, id BIGINT)')
            db.execute('CREATE TABLE source (id BIGINT, attrib VARCHAR)')
            db.execute('CREATE TABLE metadata (last_updated VARCHAR, source_count BIGINT)')
            db.execute("INSERT INTO source VALUES (1, 'one'), (2, 'two')")
            db.execute("INSERT INTO metadata VALUES ('2026-12-01T00:00:00Z', 11)")

    def add_domains(self, rows):
        with duckdb.connect(self.path) as db:
            db.executemany('INSERT INTO dns_records VALUES (?, ?, ?, ?)', [
                ('.'.join(domain.split('.')[:-2]), domain.split('.')[-2], domain.split('.')[-1], source)
                for domain, source in rows
            ])

    def test_short_domain_strategy_and_exact_search(self):
        self.add_domains([
            ('cat.com', 1), ('mail.cat.net', 1), ('cats.com', 1),
            ('c4t.com', 1), ('big-c4t.com', 1), ('cta.net', 2)
        ])
        result = dns.handler({'domain': ' CAT.COM. '}, None)
        self.assertEqual(result['domain'], 'cat.com')
        self.assertEqual(result['source_count'], 11)
        self.assertEqual(result['matches']['sld_exact']['matches'], [
            {'domain': 'cat.com', 'attribution': ['one']}
        ])
        self.assertEqual(result['matches']['subdomains']['matches'], [
            {'domain': 'mail.cat.net', 'attribution': ['one']}
        ])
        self.assertEqual(result['matches']['sld_exact']['count'], 1)
        self.assertEqual(result['matches']['subdomains']['count'], 1)
        self.assertEqual(result['matches']['sld_contains']['matches'], [])
        groups = result['matches']['permutations']
        self.assertEqual(set(groups), {'homoglyph', 'transposition'})
        self.assertEqual(groups['homoglyph'], [{
            'permutation': 'c4t', 'count': 1, 'matches_omitted': False,
            'matches': [{'domain': 'c4t.com', 'attribution': ['one']}]
        }])
        self.assertEqual(groups['transposition'][0]['permutation'], 'cta')

    def test_strategy_length_boundaries_and_contained_variants_removed(self):
        self.assertEqual(set(dns.permutations('abcd')), {'homoglyph', 'transposition'})
        self.assertEqual(set(dns.permutations('abcde')), {'homoglyph', 'transposition', 'replacement'})
        long = dns.permutations('abcdef')
        self.assertEqual(set(long), {
            'homoglyph', 'transposition', 'replacement', 'omission', 'repetition',
            'hyphenation', 'insertion', 'addition', 'bitsquatting', 'vowel_swap'
        })
        self.assertEqual(long['addition'], [])
        self.assertIn('abdef', long['omission'])
        self.assertIn('abc-def', long['hyphenation'])
        self.assertIn('abcduf', long['vowel_swap'])
        self.assertIn('4bcdef', long['homoglyph'])
        self.assertIn('qbcdef', long['replacement'])
        for values in long.values():
            self.assertTrue(all('abcdef' not in term and len(term) >= 2 for term in values))
        self.assertEqual(dns.permutations('a'), {'homoglyph': [], 'transposition': []})

    def test_contains_matches_grouped_and_sources_merged_in_one_search(self):
        self.add_domains([
            ('4n6ir.com', 1), ('4n6ir.com', 2), ('mail.4n6ir.net', 1),
            ('evil4n6ir.net', 1), ('4n6ir.attacker.com', 2),
            ('prefix-an6ir.com', 1), ('prefix-an6ir.com', 2)
        ])
        real_connect = dns.duckdb.connect
        connection = Mock(wraps=real_connect(self.path, read_only=True))
        connection.__enter__ = Mock(return_value=connection)
        connection.__exit__ = Mock(side_effect=lambda *args: connection.close())
        with patch.object(dns.duckdb, 'connect', return_value=connection):
            result = dns.handler({'domain': '4n6ir.com'}, None)
        # Metadata and one data query; grouping never re-runs a search.
        self.assertEqual(connection.execute.call_count, 2)
        self.assertEqual(result['matches']['sld_exact']['matches'][0]['attribution'], ['one', 'two'])
        self.assertEqual(result['matches']['sld_contains']['count'], 2)
        self.assertEqual(result['matches']['subdomains']['count'], 1)
        self.assertEqual(result['matches']['permutations']['homoglyph'], [{
            'permutation': 'an6ir',
            'count': 1,
            'matches_omitted': False,
            'matches': [{'domain': 'prefix-an6ir.com', 'attribution': ['one', 'two']}]
        }])

    def test_cutoff_keeps_42_domains_and_counts_larger_matches(self):
        for count in (42, 43, 100):
            with self.subTest(count=count):
                with duckdb.connect(self.path) as db:
                    db.execute('DELETE FROM dns_records')
                self.add_domains(
                    [(f'c4t{i}.com', source) for i in range(count) for source in (1, 2)]
                )
                with patch.object(dns, 'permutations', return_value={'homoglyph': ['c4t']}):
                    result = dns.handler({'domain': 'catsx.com'}, None)
                group = result['matches']['permutations']['homoglyph']
                self.assertEqual(len(group), 1)
                self.assertEqual(group[0]['count'], count)
                self.assertEqual(group[0]['matches_omitted'], count > 42)
                self.assertEqual(result['omitted_permutation_count'], 0 if count == 42 else 1)
                if count == 42:
                    self.assertEqual(len(group[0]['matches']), 42)
                    self.assertEqual(group[0]['matches'][0]['attribution'], ['one', 'two'])
                else:
                    self.assertEqual(group[0]['matches'], [])

    def test_multilevel_subdomains_reconstruct_and_match_without_joining_labels(self):
        self.add_domains([
            ('api.mail.4n6ir.com', 1), ('api.4n6ir.attacker.com', 2),
            ('api.an6ir.attacker.com', 1), ('4n.6ir.com', 1), ('an.6ir.com', 1)
        ])
        result = dns.handler({'domain': '4n6ir.com'}, None)['matches']
        self.assertEqual(result['subdomains']['matches'], [
            {'domain': 'api.mail.4n6ir.com', 'attribution': ['one']}
        ])
        self.assertEqual(result['sld_contains']['matches'], [
            {'domain': 'api.4n6ir.attacker.com', 'attribution': ['two']}
        ])
        self.assertEqual(result['permutations']['homoglyph'], [{
            'permutation': 'an6ir', 'count': 1, 'matches_omitted': False,
            'matches': [{'domain': 'api.an6ir.attacker.com', 'attribution': ['one']}]
        }])

    def test_broad_original_matches_return_accurate_counts_without_lists(self):
        self.add_domains([
            (f'example{i}.com', source) for i in range(100) for source in (1, 2)
        ] + [('example.com', 1), ('example.com', 2)])
        result = dns.handler({'domain': 'example.com'}, None)
        self.assertEqual(result['matches']['sld_contains'], {
            'count': 100, 'matches': [], 'matches_omitted': True
        })
        self.assertEqual(result['matches']['sld_exact'], {
            'count': 1, 'matches': [{'domain': 'example.com', 'attribution': ['one', 'two']}],
            'matches_omitted': False
        })

    def test_exact_sld_displays_all_matches_above_cutoff(self):
        domains = [f'example.tld{i}' for i in range(50)]
        self.add_domains([(domain, source) for domain in domains for source in (1, 2)])
        result = dns.handler({'domain': 'example.com'}, None)
        section = result['matches']['sld_exact']
        self.assertEqual(section['count'], 50)
        self.assertFalse(section['matches_omitted'])
        self.assertEqual(section['matches'], [
            {'domain': domain, 'attribution': ['one', 'two']} for domain in sorted(domains)
        ])

    def test_subdomain_cutoff_preserves_counts_and_keeps_sections_separate(self):
        for count in (42, 43):
            with self.subTest(count=count):
                with duckdb.connect(self.path) as db:
                    db.execute('DELETE FROM dns_records')
                self.add_domains([
                    (f'host{i}.example.com', source)
                    for i in range(count) for source in (1, 2)
                ] + [('example.com', 1), ('evil-example.com', 1)])
                result = dns.handler({'domain': 'example.com'}, None)['matches']
                self.assertEqual(result['sld_exact']['count'], 1)
                self.assertEqual(result['sld_contains']['count'], 1)
                section = result['subdomains']
                self.assertEqual(section['count'], count)
                self.assertEqual(section['matches_omitted'], count > 42)
                self.assertEqual(len(section['matches']), count if count == 42 else 0)
                if section['matches']:
                    self.assertEqual(section['matches'][0]['attribution'], ['one', 'two'])

    def test_api_direct_validation_and_tld_snapshot(self):
        self.add_domains([('4n6ir.com', 1)])
        events = [
            {'rawPath': '/osint/dns/4n6ir.com'},
            {'body': '{"domain":"4n6ir.com"}'},
            {'body': base64.b64encode(b'{"domain":"4n6ir.com"}').decode(), 'isBase64Encoded': True}
        ]
        for event in events:
            with self.subTest(event=event):
                response = dns.handler(event, None)
                self.assertEqual(response['statusCode'], 200)
                self.assertIn('\n', response['body'])
                self.assertEqual(json.loads(response['body'])['domain'], '4n6ir.com')
        for domain in ('mail.example.com', 'co.uk.extra', 'bad.invalid', '-bad.com', 'a..com', ['a.com']):
            with self.subTest(domain=domain):
                self.assertIn('error', dns.handler({'domain': domain}, None))
        self.assertIn('error', dns.handler({'domains': ['a.com', 'b.com']}, None))
        self.assertEqual(dns.handler({'body': '{'}, None)['statusCode'], 400)
        context = Mock()
        context.get_remaining_time_in_millis.return_value = 1000
        self.assertEqual(dns.handler({'rawPath': '/osint/dns/4n6ir.com'}, context)['statusCode'], 503)


if __name__ == '__main__':
    unittest.main()
