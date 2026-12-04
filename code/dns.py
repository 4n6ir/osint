import base64
import binascii
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote

import duckdb


QWERTY = {
    'a': 'qwsz', 'b': 'vghn', 'c': 'xdfv', 'd': 'erfcxs', 'e': 'rdsw',
    'f': 'rtgvcd', 'g': 'tyhbvf', 'h': 'yujnbg', 'i': 'uojk', 'j': 'uikmnh',
    'k': 'iolmj', 'l': 'opk', 'm': 'njk', 'n': 'bhjm', 'o': 'pikl',
    'p': 'ol', 'q': 'wa', 'r': 'tfde', 's': 'wedxza', 't': 'ygfr',
    'u': 'yihj', 'v': 'cfgb', 'w': 'qase', 'x': 'zsdc', 'y': 'uhgt',
    'z': 'asx', '0': '9', '1': '2', '2': '13', '3': '24', '4': '35',
    '5': '46', '6': '57', '7': '68', '8': '79', '9': '80'
}
HOMOGLYPHS = {
    'o': '0', '0': 'o', 'i': '1l', '1': 'il', 'l': '1i', 's': '5',
    '5': 's', 'a': '4', '4': 'a', 'e': '3', '3': 'e', 'g': '9', '9': 'g'
}


def permutations(sld):
    strategies = {'homoglyph': set(), 'transposition': set()}
    if len(sld) >= 5:
        strategies['replacement'] = set()
    if len(sld) > 5:
        strategies.update({name: set() for name in (
            'omission', 'repetition', 'hyphenation', 'insertion', 'addition',
            'bitsquatting', 'vowel_swap'
        )})
    for index, char in enumerate(sld):
        before, after = sld[:index], sld[index + 1:]
        strategies['homoglyph'].update(before + rep + after for rep in HOMOGLYPHS.get(char, ''))
        if index + 1 < len(sld) and char != sld[index + 1]:
            strategies['transposition'].add(before + sld[index + 1] + char + sld[index + 2:])
        if len(sld) >= 5:
            strategies['replacement'].update(before + rep + after for rep in QWERTY.get(char, ''))
        if len(sld) > 5:
            strategies['omission'].add(before + after)
            strategies['repetition'].add(before + char + char + after)
            if index:
                strategies['hyphenation'].add(before + '-' + char + after)
            for rep in QWERTY.get(char, ''):
                strategies['insertion'].update((before + rep + char + after, before + char + rep + after))
            for mask in (1, 2, 4, 8, 16, 32, 64):
                flipped = chr(ord(char) ^ mask)
                if flipped.isalnum() or flipped == '-':
                    strategies['bitsquatting'].add(before + flipped + after)
            if char in 'aeiou':
                strategies['vowel_swap'].update(before + rep + after for rep in 'aeiou' if rep != char)
    if len(sld) > 5:
        for char in 'abcdefghijklmnopqrstuvwxyz0123456789':
            strategies['addition'].update((char + sld, sld + char))
    return {
        name: sorted({
            candidate.lower() for candidate in candidates
            if len(candidate) >= 2 and sld not in candidate.lower()
            and all(char.isalnum() or char == '-' for char in candidate)
        })
        for name, candidates in strategies.items()
    }


def input_domain(event):
    values = []
    path = event.get('rawPath', '').rstrip('/')
    if '/dns/' in path:
        values.append(unquote(path.rsplit('/', 1)[-1]))
    if 'domain' in event:
        values.append(event['domain'])
    if len(values) != 1 or not isinstance(values[0], str):
        raise ValueError('Provide exactly one domain in the URL path or the domain field')
    domain = values[0].strip().lower().rstrip('.')
    if len(domain) > 253 or domain.count('.') != 1:
        raise ValueError('Domain must contain exactly one dot (no subdomains allowed)')
    for label in domain.split('.'):
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label):
            raise ValueError('Invalid domain label; use ASCII or punycode')
    with (Path(__file__).parent / 'tld.json').open(encoding='utf-8') as stream:
        tlds = json.load(stream)
    if domain.rsplit('.', 1)[1] not in tlds:
        raise ValueError('Domain TLD is not in the packaged IANA TLD snapshot')
    return domain


def record_match(section, entry):
    section['count'] += 1
    if section['count'] <= 42:
        section['matches'].append(entry)
    elif section['count'] == 43:
        section['matches'].clear()
        section['matches_omitted'] = True


def search(domain, context):
    if context is not None and context.get_remaining_time_in_millis() < 1500:
        raise TimeoutError('Insufficient processing time remaining; retry the search')
    sld = domain.split('.')[0]
    strategies = permutations(sld)
    terms = [sld] + sorted({term for values in strategies.values() for term in values})
    matches = {
        term: {'count': 0, 'matches': [], 'matches_omitted': False}
        for term in terms[1:]
    }
    original = {
        'sld_exact': {'count': 0, 'matches': [], 'matches_omitted': False},
        'subdomains': {'count': 0, 'matches': [], 'matches_omitted': False},
        'sld_contains': {'count': 0, 'matches': [], 'matches_omitted': False}
    }
    with duckdb.connect(
        str(Path(__file__).parent / 'dns.duckdb'), read_only=True,
        config={'memory_limit': '512MB', 'threads': 1}
    ) as db:
        updated, source_count = db.execute('SELECT last_updated, source_count FROM metadata').fetchone()
        if len(sld) < 5:
            condition = "sld IN (SELECT unnest(?))"
            parameters = [terms]
        else:
            condition = "(regexp_matches(sld, ?) OR regexp_matches(sub, ?))"
            pattern = '|'.join(re.escape(term) for term in terms)
            parameters = [pattern, pattern]
        cursor = db.execute(f"""
            WITH names AS (
                SELECT CASE WHEN sub = '' THEN sld ELSE sub || '.' || sld END AS name,
                       sub, sld, tld, id
                FROM dns_records
            )
            SELECT name || '.' || tld AS domain, name, sld,
                   list(DISTINCT source.attrib ORDER BY source.attrib)
            FROM names JOIN source USING (id)
            WHERE {condition}
            GROUP BY name, tld, sld
        """, parameters)
        while rows := cursor.fetchmany(2048):
            if context is not None and context.get_remaining_time_in_millis() < 1500:
                raise TimeoutError('Insufficient processing time remaining; retry the search')
            for found, prefix, found_sld, attributions in rows:
                entry = {'domain': found, 'attribution': attributions}
                if found_sld == sld and '.' not in prefix:
                    original['sld_exact']['count'] += 1
                    original['sld_exact']['matches'].append(entry)
                elif found_sld == sld:
                    record_match(original['subdomains'], entry)
                elif len(sld) >= 5 and sld in prefix:
                    record_match(original['sld_contains'], entry)
                for term in terms[1:]:
                    matched = found_sld == term if len(sld) < 5 else term in prefix
                    if matched:
                        record_match(matches[term], entry)

    for section in original.values():
        section['matches'].sort(key=lambda entry: entry['domain'])
    for section in matches.values():
        section['matches'].sort(key=lambda entry: entry['domain'])
    payload = {
        'domain': domain,
        'matches': {
            **original,
            'permutations': {
                name: [{'permutation': term, **matches[term]}
                       for term in values if matches[term]['count']]
                for name, values in strategies.items()
            }
        },
        'omitted_permutation_count': sum(section['matches_omitted'] for section in matches.values()),
        'last_updated': updated,
        'source_count': source_count
    }
    if os.environ.get('AWS_REGION'):
        payload['region'] = os.environ['AWS_REGION']
    return payload


def handler(event, context):
    event = event or {}
    http = any(key in event for key in ('rawPath', 'requestContext', 'headers', 'body'))
    try:
        if event.get('body'):
            body = event['body']
            if not isinstance(body, str):
                raise ValueError('Request body must be a JSON string')
            if event.get('isBase64Encoded'):
                try:
                    body = base64.b64decode(body, validate=True).decode('utf-8')
                except (binascii.Error, UnicodeDecodeError) as error:
                    raise ValueError('Invalid base64 request body') from error
            try:
                body = json.loads(body)
            except json.JSONDecodeError as error:
                raise ValueError('Invalid JSON request body') from error
            if not isinstance(body, dict) or set(body) != {'domain'}:
                raise ValueError('Request body must contain a single domain field')
            event = {**event, 'domain': body['domain']}
        domain = input_domain(event)
    except ValueError as error:
        status, payload = 400, {'error': str(error)}
    else:
        try:
            payload = search(domain, context)
            status = 200
        except TimeoutError as error:
            status, payload = 503, {'error': str(error)}
    if http:
        return {'statusCode': status, 'headers': {'content-type': 'application/json'},
                'body': json.dumps(payload, indent=4)}
    return payload
