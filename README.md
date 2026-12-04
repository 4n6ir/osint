# osint

Downloads OSINT indicator feeds every hour, cleans them up, and drops a CSV per source into S3. The pipeline runs in us-east-2; DuckDB layers are also published in us-east-1 and us-west-2.

## How it works

1. The `list` Lambda runs at the top of every hour. It reads the `source` table and puts one SQS message on the `osint-download` queue for each feed that should run.
2. The `download` Lambda picks up each message, fetches the feed, keeps the lines it understands, and uploads `<fname>.csv` to the root of the right bucket.
3. Files in the addresses and domains buckets are deleted after 1 day, so old indicators age out on their own.
4. The IP and DNS build Lambdas run at five minutes past each hour (UTC), build databases from the CSVs and sources, and upload `ips/ips.duckdb` and `dns/dns.duckdb` to the built bucket.

## Stacks

| Stack | What's in it |
| --- | --- |
| `OsintStack` | GitHub Actions OIDC role used for deployments |
| `OsintS3` | `osint-domains-<region>-<account>` and `osint-addresses-<region>-<account>` buckets with 1 day expiration, plus `osint-built-<region>-<account>` without expiration; no versioning |
| `OsintS3Use1` | Built bucket only in us-east-1, without expiration or versioning |
| `OsintS3Usw2` | Built bucket only in us-west-2, without expiration or versioning |
| `OsintDb` | `source` and `tld` DynamoDB tables |
| `OsintTld` | ARM TLD refresh Lambda; daily schedule `cron(0 0 ? * * *)` at midnight UTC |
| `OsintList` | `list` Lambda, hourly schedule, `osint-download` queue and `osint-download-dlq` |
| `OsintLayer` | DuckDB Python 3.14 ARM64 layer sourced from `s3://packages-use2-lukach-io/duckdb.zip` |
| `OsintLayerUse1` | Same DuckDB layer in us-east-1, sourced from `s3://packages-use1-lukach-io/duckdb.zip` |
| `OsintLayerUsw2` | Same DuckDB layer in us-west-2, sourced from `s3://packages-usw2-lukach-io/duckdb.zip` |
| `OsintDownload` | `download` Lambda, triggered by the queue one message at a time |
| `OsintBuild` | Separate ARM IP and DNS build Lambdas with the DuckDB layer; EventBridge schedule `cron(5 * ? * * *)` |
| `OsintUpdate` | ARM `update` Lambda that packages and updates `attrib` and `ips` in all three regions on invocation |
| `OsintSearch`, `OsintSearchUse1`, `OsintSearchUsw2` | Exact function names `ips`, `dns`, and `attrib` in us-east-2, us-east-1, and us-west-2, with each region's DuckDB layer |

The Lambdas are Python on ARM. HTTP is done with `urllib3`, which already ships in the Lambda runtime.
The download Lambda has 1 GiB of memory to accommodate deduplication of large domain feeds.

The DuckDB layer must be packaged for Python 3.14 on ARM64 and uploaded as
`duckdb.zip` to each region's package bucket before deploying its layer stack.
The buckets must be in their respective regions. Deploy the layers with
`cdk deploy OsintLayer OsintLayerUse1 OsintLayerUsw2 --profile osint`.
Each target region must be CDK-bootstrapped with the `lukach` qualifier.
These stacks publish the supplied ZIP; they do not compile DuckDB or copy
packages between buckets. The IP and DNS builders continue using the us-east-2 layer.

Deploy the built buckets with
`cdk deploy OsintS3 OsintS3Use1 OsintS3Usw2 --profile osint`.
Deploying `OsintS3` also uploads `code/ips.py`, `code/dns.py`, and `code/attrib.py`
as `ips.py`, `dns.py`, and `attrib.py` at the root of the us-east-2 built bucket. Only these three code
files are uploaded; existing database objects and other objects are not pruned.
The `dns` code file is a Hello World placeholder.

## Search and attribution

Deploy `OsintSearch`, `OsintSearchUse1`, and `OsintSearchUsw2` to create the
`ips`, `dns`, and `attrib` Lambdas in each region. All use Python 3.14 ARM64,
a 30-second timeout, and that region's DuckDB layer. `ips` uses 512 MiB;
`dns` and `attrib` use 256 MiB. The `dns`
handler returns an HTTP-compatible response with body `Hello World!`.

Deploy `OsintUpdate` in us-east-2 after deploying the built buckets and search
stacks in all three regions. Invoke `update` manually to query all `DL#`
sources, including those without a `run` field but excluding `run = no`. It
packages the us-east-2 built bucket's `attrib.py` with an attribution snapshot
and uploads `attrib.zip` to each built bucket before updating each `attrib`
function. The updater waits for each update and verifies its code hash. Invoke
it again after changing sources or deploying new attribution code. The initial
search stack deployment does not include the snapshot, so `attrib` requires
an update invocation before it can return data. Redeploying search code may
also require invoking `update` again.

The same invocation packages `ips.py` and `ips/ips.duckdb` from the us-east-2
built bucket as `ips.zip`, uploads it to each built bucket, and updates the
regional `ips` functions. It updates attribution first; a later IP update
failure is reported and may leave the regions on different versions. Retry
the invocation after correcting the failure. Redeploy `OsintS3` after changing
the search code, and redeploy `OsintUpdate` for its permissions and code.
The IP database is a snapshot: invoke `update` again after a build to publish
it. Lambda limits the uncompressed ZIP and its layers together to 250 MiB;
deployment can fail as the database or DuckDB layer grows. The updater uses
a temporary directory for the IP package and cleans it on completion, failure,
or the next invocation after an abrupt termination. `ips` also requires an
update invocation after the initial search stack deployment.

`ips` accepts direct events with `ip` or `ips`, and API Gateway HTTP API events
with `/osint/ips/<ip>`, repeated `ip` query parameters, JSON bodies, or GET `/osint/ips`
using the caller's source IP. Strings may be comma-separated. It also exposes
the MCP `ips_lookup` tool. Requests are limited to 300 IPs and 256 KiB bodies.
Each result contains the normalized requested `ip`, its `attribution` list, and
`neighbors`: listed IPs within 13 numeric addresses before or after it, each
with its own attribution list. The queried IP itself is not a neighbor;
duplicate attribution values for an IP are shown once. Invalid IPs get an
individual error. The response includes `requested_count` and the database
`last_updated` timestamp; direct invocations return the object and HTTP
invocations return it in a JSON response body.

### IP search examples

The HTTP API supports GET by path or query, and POST with a JSON body:

```bash
# Look up the visitor's IP (GET only)
curl 'https://api.lukach.io/osint/ips'

curl 'https://api.lukach.io/osint/ips/1.1.1.1'
curl 'https://api.lukach.io/osint/ips?ip=1.1.1.1'
curl 'https://api.lukach.io/osint/ips?ip=1.1.1.1,2606:4700:4700::1111'
curl 'https://api.lukach.io/osint/ips?ip=1.1.1.1&ip=8.8.8.8'
curl --request POST 'https://api.lukach.io/osint/ips' \
    --header 'content-type: application/json' \
    --data '{"ips":["1.1.1.1","8.8.8.8"]}'
```

POST also accepts `{"ip":"1.1.1.1"}` or a JSON array. For GET without an
address, API Gateway must supply `requestContext.http.sourceIp`. Empty input
otherwise returns HTTP 400; too many IPs returns 400, an oversized body 413,
and insufficient time remaining 503.

Invoke the Lambda directly with an `ip` or `ips` event:

```python
import json
import os

import boto3

client = boto3.client('lambda', region_name='us-east-1')
response = client.invoke(
    FunctionName=os.environ['OSINT_IPS_FUNCTION_ARN'],
    InvocationType='RequestResponse',
    Payload=json.dumps({'ips': ['1.1.1.1', '8.8.8.8']}).encode()
)
payload = json.load(response['Payload'])
if response.get('FunctionError'):
    raise RuntimeError(payload)
print(json.dumps(payload, indent=2))
```

Set `OSINT_IPS_FUNCTION_ARN` to the regional `ips` function ARN. A direct
invocation has no visitor IP to infer, so it must supply at least one address.
For MCP, send a JSON-RPC `tools/call` request with tool name `ips_lookup` and
arguments such as `{"ips":["1.1.1.1","8.8.8.8"]}`. The handler also supports
`initialize`, `notifications/initialized`, and `tools/list`.

On 2026-12-04, a warm us-east-1 `ips` Lambda with 256 MiB memory took 15.28
seconds for 300 distinct IPs sampled from the built database, producing 1,178
neighbor entries. Lambda reported a maximum memory use of 201 MiB for that
execution environment. This is one measurement, not a guarantee: monitor
duration, memory, and response size as the database and request mix change.

The `attrib` response body is indented JSON with an `attribution` object.
Its `addresses` and `domains` objects each contain a `count` of source rows
and a `sources` array of attribution values. Duplicate values count separately.

Each region must contain the SSM String parameters `/account/api`,
`/account/beta`, and `/account/agent`, with the allowed 12-digit account IDs.
They are resolved at deployment time. Each account receives resource-policy
permission for direct invocation, and API Gateway invocation is restricted
to those accounts and the function's region. Direct callers also need an
identity policy allowing `lambda:InvokeFunction` on the target function ARN.
This repository does not create the HTTP API Gateway or its routes; DNS search
logic is not implemented yet.
Existing functions named `ips`, `dns`, or `attrib` must not conflict with these stacks.

## IP database

The database contains `ips(ip BLOB, id BIGINT)`, `source(id BIGINT, attrib VARCHAR)`,
and `metadata(last_updated VARCHAR)`. The metadata table has one row with the
UTC build completion timestamp, such as `2026-12-01T08:30:46Z`. Query it with
`SELECT last_updated FROM metadata`. The timestamp describes when the database
was built, not when each feed was downloaded.
Each IP is stored as a one-byte IP version (`04` or `06`) followed by the
4-byte IPv4 or 16-byte IPv6 address in network byte order. The version byte
keeps IPv4 distinct from IPv4-mapped IPv6 and lets bytewise ranges stay within
one address family. Rows are sorted by IP and source ID; duplicate addresses
from different sources retain their separate attributions. DuckDB's automatic
zone maps can skip row groups for range queries without a separate index.

For example, find addresses within 100 of an IP and join their attribution:

```python
import ipaddress
import duckdb

address = ipaddress.ip_address('2001:db8::1')
maximum = (1 << address.max_prefixlen) - 1
lower = type(address)(max(0, int(address) - 100))
upper = type(address)(min(maximum, int(address) + 100))

def key(ip):
    return bytes([ip.version]) + ip.packed

with duckdb.connect('/tmp/ips.duckdb', read_only=True) as db:
    rows = db.execute("""
        SELECT ips.ip, source.attrib
        FROM ips JOIN source USING (id)
        WHERE ips.ip BETWEEN ? AND ?
        ORDER BY ips.ip
    """, [key(lower), key(upper)]).fetchall()
    for ip, attrib in rows:
        print(ipaddress.ip_address(ip[1:]), attrib)
```

The build is configured for one 15-minute invocation, 10 GiB memory, and 10 GiB
of `/tmp`, with DuckDB limited to 5 GB of memory and four threads. It downloads
one CSV at a time and publishes only after the database is complete and all
IDs have attributions. It logs input and output sizes, row count, and elapsed
time. On normal success or failure it removes its temporary files; if Lambda
terminates the process abruptly, cleanup cannot run until the next invocation
in that execution environment. A deadline guard tries to stop work 30 seconds
before timeout. Monitor duration, memory, and storage with real Lambda runs:
the 15-minute and 10-GiB limits cannot be guaranteed as feeds grow.
On 2026-12-02, a deployed build configured with 8 GiB memory processed 6,840,174 rows in 22 seconds using
693 MiB of memory and produced a 35,926,016-byte database from 131,035,551
bytes of CSV input. Recheck these figures as the feeds change.

The five-minute schedule assumes downloads have finished, but does not wait
for them or provide a snapshot across independently updated S3 objects.
Failed or delayed downloads can leave an older CSV in the build. The built
bucket retains the last successful file when a build fails.

## DNS database

`dns/dns.duckdb` contains `dns(domain VARCHAR, id BIGINT)`,
`source(id BIGINT, attrib VARCHAR)`, and the same single-row
`metadata(last_updated VARCHAR)` table as the IP database.
Full normalized domains and subdomains are retained. Duplicate `(domain, id)`
pairs are removed, preserving attribution from different sources. Rows are
sorted by domain and source ID, with DuckDB's automatic compression and zone
maps rather than additional indexes or full-text search.

The TLD refresh Lambda fetches IANA's current list from
`https://data.iana.org/TLD/tlds-alpha-by-domain.txt` daily at midnight UTC using
`urllib3`. After validating the response, it atomically replaces a single
snapshot item in the `tld` DynamoDB table (`pk = sk = TLD#`), containing a
`tlds` string set and `last_updated` timestamp. The hourly DNS builder reads
that snapshot with a consistent read; it does not call IANA.
The final dot-separated label must match a listed TLD, including punycode TLDs.
Unknown TLDs are skipped and logged as `TLD` with counts per CSV. This validates
the root-zone TLD, not domain registration, DNS resolution, or public suffixes
such as `co.uk`. If the IANA request fails or its response is malformed, the
refresh fails without replacing the previous snapshot. DNS builds continue
using the last good list. If the table is uninitialized or cannot be read,
the DNS build fails without replacing the last successful database.

After first deploying `OsintDb` and `OsintTld`, invoke the TLD refresh Lambda
once to initialize the snapshot before running the first DNS build. Subsequent
refreshes run automatically at midnight UTC. These changes do not initialize
the table as part of deployment.

The DNS Lambda has its own 15-minute timeout, 10 GiB memory, 10 GiB temporary
storage, and concurrency of one, so it does not share an invocation budget
with the IP build. Both use the same cleanup and deadline protections.
On 2026-12-02, a local build produced a 112,734,208-byte database with 9,623,429
rows and 7,501,422 unique domains from approximately 247 MB of CSV input.
It took 25.5 seconds with approximately 1.04 GiB peak process memory and rejected
959 rows with unrecognized TLDs. These are local measurements, not Lambda results.

Exact lookups return all attribution links:

```sql
SELECT DISTINCT dns.domain, source.attrib
FROM dns JOIN source USING (id)
WHERE dns.domain = 'example.com';
```

## Adding a source

Each feed is one item in the `source` table:

| Field | Example | Notes |
| --- | --- | --- |
| `pk` | `DL#` | Always `DL#` |
| `sk` | `DL#feedwalla` | `DL#` + `fname` |
| `id` | `1` | Integer or digit string, starts at 1. Written into every output line |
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
