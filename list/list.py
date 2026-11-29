import boto3
import datetime
import json
import os
from boto3.dynamodb.conditions import Key


def handler(event, context):

    today = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')

    table = boto3.resource('dynamodb').Table(os.environ['DYNAMODB_TABLE'])
    sqs = boto3.client('sqs')

    response = table.query(
        KeyConditionExpression = Key('pk').eq('DL#')
    )
    items = response['Items']

    while 'LastEvaluatedKey' in response:
        response = table.query(
            KeyConditionExpression = Key('pk').eq('DL#'),
            ExclusiveStartKey = response['LastEvaluatedKey']
        )
        items.extend(response['Items'])

    count = 0

    for item in items:

        run = item.get('run', 'no')

        if run == 'no' or run == today:
            continue

        if run != 'yes':
            try:
                datetime.datetime.strptime(run, '%Y-%m-%d')
            except ValueError:
                print(f'Skipping {item["sk"]}: invalid run value {run}')
                continue

        sqs.send_message(
            QueueUrl = os.environ['SQS_QUEUE_URL'],
            MessageBody = json.dumps({
                'pk': item['pk'],
                'sk': item['sk'],
                'id': int(item['id']),
                'fname': item['fname'],
                'link': item['link'],
                'attrib': item['attrib'],
                'kind': item['kind'],
                'run': run
            })
        )

        count += 1

    print(f'Queued {count} of {len(items)} Downloads')

    return {
        'statusCode': 200,
        'body': json.dumps('Completed!')
    }
