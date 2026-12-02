import csv
import datetime
import glob
import ipaddress
import logging
import os
import shutil
import tempfile
import threading
import time

import boto3
import duckdb
from boto3.dynamodb.conditions import Attr, Key

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TEMP_PREFIX = 'osint-build-'


def pack_ip(value):
    address = ipaddress.ip_address(value)
    return bytes([address.version]) + address.packed


def check_time(context):
    if context is not None and context.get_remaining_time_in_millis() <= 30000:
        raise TimeoutError('Build stopped with less than 30 seconds remaining')


def sources(table):
    args = {
        'KeyConditionExpression': Key('pk').eq('DL#'),
        'FilterExpression': Attr('kind').eq('ip'),
        'ProjectionExpression': '#id, attrib',
        'ExpressionAttributeNames': {'#id': 'id'}
    }
    result = {}
    while True:
        response = table.query(**args)
        for item in response['Items']:
            value = item['id']
            if isinstance(value, str):
                if not value.isascii() or not value.isdecimal():
                    raise ValueError(f'Invalid source id: {value}')
                source_id = int(value)
            else:
                source_id = int(value)
                if source_id != value or source_id < 0:
                    raise ValueError(f'Invalid source id: {value}')
            attribution = item['attrib']
            if source_id in result and result[source_id] != attribution:
                raise ValueError(f'Conflicting attribution for source id {source_id}')
            result[source_id] = attribution
        if 'LastEvaluatedKey' not in response:
            return result
        args['ExclusiveStartKey'] = response['LastEvaluatedKey']


def handler(event, context):
    start = time.monotonic()
    for path in glob.glob(os.path.join(tempfile.gettempdir(), TEMP_PREFIX + '*')):
        if os.path.islink(path) or not os.path.isdir(path):
            raise RuntimeError(f'Unexpected build temporary path: {path}')
        shutil.rmtree(path)

    check_time(context)
    table = boto3.resource('dynamodb').Table(os.environ['DYNAMODB_TABLE'])
    s3 = boto3.client('s3')
    source_bucket = os.environ['S3_ADDRESSES_BUCKET']
    attributions = sources(table)

    with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as directory:
        stage_path = os.path.join(directory, 'stage.duckdb')
        output_path = os.path.join(directory, 'ips.duckdb')
        csv_path = os.path.join(directory, 'source.csv')
        connection = duckdb.connect(stage_path)
        deadline = None
        try:
            check_time(context)
            if context is not None:
                deadline = threading.Timer(
                    (context.get_remaining_time_in_millis() - 30000) / 1000,
                    connection.interrupt
                )
                deadline.daemon = True
                deadline.start()
            connection.execute("SET memory_limit = '5GB'")
            connection.execute("SET threads = 4")
            connection.execute("SET temp_directory = ?", [directory])
            connection.execute('CREATE TABLE staging (ip BLOB NOT NULL, id BIGINT NOT NULL)')
            files = 0
            input_bytes = 0
            pages = s3.get_paginator('list_objects_v2').paginate(Bucket=source_bucket)
            for page in pages:
                for obj in page.get('Contents', []):
                    if not obj['Key'].endswith('.csv'):
                        continue
                    check_time(context)
                    s3.download_file(source_bucket, obj['Key'], csv_path)
                    packed_path = os.path.join(directory, 'packed.csv')
                    with open(csv_path, newline='', encoding='utf-8') as source, open(
                        packed_path, 'w', newline='', encoding='utf-8'
                    ) as packed:
                        writer = csv.writer(packed)
                        for row, (address, _family, source_id) in enumerate(csv.reader(source)):
                            if row % 4096 == 0:
                                check_time(context)
                            writer.writerow((pack_ip(address).hex(), source_id))
                    os.remove(csv_path)
                    connection.execute("""
                        INSERT INTO staging
                        SELECT unhex(address), id
                        FROM read_csv(?, header = false,
                            columns = {'address': 'VARCHAR', 'id': 'BIGINT'})
                    """, [packed_path])
                    os.remove(packed_path)
                    files += 1
                    input_bytes += obj['Size']
            if not files:
                raise ValueError('No address CSV files found')

            check_time(context)
            connection.execute('CREATE TEMP TABLE source (id BIGINT PRIMARY KEY, attrib VARCHAR NOT NULL)')
            if attributions:
                connection.executemany('INSERT INTO source VALUES (?, ?)', list(attributions.items()))
            missing = connection.execute("""
                SELECT DISTINCT staging.id FROM staging
                WHERE NOT EXISTS (SELECT 1 FROM source WHERE source.id = staging.id)
                LIMIT 1
            """).fetchone()
            if missing:
                raise ValueError(f'No IP attribution for source id {missing[0]}')
            count = connection.execute('SELECT count(*) FROM staging').fetchone()[0]
            if not count:
                raise ValueError('No IP addresses found')

            check_time(context)
            connection.execute('ATTACH ? AS built', [output_path])
            connection.execute('CREATE TABLE built.ips AS SELECT ip, id FROM staging ORDER BY ip, id')
            connection.execute('CREATE TABLE built.source AS SELECT id, attrib FROM source ORDER BY id')
            connection.execute(
                'CREATE TABLE built.metadata AS SELECT ?::VARCHAR AS last_updated',
                [datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')]
            )
            connection.execute('CHECKPOINT built')
            connection.execute('DETACH built')
        finally:
            if deadline is not None:
                deadline.cancel()
                deadline.join()
            connection.close()

        check_time(context)
        size = os.path.getsize(output_path)
        s3.upload_file(output_path, os.environ['S3_BUILT_BUCKET'], 'ips/ips.duckdb')
        logger.info(
            'Built %s IP rows from %s files (%s input bytes), database %s bytes, %.1f seconds',
            count, files, input_bytes, size, time.monotonic() - start
        )
