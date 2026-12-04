import json
from pathlib import Path


def handler(event, context):
    with (Path(__file__).parent / 'attrib.json').open(encoding='utf-8') as source:
        attribution = json.load(source)
    return {
        'statusCode': 200,
        'headers': {'Content-Type': 'application/json'},
        'body': json.dumps(attribution, indent=2)
    }