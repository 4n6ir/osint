import datetime
import logging
import os
import re

import boto3
import urllib3

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def fetch_tlds():
    response = urllib3.PoolManager().request(
        'GET', 'https://data.iana.org/TLD/tlds-alpha-by-domain.txt',
        timeout=urllib3.Timeout(connect=5, read=10),
        retries=False
    )
    if response.status != 200:
        raise RuntimeError(f'IANA TLD HTTP status: {response.status}')
    text = response.data.decode('ascii')
    if not text.startswith('# Version '):
        raise ValueError('Invalid IANA TLD response header')
    result = set()
    for line in text.splitlines():
        if line.startswith('#') or not line.strip():
            continue
        label = line.strip().lower()
        if len(label) > 63 or not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?', label):
            raise ValueError('Invalid label in IANA TLD response')
        result.add(label)
    if 'com' not in result:
        raise ValueError('Incomplete IANA TLD response')
    return result


def handler(event, context):
    labels = fetch_tlds()
    table = boto3.resource('dynamodb').Table(os.environ['TLD_TABLE'])
    table.put_item(Item={
        'pk': 'TLD#',
        'sk': 'TLD#',
        'tlds': labels,
        'last_updated': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    })
    logger.info('Refreshed %s TLDs', len(labels))
