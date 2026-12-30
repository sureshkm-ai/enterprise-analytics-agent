# Model expansion and validated cache: deployment preparation

Status: local integration and read-only inspection; execution is **not approved**.
This is the follow-up to merged PRs #13/#14, main
`ac817951ff0d19e008753dbe189d42b573c03a09`, whose
[main CI](https://github.com/sureshkm-ai/enterprise-analytics-agent/actions/runs/52630509520)
passed. The preparation branch is `feat/model-cache-deployment`. Source CI, the
fresh reproducible archive, exact review/preparation hashes and deployable commands
are frozen in the release-record section below. Current preparation is verified;
execution remains gated on administrator evidence and owner approval. Earlier
model/cache ZIPs and November approvals do not authorize this release.

## Target and fresh evidence

Use only profile **analytics-dev**, account **453711491609**, region **us-west-2**.
No new profile, dataset publication, bootstrap or change to existing M3 resources
is proposed. Initial expired SSO evidence is retained; after the owner logged in,
STS verified the existing PowerUser SSO caller. No credential material is recorded.

Read-only evidence is retained under
`artifacts/model-cache-deployment/20261230T011455Z/`. The complete inspection is
`fresh-read-only-03/report.json`; earlier partial attempts remain separate.

- All ten historical streaming targets matched exact Runtime/DEFAULT **READY v4**
  artifact/configuration/template, inbound policies and seven-day retention.
- The six new version-specific target stacks and matching Runtimes are absent.
  Therefore this proposal needs **six creations and four updates**. Preserve the
  six older failed-model stacks, the foundation, data layer and legacy Runtime.
- Fresh legacy proof verifies the exact retained Nova **READY v15** binding.
- The published retail-v1 ready manifest, exact S3 objects and Glue tables verify;
  manifest SHA is `99e9115edc990decf5b15e5de1ad693772e3bd03ec6767b880ebbdd4135b8797`.
  Existing canonical files/goldens are used unchanged.
- The real refreshable query-role wrapper successfully assumed the existing query
  role and verified S3/Glue source identity. Athena **GetWorkGroup**, with no SQL
  execution, confirmed the existing **10,485,760-byte** per-query scan cutoff.
  This proves developer assumption/read access, not future Runtime-role trust.
- All ten selected model IDs report developer account authorization/availability.
  Sonnet, Opus, Kimi and Nova inference profiles are ACTIVE with the exact three
  US destinations: us-west-2, us-east-1 and us-east-2. Availability and administrator
  simulation are prerequisites; neither is successful workload inference.

Recheck all required state immediately before any approved mutation. Do not repeat
denied developer IAM inspection or infer a missing Allow from that denial.

## Intended resource and configuration changes

The reviewed selection is
[models.account-available.json](../evaluations/bedrock-streaming/models.account-available.json).

| Operation | Fixed-model targets |
| --- | --- |
| Create stack/role/Runtime/DEFAULT | claude-sonnet-4-6, claude-opus-4-6, gemma-3-12b, nemotron-3-super, qwen3-vl-235b, kimi-k3 |
| Update existing stack/role/Runtime/DEFAULT | deepseek-v3-2, nova-lite, qwen3-235b, mistral-large-3 |

Every target gets the new verified ARM64 Python 3.12 archive, its exact model and
existing model-specific transport/reasoning settings, retail-v1/retail_demo,
North/South, reference date **2025-04-01**, and the separate trusted cache setting
`{"enabled":true,"ttl_seconds":300,"capacity":128}`. Runtime platform V1 and
all semantic contracts/calculations remain unchanged. Exact environment verification
requires both runtime and cache variables; no console environment edit is allowed.
Absent optional settings preserve historical serialization/template hashes.

Runtime idle/lifetime become **600/1,800 seconds**, with application session reuse
**540/1,740 seconds**, capacity **32**. A fresh STS caller/scope/campaign/model/exact
release binding selects the server-owned session; lease rotation leaves no browser
session-ID control and no conversation history. Confirmed session hashes and actual
cache-instance identity are required for AWS hit/TTL evidence. AWS may still recycle
a process; that is a failed reuse/expiry proof, not an accepted cold miss.

The four updated roles retain both existing f275/xnQi and c136/GSY source-key reads
and add only the new exact key. New roles read only the new key. Upload uses one
conditional PutObject, binds the actual returned VersionId and verifies its hash;
no automatic upload or invocation retry is allowed. All ten own log groups have
seven-day retention. The archive and historical objects remain retained.

## Administrator prerequisite

The generated `permissions.additions.proposed.json` is a **review bundle**, not an
IAM policy to paste. Its three split pure IAM documents describe exact role,
AgentCore and code-resource additions for the CloudFormation execution role:
`arn:aws:iam::453711491609:role/cdk-hnb659fds-cfn-exec-role-453711491609-us-west-2`.
An administrator must compare current effective coverage and apply **only missing
capabilities**. The historical M4 `releases/*/agent.zip` read may already cover the
new archive; do not add a duplicate code grant merely because an exact-document
comparison is false. Preserve all M3/M4 attachments and existing trust principals.

Add the reviewed trust statement to `enterprise-analytics-dev-query-executor`
without replacing prior statements. It uses the account principal constrained by
`ArnEquals aws:PrincipalArn` to the six exact future Runtime-role ARNs. This can be
applied before the roles exist, unlike direct nonexistent role principals; it grants
no unconditional account-wide assumption. The committed
[baseline](../evaluations/model-cache/query-trust-baseline.json) is the preserved
**November 12 administrator-supplied readback**, not a fresh IAM inspection.
Current administrator evidence must prove those original statements remain and
the exact additional conditional statement is present.

The read-only CloudShell collector is
`infrastructure/agentcore/model_cache_admin.py`. It records current policy default
versions/attachments/inline policies/boundaries/trust and concrete resource-specific
simulation for the actual CFN role, with required context. The independent validator
requires complete allowed coverage, no missing context/denials, current boundary
coverage and preserved trust. An unreadable/uncertain result blocks mutation; it
does not justify speculative grants. The collector never claims future workload
effective access. Do not execute this IAM collector through analytics-dev.

## Separate validation-only allowance

The new campaign/review is independent of all historical ledgers. Maximum **40**:

| Purpose | Question attempts |
| --- | ---: |
| AWS Q18 and all-five-regional, once per model | 20 |
| Actual Local Bedrock/browser Q18, once per model | 10 |
| Nova cache miss/hit/expiry/changed, Local and AWS | 8 |
| Protected original legacy-v15 Q18 cleanup | 1 |
| Unavailable reserve | 1 |

There is no ordinary manual-testing allowance. Acceptance cases serve as warm-ups.
Every attempted question, including failure, consumes its reserved slot before
dispatch. Each ordinary slot is bound to the exact model/mode/question and
prerequisites in [validation.proposed.json](../evaluations/model-cache/validation.proposed.json).
Failures cannot transfer an unused model's slots or authorize retries. Invocation
accounting still counts all actual model/Runtime calls when metrics hit the cache.

Independent Q18 requires **110.25 USD** for `[2025-03-31,2025-04-01)`. The all-five
question uses the existing authored regional expected results. Local Q18 follows
both successful AWS cases for that model. Real browser evidence must show the
selected model, readable provider-word stream, validated exact result and cleared
composer. HTTP/SDK-only harness results do not establish browser acceptance.

Each mode's four cache questions are Q13 miss → identical Q13 hit → Q13 after
**305 seconds** → changed Q14. Q13 is February North/store net revenue **272.24 USD**;
Q14 is January North-or-South net revenue **485.61 USD**. Both use unchanged
independent retail goldens. Require identical typed results for reuse, current
authorization/source proof, same cache instance and (AWS) confirmed same server-owned
session. Expiry must report `miss_reason=expired`. A hit must execute **no new Athena
query_metric**; original query IDs/scan bytes remain source provenance, not current
query work. Offline tests cover authorization/data-version changes and failure cases
without editing published datasets.

## Deployment supervision and failure restoration

Use `infrastructure.agentcore.model_cache_live`, not the historical update-only
completion workflow. Pin every assembly file, operator/review/configuration input,
baseline stack ID and restoration template. The controller requires exact
CloudFormation template/parameters plus artifact/configuration/Runtime/DEFAULT,
inbound policies and retention proof; READY alone is insufficient. A stalled local
CDK process can reconcile only with full AWS evidence; only task-owned processes
may be reaped. Never overlap deployment or bypass an unresolved journal/claim.

On model-specific failure stop that model and retain complete redacted errors;
never enable a failed/unjudged model or silently replace its provider. A systemic,
cache, browser or source-integrity failure stops ordinary dispatch and triggers
restoration. Drain active work within its bounded budget before mutation; never
unlock a still-running question. If unresolved, retain the claim and use the
documented restoration-only command after inspecting the process evidence.
For an authorization failure preserve the complete parent and nested CloudTrail
`responseElements.message`, principal/action/resource/conditions and workload
diagnostics before proposing any further permission. Collection is bounded and
CloudTrail can arrive late; unavailable evidence is a blocker to diagnosis, not
proof of a missing grant. Do not repeat deployments to probe authorization.

Restore every attempted existing target to its captured original f275/xnQi
template, code version, configuration and role permissions. Restoration creates
**new Runtime versions**; verify the observed resulting versions rather than
requiring historical v4. Delete only operation-created new StackIds, after exact
ownership/state proof. Preserve all older stacks, data, foundation, trust and
retained objects. Verify all restorations read-only, then spend the single protected
slot on legacy-v15 Q18. The allowance does not include ten rollback model smokes.
Retain diagnostic logs, uploaded archive and policy evidence; no automatic IAM
revocation or S3 deletion is proposed.

Success leaves only accepted models available on the new development release;
all 38-case/report/cache gates must pass for a full ten-model/cache acceptance
claim. The validation review authorizes no subsequent arbitrary user questions.
No production-readiness claim is implied.

## Work and cost assumptions

At most **25 Runtime invocations** (24 ordinary AWS + protected cleanup) and
**14 Local questions** can dispatch, with at most six model SDK calls and 12,000
combined tokens per question: a conservative ceiling of **234 model calls /
468,000 tokens**. Expected metric execution is about 60 acceptance Athena queries,
three AWS cache misses and one cleanup query; tool discovery and query retries can
increase this. The unchanged tool/query limits give a conservative maximum of
2,400 underlying Athena attempts for the 25 Runtime questions. Every query retains
the existing 10 MiB scan cutoff. S3/Glue proof reads still run on hits.

Planning allowance is **$25 USD**, not an AWS-enforced spending cap or quoted bill:
using an assumed $30 per million combined model tokens gives $14.04 at the token
ceiling, with remaining allowance for Runtime compute/memory, Athena, S3/Glue reads,
logs and retained code. Actual model/region/input/output rates vary and may change.
Keep the existing V1 platform; do not quote V2 rates as V1 prices. Check current
[Bedrock pricing](https://aws.amazon.com/bedrock/pricing/),
[AgentCore pricing](https://aws.amazon.com/bedrock/agentcore/pricing/) and
[Athena pricing](https://aws.amazon.com/athena/pricing/) before execution. Failed
questions can be billed. No new provisioned capacity is proposed.

## Release record and commands

Agent/package source commit: **4b46da9eab6f22d5435bd16e32f2aaf52be91407**,
verified by [push CI 52660700885](https://github.com/sureshkm-ai/enterprise-analytics-agent/actions/runs/52660700885)
(**2,570 passed, 85 deselected**, plus all quality/synthesis checks). The separate
operator-only availability correction is commit
**5cc57238682833825547384cdb774e2c9dc258e2**, verified by
[push CI 52664063844](https://github.com/sureshkm-ai/enterprise-analytics-agent/actions/runs/52664063844).
It changes no agent source, dependency, model configuration or archive byte.

- Fresh ZIP: **e7709ae5cb7f16fda858518e70a0597584f934e096f20aac8d3faca54f0e9b44**,
  **39,351,163 bytes**, `artifacts/model-cache-deployment/20261230T011455Z/candidate/agent.zip`.
  The independent `reproducibility/agent.zip` build is byte-identical.
- Agent source closure: **d8c9568535a1487a79b182bee1849ba3f68ba8c19db6e1cbfaa7d7ca606cb9b9**.
- Review: **04c048a7946c2944564b85b01525859b4d0f7c076a3d7805290785c5933123ef**,
  [review.proposed.json](../evaluations/model-cache/review.proposed.json).
- Final preparation and exact file pins:
  [deployment.proposed.json](../evaluations/model-cache/deployment.proposed.json),
  with canonical preparation SHA
  **0544b71945e932fa1b3257256ff977490b2d821b9cec666fe63287cea31932fa** in
  [release.proposed.json](../evaluations/model-cache/release.proposed.json).
- Campaign: **bedrock-stream-model-cache-20261230-01**, maximum **40**, expiry
  **2027-01-04T23:59:00Z**. Start only with at least **10 hours** remaining for
  deployment, both TTL windows, evaluation and mandatory cleanup. Expiry and
  unconsumed quota do not authorize any additional call.
- New key: `releases/e7709ae5cb7f16fda858518e70a0597584f934e096f20aac8d3faca54f0e9b44/agent.zip`.
  It is **not uploaded**. There is no candidate S3 VersionId yet; never guess it.
- Four-update restoration: original **f2755c33d5bbbef44d834628b974c1c71b7313374c9e7835b4b7ce66238a2a6a** /
  **xnQiGsnGRkgFV3ktJ2DfhUbOClx9gVEn**, with original c136/GSY read permissions
  preserved. Both raw and normalized execution assemblies are retained separately.

Normal CDK synthesis includes an unreferenced `cdk:feature-flag-report` informational
manifest artifact. Execution copies remove only that entry to satisfy the strict
operator's executable-input allowlist. No stack depends on it; every non-manifest
byte, template and asset is identical. The raw → execution manifest hashes and
exact removed entry are recorded in the release proof. The first rejected freeze
and subsequent Nova availability-validation failure remain under `freeze-failed-01`
and `freeze-failed-02`. The observed versionless availability IDs are accepted only for explicit
`amazon.nova-lite-v1:0` and `qwen.qwen3-235b-a22b-2507-v1:0` requests. The native
Qwen invocation ID/role ARN stay version-pinned, and Nova's profile must still
match all three exact versioned ARNs. Other model/version mismatches fail closed,
with each raw profile/availability response retained before validation.

The complete historical/source/build audit is retained separately from critical
execution pins. Restoration does not depend on the disposable new archive, source
fingerprint, raw build directories or canonical inputs. Incidental Finder/Python
cache files are checked during preservation, not made deployment prerequisites.
Required trusted operator files, review/claim, original artifacts and restoration
assemblies remain strictly pinned. No approval file or active administrator report
is fabricated by preparation.

From the original checkout, the offline check creates no AWS clients or ledger:

```sh
conda activate enterprise-analytics
export JSII_RUNTIME_PACKAGE_CACHE_ROOT=/private/tmp/model-cache-deploy-jsii
poetry run python -m infrastructure.agentcore.model_cache_live \
  --plan evaluations/model-cache/deployment.proposed.json verify-offline
```

A fresh read-only check uses a **new** evidence directory:

```sh
poetry run python -m infrastructure.agentcore.model_cache_live \
  --plan evaluations/model-cache/deployment.proposed.json preflight \
  --read-only-aws \
  --output artifacts/model-cache-deployment/20261230T011455Z/preflight-before-execution
```

The final frozen proposal passed fresh read-only preflight at
**2026-12-30T02:42:22.590769+00:00**; [the evidence index](../evaluations/model-cache/preflight.read-only.json)
binds its exact preparation/review and raw report hashes. It verifies all ten selected
model/target checks, unchanged publication and cache identity; no query or invocation
ran. `administrator_ready=false` explicitly records the remaining prerequisite and
does not establish deployment readiness. Mutation always repeats preflight and blocks until a passing,
current administrator report and exact execution approval are both available.

Before the approved execution also recheck the existing workgroup read-only:

```sh
aws athena get-work-group --profile analytics-dev --region us-west-2 \
  --work-group enterprise-analytics-dev \
  --query 'WorkGroup.{state:State,enforced:Configuration.EnforceWorkGroupConfiguration,scan_limit:Configuration.BytesScannedCutoffPerQuery,result:Configuration.ResultConfiguration}'
```

Require ENABLED, enforced settings, scan limit **10485760**, the existing
`...-results/queries/` output, expected owner **453711491609** and **SSE_S3**.
The final preparation check at **2026-12-30T02:44:29.582556+00:00** passed these exact
settings, recorded in `final-workgroup-read-only.json`; **no SQL query ran**.
Stop on drift rather than changing the workgroup.


For the administrator, in an approved CloudShell checkout of this proposal, inspect
and apply only proven missing additions from
[role permissions](../evaluations/model-cache/permissions.roles.additions.proposed.json),
[AgentCore permissions](../evaluations/model-cache/permissions.agentcore.additions.proposed.json),
[optional exact-key code permissions](../evaluations/model-cache/permissions.code.additions.proposed.json)
and the additive trust statement in
[the bundle](../evaluations/model-cache/permissions.additions.proposed.json).
Then run this **read-only** collector; it makes no policy changes or model calls:

```sh
sha256sum infrastructure/agentcore/model_cache_admin.py \
  evaluations/model-cache/permissions.additions.proposed.json
python3 infrastructure/agentcore/model_cache_admin.py --administrator-read-only \
  --proposal evaluations/model-cache/permissions.additions.proposed.json \
  --output administrator.active.json
```

Required collector SHA: **2df2c5aaf63b065a2e6a80f167bcf3ce066d98102f59b920307f23840c85b4e9**.
Required bundle byte SHA: **4af6a69e47cd0b8b32a183a6cd3a50fab7ab7d7e3f12b5812b7bda20199b94f3**.
Download the report to
`artifacts/model-cache-deployment/20261230T011455Z/administrator.active.json`.
The independent validator requires observation within 24 hours, exact role/account/
proposal/collector bindings, complete current policy inventories, concrete allowed
simulation results and preserved trust. Existing broader grants can pass without
attaching the optional duplicate document. Simulation is not live inference.

**Only after the owner's exact approval**, record it in
`artifacts/model-cache-deployment/20261230T011455Z/approval.json`, with the final
review and preparation hashes, maximum 40, `approved=true` and matching expiry
(`2027-01-04T23:59:00+00:00` for the approval schema). Record the owner's approval
reference; do not create this file as an offline shortcut. Execute once:

```sh
poetry run python -m infrastructure.agentcore.model_cache_live \
  --plan evaluations/model-cache/deployment.proposed.json execute \
  --execute-approved \
  --approval artifacts/model-cache-deployment/20261230T011455Z/approval.json \
  --output artifacts/model-cache-deployment/20261230T011455Z/operations-approved-01
```

The operator conditionally uploads once, binds the actual returned VersionId,
supervises six creations/four updates and starts the **real Workbench** on
**http://127.0.0.1:8512/?mode=live**. Drive only the exact next reviewed model/mode/
question. Retain per-case browser evidence with case/request/review/plan IDs,
model selection, readable provider words and cleared-composer observations under
`operations-approved-01/browser/`. Machine receipts independently grade the full
structured plan/results, model-call usage, cache/query/session evidence and waits.
Do not generate browser proof from HTTP-only results or retry a failed question.

After interruption inspect the retained claim/process journal, wait for in-flight
accounting and unresolved deployments, then use restoration-only (no upload or
new ordinary dispatch):

```sh
poetry run python -m infrastructure.agentcore.model_cache_live \
  --plan evaluations/model-cache/deployment.proposed.json restore \
  --execute-approved \
  --approval artifacts/model-cache-deployment/20261230T011455Z/approval.json \
  --operation artifacts/model-cache-deployment/20261230T011455Z/operations-approved-01 \
  --output artifacts/model-cache-deployment/20261230T011455Z/restoration-recovery-01
```

Do not start a second controller while the first is active. Both commands require
new report directories and preserve the durable original claim. Recovery never
resets the ledger or repeats an already consumed protected smoke.

The operator owns the UI during validation; do not replace its server. After a
successful workflow has returned, this standalone command uses the actual bound
release and completed validation allowance:

```sh
poetry run python -m enterprise_analytics_agent.ui --allow-live --port 8512 \
  --streaming-review evaluations/model-cache/review.proposed.json \
  --streaming-releases artifacts/model-cache-deployment/20261230T011455Z/operations-approved-01/releases.bound.json \
  --streaming-approval artifacts/model-cache-deployment/20261230T011455Z/approval.json \
  --streaming-validation-plan evaluations/model-cache/validation.proposed.json \
  --canonical-dir artifacts/milestone-5/canonical/retail-v1 \
  --metric-cache --metric-cache-ttl 300 --metric-cache-capacity 128
```

Do not restart the active workflow between cache-anchor cases: a new Local
cache/session map cannot prove the required hit/TTL sequence. The reviewed workflow
must restore on a failed/incomplete sequence; do not replay cases. After all fixed cases are claimed,
this validation-only UI permits no further ordinary questions. Remaining protected/
unavailable slots are not a manual allowance. Accepted deployment/report viewing
and a new interactive allowance are distinct scopes.

Official requirements checked during implementation:
[AgentCore sessions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-sessions.html),
[Runtime invocation](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html),
[model availability](https://docs.aws.amazon.com/boto3/latest/reference/services/bedrock/client/get_foundation_model_availability.html),
[CDK Runtime](https://docs.aws.amazon.com/cdk/api/v2/python/aws_cdk.aws_bedrockagentcore/CfnRuntime.html),
[IAM simulation](https://docs.aws.amazon.com/IAM/latest/UserGuide/access_policies_testing-policies.html),
[principal ARN conditions](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-principalarn).
