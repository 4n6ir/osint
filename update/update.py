import base64
import hashlib
import io
import json
import os
import zipfile

import boto3
from boto3.dynamodb.conditions import Key


REGIONS = ('us-east-1', 'us-east-2', 'us-west-2')


def handler(event, context):
    table = boto3.resource('dynamodb').Table(os.environ['DYNAMODB_TABLE'])
    addresses = []
    domains = []
    args = {'KeyConditionExpression': Key('pk').eq('DL#')}
    while True:
        response = table.query(**args)
        for item in response['Items']:
            if item.get('run') == 'no':
                continue
            if item['kind'] == 'ip':
                addresses.append(item['attrib'])
            elif item['kind'] == 'dns':
                domains.append(item['attrib'])
        if 'LastEvaluatedKey' not in response:
            break
        args['ExclusiveStartKey'] = response['LastEvaluatedKey']

    attribution = {'attribution': {
        'addresses': {'count': len(addresses), 'sources': addresses},
        'domains': {'count': len(domains), 'sources': domains}
    }}

    account = os.environ['ACCOUNT_ID']
    source_bucket = f'osint-built-us-east-2-{account}'
    s3 = boto3.client('s3', region_name='us-east-2')
    source = s3.get_object(Bucket=source_bucket, Key='attrib.py')['Body'].read()
    package = io.BytesIO()
    with zipfile.ZipFile(package, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('attrib.py', source)
        archive.writestr('attrib.json', json.dumps(attribution, indent=2))
    payload = package.getvalue()
    expected_hash = base64.b64encode(hashlib.sha256(payload).digest()).decode('ascii')

    for region in REGIONS:
        bucket = f'osint-built-{region}-{account}'
        print(f'Updating attrib in {region}')
        boto3.client('s3', region_name=region).put_object(
            Bucket=bucket, Key='attrib.zip', Body=payload
        )
        client = boto3.client('lambda', region_name=region)
        client.update_function_code(FunctionName='attrib', S3Bucket=bucket, S3Key='attrib.zip')
        client.get_waiter('function_updated_v2').wait(FunctionName='attrib')
        configuration = client.get_function_configuration(FunctionName='attrib')
        if configuration.get('LastUpdateStatus') != 'Successful':
            raise RuntimeError(f"Failed to update attrib in {region}: {configuration}")
        if configuration.get('CodeSha256') != expected_hash:
            raise RuntimeError(f'Unexpected attrib code hash in {region}')
        print(f'Updated attrib in {region}')

    return {'statusCode': 200, 'body': json.dumps('Updated attribution in all regions')}
