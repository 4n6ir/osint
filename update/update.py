import base64
import datetime
import hashlib
import glob
import io
import json
import os
import shutil
import tempfile
import zipfile

import boto3
from boto3.dynamodb.conditions import Key


REGIONS = ('us-east-1', 'us-east-2', 'us-west-2')
TEMP_PREFIX = 'osint-update-'
MAX_UNZIPPED_BYTES = 250 * 1024 * 1024


def deploy(name, package, expected_hash, account):
    for region in REGIONS:
        bucket = f'osint-built-{region}-{account}'
        print(f'Updating {name} in {region}')
        s3 = boto3.client('s3', region_name=region)
        if isinstance(package, bytes):
            s3.put_object(Bucket=bucket, Key=f'{name}.zip', Body=package)
        else:
            s3.upload_file(package, bucket, f'{name}.zip')
        client = boto3.client('lambda', region_name=region)
        client.update_function_code(FunctionName=name, S3Bucket=bucket, S3Key=f'{name}.zip')
        client.get_waiter('function_updated_v2').wait(FunctionName=name)
        configuration = client.get_function_configuration(FunctionName=name)
        if configuration.get('LastUpdateStatus') != 'Successful':
            raise RuntimeError(f"Failed to update {name} in {region}: {configuration}")
        if configuration.get('CodeSha256') != expected_hash:
            raise RuntimeError(f'Unexpected {name} code hash in {region}')
        print(f'Updated {name} in {region}')


def handler(event, context):
    for path in glob.glob(os.path.join(tempfile.gettempdir(), TEMP_PREFIX + '*')):
        if os.path.islink(path) or not os.path.isdir(path):
            raise RuntimeError(f'Unexpected update temporary path: {path}')
        shutil.rmtree(path)

    table = boto3.resource('dynamodb').Table(os.environ['DYNAMODB_TABLE'])
    addresses = []
    domains = []
    status_order = {'error': 0, 'off': 1, 'on': 2}
    args = {'KeyConditionExpression': Key('pk').eq('DL#')}
    while True:
        response = table.query(**args)
        for item in response['Items']:
            run = item.get('run')
            status = 'on' if run == 'yes' else 'off' if run == 'no' else 'error'
            source = {'source': item['attrib'], 'status': status}
            if item['kind'] == 'ip':
                addresses.append(source)
            elif item['kind'] == 'dns':
                domains.append(source)
        if 'LastEvaluatedKey' not in response:
            break
        args['ExclusiveStartKey'] = response['LastEvaluatedKey']

    for sources in (addresses, domains):
        sources.sort(key=lambda source: (status_order[source['status']], source['source'].lower()))

    attribution = {'attribution': {
        'addresses': {'count': len(addresses), 'sources': addresses},
        'domains': {'count': len(domains), 'sources': domains}
    }}

    account = os.environ['ACCOUNT_ID']
    source_bucket = f'osint-built-us-east-2-{account}'
    s3 = boto3.client('s3', region_name='us-east-2')
    if event.get('source') == 'aws.events':
        hour = datetime.datetime.fromisoformat(event['time']).astimezone(datetime.timezone.utc).replace(
            minute=0, second=0, microsecond=0
        )
        for name in ('ips', 'dns'):
            key = f'{name}/{name}.duckdb'
            modified = s3.head_object(Bucket=source_bucket, Key=key)['LastModified']
            if not hour <= modified < hour + datetime.timedelta(hours=1):
                raise RuntimeError(f'{key} was not built for {hour.isoformat()}; update cancelled')
    source = s3.get_object(Bucket=source_bucket, Key='attrib.py')['Body'].read()
    package = io.BytesIO()
    with zipfile.ZipFile(package, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('attrib.py', source)
        archive.writestr('attrib.json', json.dumps(attribution, indent=2))
    payload = package.getvalue()
    expected_hash = base64.b64encode(hashlib.sha256(payload).digest()).decode('ascii')

    deploy('attrib', payload, expected_hash, account)

    tld_table = boto3.resource('dynamodb').Table(os.environ['TLD_TABLE'])
    snapshot = tld_table.get_item(Key={'pk': 'TLD#', 'sk': 'TLD#'}, ConsistentRead=True).get('Item')
    if snapshot is None or not isinstance(snapshot.get('tlds'), set) or 'com' not in snapshot['tlds']:
        raise ValueError('TLD snapshot is missing or invalid; run the TLD refresh Lambda')
    for name in ('ips', 'dns'):
        with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as directory:
            source_path = os.path.join(directory, f'{name}.py')
            database_path = os.path.join(directory, f'{name}.duckdb')
            package_path = os.path.join(directory, f'{name}.zip')
            s3.download_file(source_bucket, f'{name}.py', source_path)
            s3.download_file(source_bucket, f'{name}/{name}.duckdb', database_path)
            tld_json = json.dumps(sorted(snapshot['tlds']), indent=2).encode('utf-8')
            size = os.path.getsize(source_path) + os.path.getsize(database_path)
            if size + (len(tld_json) if name == 'dns' else 0) > MAX_UNZIPPED_BYTES:
                raise ValueError(f'{name} package exceeds Lambda uncompressed size limit')
            with zipfile.ZipFile(package_path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                archive.write(source_path, f'{name}.py')
                archive.write(database_path, f'{name}.duckdb')
                if name == 'dns':
                    archive.writestr('tld.json', tld_json)
            digest = hashlib.sha256()
            with open(package_path, 'rb') as package_file:
                for chunk in iter(lambda: package_file.read(1024 * 1024), b''):
                    digest.update(chunk)
            deploy(name, package_path, base64.b64encode(digest.digest()).decode('ascii'), account)

    return {'statusCode': 200, 'body': json.dumps('Updated attribution, IP and DNS search in all regions')}
