import boto3
import datetime
import ipaddress
import json
import logging
import os
import tempfile
import urllib3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

http = urllib3.PoolManager()


def download(link, headers, fpath):

    if link.startswith('https://api.github.com/repos/') and link.endswith('/releases/latest'):
        release_response = http.request('GET', link, headers=headers, timeout=60)
        print(f'HTTP Status Code: {release_response.status}')
        if release_response.status != 200:
            raise Exception(f'GitHub Release HTTP Status Code: {release_response.status}')
        release_json = json.loads(release_response.data)
        link = release_json['assets'][0]['browser_download_url']

    response = http.request('GET', link, headers=headers, timeout=urllib3.Timeout(connect=10, read=120), preload_content=False)

    try:
        print(f'HTTP Status Code: {response.status}')
        if response.status != 200:
            raise Exception(f'HTTP Status Code: {response.status}')
        with open(fpath, 'wb') as f:
            for chunk in response.stream(1024 * 1024):
                f.write(chunk)
    finally:
        response.release_conn()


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
            except Exception as e:
                logger.error(f'Download Failed: {item["sk"]} {item["link"]} {e}')
                table.update_item(
                    Key = {
                        'pk': item['pk'],
                        'sk': item['sk']
                    },
                    UpdateExpression = 'SET #run = :run',
                    ExpressionAttributeNames = {'#run': 'run'},
                    ExpressionAttributeValues = {':run': today}
                )
                continue

            count = 0

            with open(dpath, 'r', encoding='utf-8', errors='replace') as src, open(fpath, 'w', encoding='utf-8') as dst:
                for line in src:
                    if line.startswith('#'):
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    if item['kind'] == 'ip':
                        try:
                            address = ipaddress.ip_address(line)
                        except ValueError:
                            logger.warning(f'FORMAT {item["sk"]} {line}')
                            continue
                        dst.write(f'{address},{address.version},{item["id"]}\n')
                    else:
                        domain = line.lower().rstrip('.')
                        if '.' not in domain or any(c in domain for c in ' \t,/:'):
                            logger.warning(f'FORMAT {item["sk"]} {line}')
                            continue
                        dst.write(f'{domain},0,{item["id"]}\n')
                    count += 1

            print(f'{count} Indicators: {fname}')

            s3.meta.client.upload_file(
                fpath,
                bucket,
                fname,
                ExtraArgs = {
                    'ContentType': 'text/csv'
                }
            )

        if item.get('run', 'yes') != 'yes':
            table.update_item(
                Key = {
                    'pk': item['pk'],
                    'sk': item['sk']
                },
                UpdateExpression = 'SET #run = :run',
                ExpressionAttributeNames = {'#run': 'run'},
                ExpressionAttributeValues = {':run': 'yes'}
            )

    return {
        'statusCode': 200,
        'body': json.dumps('Completed!')
    }
