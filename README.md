# osint

Downloads OSINT indicator feeds every hour, cleans them up, and drops a CSV per source into S3. The pipeline runs in us-east-2; DuckDB layers are also published in us-east-1 and us-west-2.

For regular updates, run your requests at 15 minutes past the hour.

## How it works

1. The `list` Lambda runs at the top of every hour. It reads the `source` table and puts one SQS message on the `osint-download` queue for each feed that should run.
2. The `download` Lambda picks up each message, fetches the feed, keeps the lines it understands, and uploads `<fname>.csv` to the root of the right bucket.
3. Files in the addresses and domains buckets are deleted after 1 day, so old indicators age out on their own.
4. At `:05` each hour (UTC), both builders independently build from the CSVs currently available in S3 and upload `ips/ips.duckdb` and `dns/dns.duckdb`, even if downloads are still queued or in flight.
5. At `:10`, `update` checks that both database objects were uploaded during that scheduled UTC hour before publishing `ips`, `dns`, and `attrib` in all three regions.

These are cron schedules, not a workflow that waits for download completion.
Retained CSVs supply the previous successful data for slow or failed feeds.
Downloads that finish after a builder reads their file are included in the next
hour's build.
If either database is missing or from another hour, the scheduled updater raises
an error before changing any search function. Lambda's normal asynchronous
retries may recover a short delay; otherwise that hour's publication is skipped
and the existing search packages remain in use. Reading independently updated
S3 objects is not an atomic snapshot. Messages in SQS or the DLQ do not block
builds; available CSVs are still used.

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
| `OsintUpdate` | ARM `update` Lambda that packages and updates `attrib`, `ips`, and `dns` in all three regions; EventBridge schedule `cron(10 * ? * * *)` |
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

## GitHub deployment

[The deployment workflow](.github/workflows/osint.yaml) runs on pushes to `main`
or through `workflow_dispatch`. It uses the CodeBuild-hosted runner label
`codebuild-osint-${{ github.run_id }}-${{ github.run_attempt }}` with the
Ubuntu 7.0 image so `setup-python` can install Python 3.14. Configure
the `osint` CodeBuild project for GitHub Actions runner jobs and add the
repository secret `ROLE` with the deployment OIDC role ARN. CodeBuild setup is
external to these stacks. The three DuckDB layer ZIPs, CDK bootstraps, TLD
snapshot, and both built databases must already exist for the first publication.

The job installs dependencies, runs the tests, deploys all CDK stacks, and only
after every deployment succeeds invokes `update` synchronously. It checks both
the Lambda invocation metadata and the returned status, since AWS CLI success
alone does not mean the Lambda succeeded. `OsintStack` grants the deployment
role permission to invoke only the us-east-2 `update` function. Deploy that
stack once using existing administrative credentials if the role is not yet set
up. Workflow deployments are serialized to avoid competing deployments.

The post-deployment invocation uses the latest existing databases, without the
scheduled current-hour requirement, so a deployment at any minute can restore
the packaged search code and attribution. It does not run downloads or rebuild
databases. After a database schema change, rebuild both databases before that
publication.

## Search and attribution

Deploy `OsintSearch`, `OsintSearchUse1`, and `OsintSearchUsw2` to create the
`ips`, `dns`, and `attrib` Lambdas in each region. All use Python 3.14 ARM64,
a 30-second timeout, and that region's DuckDB layer. `ips` uses 512 MiB;
`dns` uses 1 GiB and `attrib` uses 256 MiB.

Deploy `OsintUpdate` in us-east-2 after deploying the built buckets and search
stacks in all three regions. The updater uses 512 MiB of memory and a five-minute
timeout. Invoke `update` manually to query all `DL#`
sources, including those without a `run` field and those with `run = no`. It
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
The IP database is a snapshot: the `:10` schedule publishes successful hourly
builds, or invoke `update` manually after an out-of-schedule build.
Manual invocations with `{}` use the latest databases without the scheduled
current-hour guard. Lambda limits the uncompressed ZIP and its layers together to 250 MiB;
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
invocations return it in a JSON response body. Successful IP and DNS responses
also include `source_count`: the number of CSV files read from their respective
input bucket during the database build, not the number of matched sources.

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
and a `sources` array of source objects with `source` followed by `status`.
`status` is `on` for `run = yes`, `off` for `run = no`, and `error` for any
other value, including dates or a missing field. Sources are ordered by status
(`error`, `off`, then `on`) and alphabetically by `source` within each status.
Duplicate source rows count separately.

Each region must contain the SSM String parameters `/account/api`,
`/account/beta`, and `/account/agent`, with the allowed 12-digit account IDs.
They are resolved at deployment time. Each account receives resource-policy
permission for direct invocation, and API Gateway invocation is restricted
to those accounts and the function's region. Direct callers also need an
identity policy allowing `lambda:InvokeFunction` on the target function ARN.
This repository does not create the HTTP API Gateway or its routes.
Existing functions named `ips`, `dns`, or `attrib` must not conflict with these stacks.

## DNS search

The updater also packages `dns.py`, `dns/dns.duckdb`, and `tld.json` into
`dns.zip` and updates `dns` in us-east-1, us-east-2, and us-west-2, after the
attribution and IP updates. It reads the TLD snapshot from DynamoDB with a
consistent read and packages a sorted JSON array. DNS searches validate the
input TLD locally; there is no DynamoDB or network request during a search.

Exactly one domain is accepted. It must contain exactly one dot, with no
subdomains, URLs, lists, or comma-separated inputs. ASCII/punycode labels
are accepted; case and a trailing dot are normalized. The TLD must exist in
the packaged IANA snapshot. This is not a public-suffix or registration check.
The API Gateway only needs the GET `/osint/dns/{domain}` route; direct Lambda
callers pass `{"domain":"4n6ir.com"}`. The handler also accepts an HTTP JSON
body containing that same single field if a POST integration is retained.

```bash
curl 'https://api.lukach.io/osint/dns/4n6ir.com'
```

```python
import json
import os

import boto3

client = boto3.client('lambda', region_name='us-east-1')
response = client.invoke(
    FunctionName=os.environ['OSINT_DNS_FUNCTION_ARN'],
    InvocationType='RequestResponse',
    Payload=json.dumps({'domain': '4n6ir.com'}).encode()
)
payload = json.load(response['Payload'])
if response.get('FunctionError'):
    raise RuntimeError(payload)
print(json.dumps(payload, indent=2))
```

Set `OSINT_DNS_FUNCTION_ARN` to the regional `dns` function ARN. The caller
needs `lambda:InvokeFunction`, just as for IP searches. Direct responses are
objects; HTTP responses have an indented JSON body. Invalid input returns an
error (HTTP 400).

Permutation rules follow the reference implementation:

- SLD length below 5: homoglyph and transposition only; search exact SLDs.
- Length 5: add keyboard-neighbor replacement; search substrings.
- Length above 5: also generate omission, repetition, hyphenation, insertion,
  addition, bitsquatting, and vowel swaps; search substrings.
- Lowercase and deduplicate candidates, discard those shorter than 2
  characters, and discard candidates containing the original SLD. This also
  removes all addition candidates, matching the reference's filtering.

One data query searches all unique terms. Matching ignores the final TLD:
short names match the label immediately before it, while longer names can
match anywhere before the final TLD, including in subdomains. The response is
grouped without rerunning searches:

- `matches.sld_exact`: bare `sld.tld` matches across TLDs, always shown in full.
- `matches.subdomains`: `subdomain.sld.tld` matches with the exact original SLD.
- `matches.sld_contains`: other domains containing the original SLD, excluding
  the two sections above. These three sections do not overlap.
- Each original-SLD section contains `count`, `matches`, and
  `matches_omitted`. Exact-SLD matches are always displayed in full. Only the
  subdomains and contains sections omit their lists above 42 unique domains,
  returning the full count, an empty list, and `matches_omitted: true`.
- `matches.permutations`: strategy names, each containing entries with a
  `permutation`, `count`, `matches` list, and `matches_omitted`.
- Each domain entry contains `domain` and a deduplicated `attribution` list.
- Generated permutations matching more than 42 unique domains retain their
  counts but omit the domain list, with `matches_omitted: true`. Exactly 42
  domains are displayed; multiple attribution sources for one domain count once.
- `omitted_permutation_count` reports how many distinct generated terms had
  their domain lists omitted. `last_updated`, `source_count`, and the serving `region` describe
  the packaged database and function.

### Deploying the new metadata and DNS search

1. Deploy `OsintBuild`, then run both IP and DNS builders successfully. Old
   databases lack `source_count` and the optimized DNS layout and cannot be
   used with the new search code.
2. Deploy `OsintS3` to stage the search handlers and deploy `OsintUpdate` for
   its code and the DNS/TLD permissions.
3. Ensure the `tld` snapshot is initialized, then invoke `update` in us-east-2.
   The updater packages all three handlers and databases across the regions.
4. Configure the single-domain API Gateway route in the API repository.

Deploy `OsintSearch`, `OsintSearchUse1`, and `OsintSearchUsw2` to apply the
DNS memory allocation (1 GiB, with DuckDB limited to 512 MB and one thread).
If these deployments reset function code, invoke `update` afterward to
restore each packaged database.

Both database ZIPs must fit the Lambda uncompressed size limit together with
their DuckDB layer. This change does not deploy stacks or rebuild databases.
With a 2026-12-04 snapshot (9,899,264 rows), the optimized layout used about
114 MiB versus 111 MiB for the original full-domain table, down from 162 MiB
when the SLD was duplicated inside a stored name. Each domain component is
now stored only once. Local handler timings were 0.05 seconds for `cat.com`,
1.88 for `4n6ir.com`, 1.84 for `example.com`, and 2.75 for `google.com`. Full-row comparison against
the original database confirmed that no domain/source pairs were lost.
The DNS code, database, TLD snapshot, and us-east-2 DuckDB layer together
occupied about 175 MiB uncompressed, leaving about 75 MiB below Lambda's
250 MiB limit. Growth can consume that headroom. These are local/snapshot
measurements, not deployed Lambda latency or memory guarantees.

## IP database

The database contains `ips(ip BLOB, id BIGINT)`, `source(id BIGINT, attrib VARCHAR)`,
and `metadata(last_updated VARCHAR, source_count BIGINT)`. The metadata table has one row with the
UTC build completion timestamp, such as `2026-12-01T08:30:46Z`. Query it with
`SELECT last_updated FROM metadata`. The timestamp describes when the database
was built, not when each feed was downloaded. `source_count` counts the CSV
files successfully read across all S3 listing pages; non-CSV objects are ignored.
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

The five-minute schedule uses available CSVs without checking SQS or waiting for
downloads. It does not provide an atomic snapshot across independently updated S3 objects.
Failed or delayed downloads can leave an older CSV in the build. The built
bucket retains the last successful file when a build fails.

## DNS database

`dns/dns.duckdb` contains
`dns_records(sub VARCHAR, sld VARCHAR, tld VARCHAR, id BIGINT)`,
`source(id BIGINT, attrib VARCHAR)`, and the same single-row
`metadata(last_updated VARCHAR, source_count BIGINT)` table as the IP database.
`sub` contains the complete subdomain prefix, or an empty string for a bare
domain. `sld` is the label immediately before the final `tld`. For example:

| Domain | sub | sld | tld |
| --- | --- | --- | --- |
| `4n6ir.com` | `''` | `4n6ir` | `com` |
| `mail.4n6ir.com` | `mail` | `4n6ir` | `com` |
| `api.mail.4n6ir.com` | `api.mail` | `4n6ir` | `com` |

These components are computed once during the build. The `dns(domain, id)`
compatibility view reconstructs full domains, adding the subdomain and its
separator only when `sub` is nonempty. No combined name or full domain is
stored alongside the components.
Duplicate `(domain, id)` pairs are removed, preserving attribution from
different sources. Rows are sorted by SLD, subdomain, TLD, and source ID. Short-name
queries filter the stored SLD directly so DuckDB's zone maps can skip row
groups. Longer substring queries scan the SLD and subdomain components without
stripping TLDs or reconstructing every input domain. Matching result domains
are reconstructed for the response.
All columns still use DuckDB's automatic compression; there are no additional
indexes or full-text search.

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
Invalid release JSON, a missing first asset, or a missing/invalid HTTP(S) asset URL
is handled as a download warning: the source is paused for the day without an
SQS retry or replacing its existing S3 file.

## The run field

- `yes`: download every hour.
- `no`: never download. Use this to turn a source off.
- `YYYY-MM-DD`: the last download failed on that day because of an HTTP error, invalid GitHub release metadata, or no valid indicators. These failures set this date in UTC without replacing the existing S3 file. The source is skipped by subsequent scheduled downloads for the rest of that day and tried again the next day. Once a download works, `run` is set back to `yes`.

## Output format

Lines starting with `#` and blank lines are skipped. There is no per-source parsing code. For `ip` feeds, each line is split on whitespace, `,`, `;`, `|`, and quotes, and the first single IP found is kept. CIDR ranges are skipped and logged as `FORMAT`. That one parser covers plain lists and CSV/TSV feeds where the address is in any column. A feed that lives at several URLs gets one item per URL, each with its own `fname`.

For `dns` feeds, the same cleaner handles plain domains, hosts-file rows, wildcard
prefixes (`*.example.com`), URL feeds, and CSV/TSV rows. It keeps the first valid
domain in a row, extracts the hostname from URLs, lowercases it, strips trailing
dots, and converts international names to ASCII (IDNA). IP literals and invalid
names are rejected. Subdomains are preserved and duplicate domains within a feed
are written only once. Blank lines, `#`/`!` comments, and inline `#` comments are
ignored. Empty results warn and pause the source for the day instead of replacing
an existing S3 file.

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
- `Download Failed`: an HTTP request failed or GitHub release metadata was unusable. This is logged as a warning, and the source is paused for the day without an SQS retry.
- `FORMAT ... no valid indicators`: the feed was fetched but contained no usable indicators. This is logged as a warning, and the source is paused for the day without an SQS retry or replacing its existing S3 file.

Other failed messages, such as database or upload failures, are retried by SQS and
after 3 tries go to `osint-download-dlq`. The pause date affects future
scheduled messages, not retries of an already queued message.
