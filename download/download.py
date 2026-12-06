import boto3
import csv
import datetime
import ipaddress
import json
import logging
import os
import re
import tempfile
import urllib3
from urllib.parse import urlsplit

logger = logging.getLogger()
logger.setLevel(logging.INFO)

http = urllib3.PoolManager()


def parse_ip(line):
    # First single IP found in a plain, CSV, TSV, or semicolon delimited line, CIDR ranges are skipped
    for token in re.split(r'[\s,;|"\']+', line):
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError:
            continue
        if network.num_addresses == 1:
            return network.network_address
        return None
    return None


def parse_dns(line):
    for field in next(csv.reader([line])):
        for token in re.split(r'[\s;]+', field):
            if not token:
                continue
            is_url = '://' in token
            if is_url:
                try:
                    url = urlsplit(token)
                    if url.scheme.lower() not in ('http', 'https'):
                        return None
                    domain = url.hostname
                except ValueError:
                    return None
                if not domain:
                    return None
            else:
                domain = token.removeprefix('*.')
            try:
                domain = domain.rstrip('.').encode('idna').decode('ascii').lower()
            except UnicodeError:
                continue
            try:
                ipaddress.ip_address(domain)
            except ValueError:
                pass
            else:
                if is_url:
                    return None
                continue
            if domain in ('localhost', 'localhost.localdomain') or len(domain) > 253:
                continue
            labels = domain.split('.')
            if len(labels) < 2 or not re.fullmatch(r'[a-z][a-z0-9-]*', labels[-1]):
                continue
            if all(re.fullmatch(r'[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?', label) for label in labels):
                return domain
    return None


def download(link, headers, fpath):

    if link.startswith('https://api.github.com/repos/') and link.endswith('/releases/latest'):
        release_response = http.request('GET', link, headers=headers, timeout=60)
        print(f'HTTP Status Code: {release_response.status}')
        if release_response.status != 200:
            raise urllib3.exceptions.HTTPError(f'GitHub Release HTTP Status Code: {release_response.status}')
        try:
            release_json = json.loads(release_response.data)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise urllib3.exceptions.HTTPError('GitHub Release: invalid JSON metadata') from e
        assets = release_json.get('assets') if isinstance(release_json, dict) else None
        if not isinstance(assets, list) or not assets or not isinstance(assets[0], dict):
            raise urllib3.exceptions.HTTPError('GitHub Release: missing first download asset')
        link = assets[0].get('browser_download_url')
        if not isinstance(link, str):
            raise urllib3.exceptions.HTTPError('GitHub Release: missing asset download URL')
        try:
            asset_url = urlsplit(link)
            if asset_url.scheme not in ('http', 'https') or not asset_url.hostname:
                raise ValueError('Expected an HTTP(S) URL with a hostname')
        except ValueError as e:
            raise urllib3.exceptions.HTTPError('GitHub Release: invalid asset download URL') from e

    response = http.request('GET', link, headers=headers, timeout=urllib3.Timeout(connect=10, read=120), preload_content=False)

    try:
        print(f'HTTP Status Code: {response.status}')
        if response.status != 200:
            raise urllib3.exceptions.HTTPError(f'HTTP Status Code: {response.status}')
        with open(fpath, 'wb') as f:
            for chunk in response.stream(1024 * 1024):
                f.write(chunk)
    finally:
        response.release_conn()


def update_run(table, item, run):
    table.update_item(
        Key = {
            'pk': item['pk'],
            'sk': item['sk']
        },
        UpdateExpression = 'SET #run = :run',
        ExpressionAttributeNames = {'#run': 'run'},
        ExpressionAttributeValues = {':run': run}
    )


def handler(event, context):

    today = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')

    github_url = os.environ['GITHUB_URL']
    headers = {'User-Agent': f'OSINT ({github_url})'}

    table = boto3.resource('dynamodb').Table(os.environ['DYNAMODB_TABLE'])
    s3 = boto3.resource('s3')

    for record in event['Records']:

        item = json.loads(record['body'])

        if item['kind'] == 'ip':
            bucket = os.environ['S3_ADDRESSES_BUCKET']
        else:
            bucket = os.environ['S3_DOMAINS_BUCKET']

        fname = f'{item["fname"]}.csv'

        with tempfile.TemporaryDirectory(dir='/tmp') as tmpdir:

            dpath = os.path.join(tmpdir, 'download')
            fpath = os.path.join(tmpdir, fname)

            try:
                download(item['link'], headers, dpath)
            except urllib3.exceptions.HTTPError as e:
                logger.warning(f'Download Failed: {item["sk"]} {item["link"]} {e}')
                update_run(table, item, today)
                continue

            count = 0
            skipped = 0
            example = None
            seen = set()

            with open(dpath, 'r', encoding='utf-8', errors='replace') as src, open(fpath, 'w', encoding='utf-8') as dst:
                for line in src:
                    line = line.strip().lstrip('\ufeff')
                    if line.startswith(('#', '!')):
                        continue
                    line = line.split('#', 1)[0].strip()
                    if not line:
                        continue
                    if item['kind'] == 'ip':
                        address = parse_ip(line)
                        if address is None:
                            skipped += 1
                            example = example or line
                            continue
                        dst.write(f'{address},{address.version},{item["id"]}\n')
                    else:
                        domain = parse_dns(line)
                        if domain is None:
                            skipped += 1
                            example = example or line
                            continue
                        if domain in seen:
                            continue
                        seen.add(domain)
                        dst.write(f'{domain},0,{item["id"]}\n')
                    count += 1

            if skipped:
                logger.warning(f'FORMAT {item["sk"]} {skipped} skipped, first: {example}')

            print(f'{count} Indicators: {fname}')

            if count == 0:
                logger.warning(f'FORMAT {item["sk"]} no valid indicators; upload cancelled')
                update_run(table, item, today)
                continue

            s3.meta.client.upload_file(
                fpath,
                bucket,
                fname,
                ExtraArgs = {
                    'ContentType': 'text/csv'
                }
            )

        update_run(table, item, 'yes')

    return {
        'statusCode': 200,
        'body': json.dumps('Completed!')
    }
