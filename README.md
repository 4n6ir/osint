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
| `OsintLayer` | DuckDB Python 3.14 ARM64 layer sourced from `s3://packages-use2-lukach-io/duckdb.zip` |
| `OsintDownload` | `download` Lambda, triggered by the queue one message at a time, with the DuckDB layer attached |

Both Lambdas are Python on ARM. HTTP is done with `urllib3`, which already ships in the Lambda runtime.
The download Lambda has 1 GiB of memory to accommodate deduplication of large domain feeds.

The DuckDB layer must be packaged for Python 3.14 on ARM64 and uploaded to
`s3://packages-use2-lukach-io/duckdb.zip` before deploying `OsintLayer`.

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

Lines starting with `#` and blank lines are skipped. There is no per-source parsing code. For `ip` feeds, each line is split on whitespace, `,`, `;`, `|`, and quotes, and the first single IP found is kept. CIDR ranges are skipped and logged as `FORMAT`. That one parser covers plain lists and CSV/TSV feeds where the address is in any column. A feed that lives at several URLs gets one item per URL, each with its own `fname`.

For `dns` feeds, the same cleaner handles plain domains, hosts-file rows, wildcard
prefixes (`*.example.com`), URL feeds, and CSV/TSV rows. It keeps the first valid
domain in a row, extracts the hostname from URLs, lowercases it, strips trailing
dots, and converts international names to ASCII (IDNA). IP literals and invalid
names are rejected. Subdomains are preserved and duplicate domains within a feed
are written only once. Blank lines, `#`/`!` comments, and inline `#` comments are
ignored. Empty results fail instead of replacing an existing S3 file.

Everything kept becomes one line:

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

- `FORMAT`: one line per source per run when lines didn't fit the format and were left out. It shows the `sk`, how many lines were skipped, and the first one, e.g. `FORMAT DL#firehol-level4 7762 skipped, first: 1.2.3.0/24`.
- `Download Failed`: the feed couldn't be fetched. This is logged at ERROR level and the source is paused for the day.

Messages that fail for any other reason are retried by SQS, and after 3 tries they go to `osint-download-dlq`.
