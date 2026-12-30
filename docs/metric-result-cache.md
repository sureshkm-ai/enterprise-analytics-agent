# Validated metric-result cache

The opt-in cache stores successful `query_metric` responses after the semantic
adapter validates the request, current trusted authorization, metric and sources.
DuckDB and Athena use the same `MetricResultCache`. The four semantic operations,
v1/v2 schemas and all five calculations are unchanged. Discovery, clarification and
errors are never cached. Null ratios and grouped empty results are valid; an
ungrouped aggregate must have exactly one row. Duplicate groups and inconsistent
result metadata/types are rejected before storage.

## Configuration by mode

| Mode | Explicit configuration | Lifetime and status |
| --- | --- | --- |
| Offline playground | `--metric-cache --metric-cache-ttl 300 --metric-cache-capacity 128` | One cache in the Workbench process; generated samples and deterministic planner, no AWS. |
| Local Bedrock + DuckDB | Same flags with a separately approved shared/streaming release | Process cache reaches `StreamingQuestions._local` and `SharedQuestions` → `LocalBedrockQuestions`, surviving per-question adapters. Source/publication and allowance gates still run. |
| AWS AgentCore + Athena | Optional reviewed deployment configuration `metric_cache`, emitted as `ANALYTICS_METRIC_CACHE` | One cache per Runtime process/session across per-invocation factories. Local UI flags cannot change this independent setting. Exact live verification rejects drift. |

Defaults are disabled, TTL 60 seconds, capacity 256 entries. TTL must be positive
and finite; capacity is an integer from 1 to 10,000. Monotonic TTL starts after
successful execution; overflow evicts least recently used entries. Changing Runtime
cache settings replaces its cache; disabling drops entries. Restarts and separate
workers do not share entries. Capacity bounds entries, not total response bytes.

The implementation is merged through PRs #13/#14; its verification is offline.
The [new deployment proposal](model-cache-deployment.md) prepares enabled caching
with TTL 300 seconds and capacity 128, preserving model transports and acceptance
gates. No deployed setting has been changed by preparation. Omitted cache settings
preserve historical defaults and hashes. November allowances are expired. Live
modes need the new approved release and allowance; the commands below enable only
the offline playground.

AWS uses isolated Runtime sessions, so fresh-session-per-question behavior cannot
prove later cache reuse. The opt-in workbench affinity map binds freshly verified
caller/account/UserId, authorization, campaign, model and actual artifact/version/
configuration to a server-owned session. It has bounded capacity, idle/lifetime
rotation and exclusive active leases; questions retain no conversation history.
The proposed Runtime idle/lifetime are 600/1,800 seconds and app reuse bounds are
540/1,740 seconds. Changed bindings and execution failures retire mappings.
Browser payloads cannot supply a session ID. This application association does
not claim AWS V2 user pinning. See the official [session documentation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html).

## Keys, authorization and source invalidation

Keys include the complete revalidated request and trusted context (principal,
tenant, effective allowed regions), backend/source identity, API/cache schema
version, full governed metric specification including definition version, and data
identity. Dimensions, filter order/values and resolved `[start,end)` dates remain
distinct. No canonicalization changes observable ordering. Yesterday and other
relative periods resolve before lookup; question wording is not a key.

DuckDB fingerprints the actual validated materialized tables, schemas and inventory
in business-key order, together with source path and dataset label. Changing source
files does not change an already loaded snapshot; a newly loaded adapter gets the
new content fingerprint. Absent and empty returns sources differ. Closed adapters
and missing required sources still fail before cache lookup.

Athena freshly verifies the ready manifest, exact Glue schema/location, sole source
object per table, full SHA-256 checksum, size and non-null S3 VersionId. Keys also
include account, region, database, prefix, workgroup, output settings and manifest.
The refreshable assumed query-role proxy supports Glue alongside Athena/S3, retaining
account checks, credential refresh, bounded socket timeouts and one SDK attempt.
No missing IAM grant is inferred. Missing checksums/versioning, drift or unavailable
source proof bypass caching; wiring errors are not swallowed. Existing immutable
publication rules apply during verification/query; this is not a transactional
snapshot or database row-level authorization mechanism.

Every hit and miss repeats request, authorization, catalog, dimension and required
source checks. Reduced or invalid trusted scope cannot reuse a broader result.
The application must supply current authorization on every request; the cache is
not an authorization policy store.

## Diagnostics, streaming and accounting

`AgentDiagnostics.metric_cache` records metric, `miss`/`hit`/`bypass`/`disabled`,
age, source version and original query provenance. Hits add no invented new query
to `diagnostics.athena`. Original query IDs, scanned bytes and timings stay in the
cache record's `source_provenance`; do not count them as current scans. The UI shows
a concise indicator and full Execution evidence, without changing numeric text.
An internal `cache_instance_id` identifies the actual constructed cache, and
`miss_reason=expired` distinguishes an expired existing entry from a cold process.
Live reuse/TTL acceptance requires the same instance and confirmed hashed Runtime
session identity; a new process reporting a miss does not prove TTL expiration.

Only typed, metadata-validated responses are serialized, then revalidated on read.
Mutating returned rows/dimensions/provenance cannot alter stored entries. Exact
Decimal strings, nulls, units, grouping and row ordering remain intact. Provider
word validation/fallback is unchanged. Hits still make and count actual model or
Runtime calls; they do not bypass invocation ledgers. Concurrent misses can duplicate
backend work; storage/eviction are thread-safe and backend work holds no cache lock.
Failed or incomplete execution never populates an entry.

## Offline miss → hit demonstration

Start a separate port from the repository root:

```sh
conda activate enterprise-analytics
poetry run python -m enterprise_analytics_agent.ui --port 8511 \
  --metric-cache --metric-cache-ttl 300 --metric-cache-capacity 128
```

Open **http://127.0.0.1:8511/** in Offline playground. Submit
`Show net_revenue for January 2025 by region.` twice within five minutes: identical
values, first `miss`, second `hit` with age. The composer still clears. Or run this
in a second terminal against a fresh server:

```sh
poetry run python - <<'PY'
import json
from urllib.request import Request, urlopen
from uuid import uuid4

base = "http://127.0.0.1:8511"
with urlopen(base + "/api/state", timeout=10) as response:
    state = json.load(response)
for _ in range(2):
    body = json.dumps({
        "mode": "local", "request_id": str(uuid4()),
        "question": "Show net_revenue for January 2025 by region.",
    }).encode()
    request = Request(base + "/api/ask", data=body, headers={
        "Content-Type": "application/json", "X-UI-Token": state["token"],
    })
    with urlopen(request, timeout=30) as response:
        result = json.load(response)["result"]
    print(result["response"]["diagnostics"]["metric_cache"],
          result["response"]["results"])
PY
```

Already queried entries may both hit; restart the offline server for a first miss.
Omit `--metric-cache` for default-off behavior.

## Verification and follow-up possibilities

Handwritten fixtures and fake SDKs test scopes, versions/backends, filters, grouping,
dates/yesterday, TTL/LRU, concurrency, mutation, money/null/empty results, failures,
credential refresh and actual Local/Runtime factory paths. See [progress](progress.md)
for current results, separate from live acceptance.

The [AWS sample](https://github.com/aws-samples/sample-self-correcting-text-to-sql-agent)
motivated reuse. Semantic similarity matching and large-catalog metadata retrieval
are possible future scopes, subject to complete intent/authorization/data identity.
No embeddings, LLM matcher, arbitrary SQL, external cache service or dependency is
added. SDK references checked:
[S3 HeadObject](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/head_object.html),
[Glue GetTable](https://docs.aws.amazon.com/boto3/latest/reference/services/glue/client/get_table.html).
