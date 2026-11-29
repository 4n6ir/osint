# osint

Downloads OSINT indicator feeds every hour, cleans them up, and drops a CSV per source into S3. Everything runs in us-east-2.

## How it works

1. The `list` Lambda runs at the top of every hour. It reads the `source` table and puts one SQS message on the `osint-download` queue for each feed that should run.
2. The `download` Lambda picks up each message, fetches the feed, keeps the lines it understands, and uploads `<fname>.csv` to the root of the right bucket.
3. Files in both buckets are deleted after 1 day, so old indicators age out on their own.

## Stacks

| Stack | What's in it |
| --- | --- |
| `OsintStack` | GitHub Actions OIDC role used for deployments |
| `OsintS3` | `osint-domains-<region>-<account>` and `osint-addresses-<region>-<account>` buckets, no versioning, 1 day expiration |
| `OsintDb` | `source` DynamoDB table |
| `OsintList` | `list` Lambda, hourly schedule, `osint-download` queue and `osint-download-dlq` |
| `OsintDownload` | `download` Lambda, triggered by the queue one message at a time |

Both Lambdas are Python on ARM. HTTP is done with `urllib3`, which already ships in the Lambda runtime, so there are no layers.

## Adding a source

Each feed is one item in the `source` table:

| Field | Example | Notes |
| --- | --- | --- |
| `pk` | `DL#` | Always `DL#` |
| `sk` | `DL#feedwalla` | `DL#` + `fname` |
| `id` | `1` | Number, starts at 1. Written into every output line |
| `fname` | `feedwalla` | Output file is `<fname>.csv` |
| `link` | `https://api.github.com/repos/jblukach/feedwalla/releases/latest` | Where to download from |
| `attrib` | `https://github.com/jblukach/feedwalla` | Credit for the source |
| `kind` | `ip` or `dns` | `ip` goes to the addresses bucket, `dns` to domains |
| `run` | `yes`, `no`, or `YYYY-MM-DD` | See below |

If `link` is a GitHub `releases/latest` API URL, the Lambda looks up the release and downloads the first asset attached to it.

## The run field

- `yes`: download every hour.
- `no`: never download. Use this to turn a source off.
- `YYYY-MM-DD`: the last download failed on that day. The source is skipped for the rest of that day (UTC) and tried again the next day. Once a download works, `run` is set back to `yes`.

## Output format

Lines starting with `#` and blank lines are skipped. Everything else becomes one line:

```
<address>,<type>,<id>
```

`type` is `4` for IPv4, `6` for IPv6, and `0` for a domain. For example:

```
1.193.63.163,4,1
2001:db8::1,6,1
example.com,0,2
```

## Logs

Search the `download` Lambda's CloudWatch logs for:

- `FORMAT`: a line from the feed didn't fit the format and was left out. The `sk` that follows tells you which source's parser needs work.
- `Download Failed`: the feed couldn't be fetched. This is logged at ERROR level and the source is paused for the day.

Messages that fail for any other reason are retried by SQS, and after 3 tries they go to `osint-download-dlq`.
