"""Explicit mixed-model deployment and actual-Workbench validation operator.

Import and verify-offline create no SDK clients. The mutation command requires a
current exact approval. Browser validation is performed against the real Workbench;
this module observes judged case receipts and separately retained browser evidence.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal, Self

from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterprise_analytics_agent.adapters.athena_cache_identity import verified_snapshot_identity
from enterprise_analytics_agent.adapters.bedrock_model_catalog import get_model
from enterprise_analytics_agent.adapters.deployment_controller import (
    DeploymentController,
    DeploymentError,
    DeploymentLimits,
)
from enterprise_analytics_agent.adapters.model_stream_ui import (
    StreamingQuestions,
    verify_developer_identity,
    verify_local_inputs,
    verify_target,
)
from enterprise_analytics_agent.adapters.operator_reads import ReadPool
from enterprise_analytics_agent.adapters.s3_publication import PublicationConfig, get_ready_manifest
from enterprise_analytics_agent.adapters.ui_live import runtime_lease
from enterprise_analytics_agent.adapters.ui_release import (
    ReleaseRecord,
    make_record,
    verify_publication,
    verify_release,
)
from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache
from enterprise_analytics_agent.retail_evaluation.reporting import _redact
from enterprise_analytics_agent.ui.model_streams import (
    StreamingLedger,
    StreamingReleases,
    StreamingReview,
    StreamRelease,
    StreamTarget,
    verify_approval,
)
from enterprise_analytics_agent.ui.models import AskRequest, UiError, UiResult
from enterprise_analytics_agent.ui.runtime_sessions import (
    RuntimeSessionManager,
    RuntimeSessionReuseSettings,
)
from enterprise_analytics_agent.ui.server import AgentModel, Workbench, make_server
from enterprise_analytics_agent.ui.shared import SharedReview
from enterprise_analytics_agent.ui.validation_campaign import ValidationCampaign, ValidationPlan
from enterprise_analytics_agent.ui.validation_campaign import (
    validate_deployment_allocation as verify_case_allocation,
)
from infrastructure.agentcore.model_cache_admin_validation import validate_report
from infrastructure.agentcore.model_cache_workflow import (
    CreationDeploymentController,
    ModelCacheWorkflow,
    TargetChange,
    _write_new,
    error_record,
    missing_stack_response,
)

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "453711491609"
REGION = "us-west-2"
BUCKET = "enterprise-analytics-dev-453711491609-us-west-2-agent-code"
EXECUTION_ROLE = f"arn:aws:iam::{ACCOUNT}:role/cdk-hnb659fds-cfn-exec-role-{ACCOUNT}-{REGION}"
SDK_CONFIG = Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 1})


class ModelCacheLivePlan(BaseModel):
    """Repository-relative pins; sha256 is the preparation hash approved by the owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal["model-cache-live-v1"] = "model-cache-live-v1"
    profile: Literal["analytics-dev"] = "analytics-dev"
    account: Literal["453711491609"] = "453711491609"
    region: Literal["us-west-2"] = "us-west-2"
    source_commit: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
    review_path: str
    deployment_config_path: str
    candidate_assembly: str
    validation_plan_path: str
    artifact_path: str
    canonical_directory: str = "artifacts/milestone-5/canonical/retail-v1"
    baseline_review_path: str
    baseline_releases_path: str
    restoration_assemblies: dict[str, str]
    changes: tuple[TargetChange, ...]
    pinned_files: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]]
    controller_lock_path: str
    retained_process_guards: tuple[str, ...] = ()
    permission_proposal_path: str
    administrator_evidence_path: str
    legacy_review_path: Literal["evaluations/ui-shared/interactive-02.proposed.json"] = (
        "evaluations/ui-shared/interactive-02.proposed.json"
    )
    legacy_release_path: Literal[
        "artifacts/ui-shared/interactive-02-preparation/release-record.json"
    ] = "artifacts/ui-shared/interactive-02-preparation/release-record.json"
    ui_port: Annotated[int, Field(ge=1024, le=65535)] = 8512
    evaluation_seconds: Annotated[int, Field(ge=600, le=14400)] = 10800

    @model_validator(mode="after")
    def coherent_actions(self) -> Self:
        keys = [change.model_key for change in self.changes]
        if len(keys) != 10 or len(set(keys)) != 10:
            raise ValueError("This reviewed release requires ten distinct model operations")
        updates = {change.model_key for change in self.changes if change.operation == "update"}
        if len(updates) != 4:
            raise ValueError("This fresh inventory requires four updates and six creations")
        if set(self.restoration_assemblies) != updates:
            raise ValueError("Every update needs its own exact captured restoration assembly")
        required = {
            self.review_path,
            self.deployment_config_path,
            self.validation_plan_path,
            self.baseline_review_path,
            self.baseline_releases_path,
            self.permission_proposal_path,
            self.legacy_review_path,
            self.legacy_release_path,
            "infrastructure/agentcore/model_cache_live.py",
            "infrastructure/agentcore/model_cache_workflow.py",
            "infrastructure/agentcore/model_cache_admin.py",
            "infrastructure/agentcore/model_cache_admin_validation.py",
            "evaluations/bedrock-streaming/models.account-available.json",
        }
        if not required <= self.pinned_files.keys():
            raise ValueError("Preparation lacks required review/operator/restoration byte pins")
        return self

    @property
    def sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest()


def local_path(root: Path, value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != value:
        raise ValueError("Use an unaliased repository-relative operator path")
    result = root / path
    if result.resolve() != result or not result.is_relative_to(root):
        raise ValueError("Operator paths must remain inside the original checkout")
    return result


def write_evidence(path: Path, value: object) -> None:
    _write_new(path, _redact(value))


def unresolved_process_guard(value: dict[str, Any]) -> bool:
    return (
        value.get("active", False) is not False
        or value.get("requires_inspection", False) is not False
        or (value.get("process_started") is True and value.get("process_reaped") is not True)
    )


def verify_model_access(
    reads: Any,
    models: tuple[Any, ...],
    *,
    diagnostic: Callable[[str, str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Fresh routing and developer availability, explicitly not workload inference."""
    observations: dict[str, Any] = {}
    client = reads.client("bedrock")
    for model in models:
        identifier = model.settings.model_id
        observation: dict[str, Any] = {"effective_workload_inference_verified": False}
        if identifier.startswith("us."):
            profile = client.get_inference_profile(inferenceProfileIdentifier=identifier)
            if diagnostic is not None:
                diagnostic(model.key, "get_inference_profile", profile)
            expected = set(model.model_resource_arns) - {
                f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{identifier}"
            }
            if (
                profile.get("status") != "ACTIVE"
                or profile.get("inferenceProfileId") != identifier
                or {entry["modelArn"] for entry in profile.get("models", [])} != expected
            ):
                raise DeploymentError("Current inference-profile routing differs from the review")
            observation["profile"] = profile
            identifier = identifier.removeprefix("us.")
        availability = client.get_foundation_model_availability(modelId=identifier)
        if diagnostic is not None:
            diagnostic(model.key, "get_foundation_model_availability", availability)
        # These exact version-zero aliases are established by retained AWS
        # availability responses. Invocation IDs, role resources and profile
        # destinations remain version-pinned; never strip versions generically.
        versionless_availability = {
            "amazon.nova-lite-v1:0": "amazon.nova-lite-v1",
            "qwen.qwen3-235b-a22b-2507-v1:0": "qwen.qwen3-235b-a22b-2507-v1",
        }
        availability_ids = (identifier, versionless_availability.get(identifier, identifier))
        if (
            availability.get("modelId") not in availability_ids
            or availability.get("authorizationStatus") != "AUTHORIZED"
            or availability.get("agreementAvailability", {}).get("status") != "AVAILABLE"
            or availability.get("entitlementAvailability") != "AVAILABLE"
            or availability.get("regionAvailability") != "AVAILABLE"
        ):
            raise DeploymentError("Current developer model availability is not verified")
        observation["developer_availability"] = availability
        observations[model.key] = observation
    return observations


def drain_backend(
    app: Workbench,
    *,
    timeout_seconds: float = 600,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Never release a worker-owned lock; wait only within the cleanup budget."""
    deadline = monotonic() + timeout_seconds
    while app.lock.locked() and monotonic() < deadline:
        sleep(min(0.25, max(0, deadline - monotonic())))
    return not app.lock.locked()


def verify_assembly(root: Path, relative: str, pins: dict[str, str], allowed: set[str]) -> None:
    """Pin every CDK input and bind template assets to this account/region only."""
    directory = local_path(root, relative)
    if not (directory / "manifest.json").is_file():
        raise ValueError("A deployable CloudAssembly manifest is required")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("CloudAssembly aliases are not allowed")
        if path.is_file():
            pin = pins.get(str(path.relative_to(root)))
            if pin is None:
                raise ValueError("CloudAssembly contains an unpinned execution input")
            if hashlib.sha256(path.read_bytes()).hexdigest() != pin:
                raise ValueError("CloudAssembly execution input changed after preparation")
    manifest = json.loads((directory / "manifest.json").read_bytes())
    artifacts = manifest.get("artifacts", {})
    found: set[str] = set()
    for key, item in artifacts.items():
        kind = item.get("type")
        if kind == "aws:cloudformation:stack":
            if key not in allowed or item.get("environment") != f"aws://{ACCOUNT}/{REGION}":
                raise ValueError("CloudAssembly contains an unreviewed target")
            properties = item["properties"]
            template = directory / f"{key}.template.json"
            if properties.get("templateFile") != template.name:
                raise ValueError("CloudAssembly template path differs")
            digest = hashlib.sha256(template.read_bytes()).hexdigest()
            if (
                properties.get("cloudFormationExecutionRoleArn", "").replace(
                    "${AWS::Partition}", "aws"
                )
                != EXECUTION_ROLE
            ):
                raise ValueError("CloudAssembly execution role differs")
            bucket = f"cdk-hnb659fds-assets-{ACCOUNT}-{REGION}"
            if properties.get("stackTemplateAssetObjectUrl") != f"s3://{bucket}/{digest}.json":
                raise ValueError("CloudAssembly template asset URL is stale or out of scope")
            dependencies = item.get("dependencies", [])
            if dependencies != [key + ".assets"]:
                raise ValueError("CloudAssembly may depend only on its exact template asset")
            asset_item = artifacts.get(key + ".assets", {})
            if asset_item.get("type") != "cdk:asset-manifest":
                raise ValueError("CloudAssembly lacks its exact asset manifest")
            filename = asset_item.get("properties", {}).get("file")
            if filename != key + ".assets.json":
                raise ValueError("CloudAssembly asset path differs")
            assets = json.loads((directory / filename).read_bytes())
            files = assets.get("files", {})
            if set(files) != {digest} or assets.get("dockerImages", {}):
                raise ValueError("Only the exact source template asset may be published")
            asset = files[digest]
            if asset.get("source") != {"path": template.name, "packaging": "file"}:
                raise ValueError("CloudAssembly source asset differs")
            destinations = asset.get("destinations", {})
            if len(destinations) != 1:
                raise ValueError("A single reviewed asset destination is required")
            destination = next(iter(destinations.values()))
            if (
                destination.get("bucketName") != bucket
                or destination.get("objectKey") != digest + ".json"
                or destination.get("region") != REGION
                or destination.get("assumeRoleArn", "").replace("${AWS::Partition}", "aws")
                != f"arn:aws:iam::{ACCOUNT}:role/"
                f"cdk-hnb659fds-file-publishing-role-{ACCOUNT}-{REGION}"
            ):
                raise ValueError(
                    "CloudAssembly asset destination is outside the reviewed bootstrap"
                )
            found.add(key)
        elif kind not in {"cdk:asset-manifest", "cdk:tree"}:
            raise ValueError("Unsupported CloudAssembly artifact kind")
    if not found:
        raise ValueError("CloudAssembly contains no reviewed stack")


@dataclass(frozen=True)
class Loaded:
    root: Path
    plan: ModelCacheLivePlan
    review: StreamingReview
    baseline_review: StreamingReview
    baseline_releases: StreamingReleases
    validation: ValidationPlan | None


class ValidationWorkbench(Workbench):
    """The normal UI path with a one-way, server-owned cleanup dispatch gate."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.stopping = threading.Event()

    def stop_dispatch(self) -> None:
        self.stopping.set()

    def _execute(
        self,
        request: AskRequest,
        backend: AgentModel | None,
        emit: Callable[[dict[str, object]], None] | None = None,
    ) -> UiResult:
        # Recheck at the execution boundary: a slow accepted HTTP request may
        # finish reading its body only after the listening socket is closed.
        if self.stopping.is_set():
            raise UiError("Validation has stopped; no further question is authorized.")
        return super()._execute(request, backend, emit)


def load_plan(root: Path, path: Path, *, restoring: bool = False) -> Loaded:
    root = root.resolve()
    plan = ModelCacheLivePlan.model_validate_json(path.read_bytes())
    for name, expected in plan.pinned_files.items():
        # Cleanup does not depend on the new archive, canonical files or candidate
        # assembly remaining available. Trusted operator/restoration pins still apply.
        if restoring and (
            name == plan.artifact_path
            or name
            in {
                plan.validation_plan_path,
                plan.deployment_config_path,
                plan.administrator_evidence_path,
                plan.permission_proposal_path,
            }
            or name.startswith(plan.candidate_assembly + "/")
            or name.startswith(plan.canonical_directory + "/")
        ):
            continue
        actual = local_path(root, name)
        if hashlib.sha256(actual.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Reviewed operator file changed: {name}")
    review = StreamingReview.model_validate_json(local_path(root, plan.review_path).read_bytes())
    baseline = StreamingReview.model_validate_json(
        local_path(root, plan.baseline_review_path).read_bytes()
    )
    releases = StreamingReleases.model_validate_json(
        local_path(root, plan.baseline_releases_path).read_bytes()
    )
    releases.validate_review(baseline)
    validation = (
        None
        if restoring
        else ValidationPlan.model_validate_json(
            local_path(root, plan.validation_plan_path).read_bytes()
        )
    )
    if validation is not None:
        if getattr(review, "validation_plan_sha256", None) != validation.sha256:
            raise ValueError("The exact 38-case validation plan is not review-bound")
        verify_case_allocation(validation, {target.model_key for target in review.targets})
        from enterprise_analytics_agent.adapters.model_stream_cli import acceptance_cases
        from enterprise_analytics_agent.retail_evaluation.cases import load_goldens, load_suite

        accepted_cases = acceptance_cases(root)
        suite = load_suite(root / "evaluations/retail-v1/questions.json")
        goldens = load_goldens(root / "evaluations/retail-v1/expected-results.json", suite)
        for item in validation.cases:
            if item.phase != "cache":
                expected_case, expected_golden = accepted_cases[
                    1 if item.phase == "aws_all_five" else 0
                ]
            else:
                expected_case = next(case for case in suite.cases if case.id == item.case.id)
                expected_golden = next(
                    golden for golden in goldens.cases if golden.case_id == item.case.id
                )
            if item.case != expected_case or item.golden != expected_golden:
                raise ValueError(
                    "Validation requests/values differ from the independent frozen cases"
                )
    if {c.model_key for c in plan.changes} != {t.model_key for t in review.targets}:
        raise ValueError("Fresh change inventory differs from the reviewed target set")
    if any(
        target.metric_cache != MetricCacheSettings(enabled=True, ttl_seconds=300, capacity=128)
        for target in review.targets
    ):
        raise ValueError("The cache must bind the reviewed enabled/300s/128 configuration")
    if plan.artifact_path != review.artifact_path:
        raise ValueError("Candidate artifact paths differ")
    if not restoring:
        selected = json.loads(
            local_path(
                root, "evaluations/bedrock-streaming/models.account-available.json"
            ).read_bytes()
        )
        if {target.model_key for target in review.targets} != set(
            selected["requested_models"] + selected["retained_models"]
        ):
            raise ValueError("The candidate differs from the reviewed ten-model selection")
        if review.runtime_session_reuse != RuntimeSessionReuseSettings(
            idle_seconds=540, max_lifetime_seconds=1740, capacity=32
        ):
            raise ValueError("The reviewed cache session-reuse configuration differs")
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", plan.source_commit, "HEAD"], cwd=root, check=True
        )
        dirty = subprocess.check_output(
            [
                "git",
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                "src",
                "infrastructure",
                "pyproject.toml",
                "poetry.lock",
            ],
            cwd=root,
        )
        if dirty:
            raise ValueError("Relevant source/operator/configuration work is not committed")
        verify_local_inputs(root, review, local_path(root, plan.canonical_directory))
        from infrastructure.agentcore.prepare_workbench_models import verify_archive

        verify_archive(root, local_path(root, plan.artifact_path))
        from infrastructure.cdk.streaming_app import StreamingDeploymentConfig

        config = StreamingDeploymentConfig.model_validate_json(
            local_path(root, plan.deployment_config_path).read_bytes()
        )
        if (
            config.artifact_sha256 != review.artifact_sha256
            or config.artifact_key != review.artifact_key
            or config.metric_cache != review.targets[0].metric_cache
            or config.idle_session_timeout_seconds != 600
            or config.max_lifetime_seconds != 1800
        ):
            raise ValueError("Deployment configuration differs from the reviewed artifact/cache")
        for target in review.targets:
            model = next((item for item in config.models if item.key == target.model_key), None)
            if (
                model is None
                or model.settings != target.settings
                or model.runtime_name != target.runtime_name
                or model.transport != get_model(target.model_key).transport
            ):
                raise ValueError("Deployment model/transport configuration differs from review")
        verify_assembly(
            root,
            plan.candidate_assembly,
            plan.pinned_files,
            {"enterprise-analytics-stream-" + t.model_key for t in review.targets},
        )
    old_names = {"enterprise-analytics-stream-" + t.model_key for t in baseline.targets}
    for assembly in set(plan.restoration_assemblies.values()):
        verify_assembly(root, assembly, plan.pinned_files, old_names)
    for change in plan.changes:
        path = (
            local_path(root, plan.candidate_assembly)
            / f"enterprise-analytics-stream-{change.model_key}.template.json"
        )
        if not restoring:
            target = next(t for t in review.targets if t.model_key == change.model_key)
            template = json.loads(path.read_bytes())
            if (
                hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()
                != target.template_sha256
            ):
                raise ValueError("Candidate template canonical digest differs")
        if change.operation == "update":
            old = next(t for t in baseline.targets if t.model_key == change.model_key)
            original = local_path(root, plan.restoration_assemblies[change.model_key]) / path.name
            template = json.loads(original.read_bytes())
            if (
                hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()
                != old.template_sha256
            ):
                raise ValueError("Restoration template differs from the captured original")
    return Loaded(root, plan, review, baseline, releases, validation)


class LiveBoundaries:
    """Single selected profile; bounded reads, single-attempt mutations/invocations."""

    def __init__(self, loaded: Loaded, output: Path, approval: object | None = None) -> None:
        self.loaded, self.output, self.approval = loaded, output, approval
        self.session: Any = None
        self.pool: ReadPool | None = None
        self.uploaded_version: str | None = None
        self.created_ids: dict[str, str] = {}
        self.original_operation: Path | None = None
        self.started_at = datetime.now(UTC)

    def lease(self) -> Any:
        return runtime_lease(self.loaded.root)

    def reads(self, phase: str, seconds: float = 120) -> Any:
        assert self.pool is not None
        return self.pool.view(time.monotonic() + seconds, phase)

    def _record_model_observation(
        self, model_key: str, operation: str, response: dict[str, Any]
    ) -> None:
        """Retain at most two bounded, redacted observations per selected model."""
        if re.fullmatch(r"[a-z][a-z0-9-]{0,63}", model_key) is None or operation not in {
            "get_inference_profile",
            "get_foundation_model_availability",
        }:
            raise DeploymentError("Unexpected model-inspection diagnostic identity")
        metadata = response.get("ResponseMetadata", {})
        value = _redact(
            {
                "observed_at": datetime.now(UTC),
                "model_key": model_key,
                "operation": operation,
                "aws_request_id": metadata.get("RequestId"),
                "aws_http_status": metadata.get("HTTPStatusCode"),
                "response": response,
            }
        )
        if len(json.dumps(value).encode()) > 128 * 1024:
            raise DeploymentError("Model-inspection diagnostic exceeded its bounded size")
        _write_new(self.output / "model-observations" / f"{model_key}.{operation}.json", value)

    def _stack(self, change: TargetChange, reader: Any) -> dict[str, Any] | None:
        name = "enterprise-analytics-stream-" + change.model_key
        try:
            values = reader.client("cloudformation").describe_stacks(StackName=name)["Stacks"]
        except Exception as exc:
            if missing_stack_response(exc, name):
                return None
            raise
        if len(values) != 1 or values[0].get("StackName") != name:
            raise DeploymentError("Unexpected CloudFormation identity")
        if values[0].get("RoleARN") != EXECUTION_ROLE or not str(
            values[0].get("StackId", "")
        ).startswith(f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{name}/"):
            raise DeploymentError("CloudFormation account, region or execution role differs")
        return dict(values[0])

    def preflight(self) -> dict[str, Any]:
        import boto3

        loaded, plan = self.loaded, self.loaded.plan
        self.session = boto3.Session(profile_name="analytics-dev", region_name=REGION)
        self.pool = ReadPool(self.session, self.output / "operator-reads.jsonl")
        reads = self.reads("model-cache-preflight", 600)
        identity = reads.client("sts").get_caller_identity()
        verify_developer_identity(identity)
        inventory: list[dict[str, Any]] = []
        token = None
        seen: set[str] = set()
        for _ in range(20):
            response = reads.client("bedrock-agentcore-control").list_agent_runtimes(
                maxResults=100, **({"nextToken": token} if token is not None else {})
            )
            inventory.extend(response["agentRuntimes"])
            token = response.get("nextToken")
            if not token:
                break
            if not isinstance(token, str) or token in seen:
                raise DeploymentError("Runtime inventory pagination is invalid")
            seen.add(token)
        else:
            raise DeploymentError("Runtime inventory exceeded its bounded page budget")
        for name in (plan.controller_lock_path, *plan.retained_process_guards):
            path = local_path(loaded.root, name)
            if path.exists() and unresolved_process_guard(json.loads(path.read_bytes())):
                raise DeploymentError("A retained deployment process remains unresolved")
        from infrastructure.cdk.streaming_app import StreamingDeploymentConfig

        deployment = StreamingDeploymentConfig.model_validate_json(
            local_path(loaded.root, plan.deployment_config_path).read_bytes()
        )
        models = verify_model_access(
            reads, deployment.models, diagnostic=self._record_model_observation
        )
        old = SharedReview.model_validate_json(
            local_path(loaded.root, plan.legacy_review_path).read_bytes()
        )
        expected = ReleaseRecord.model_validate_json(
            local_path(loaded.root, plan.legacy_release_path).read_bytes()
        )
        checkpoint = verify_release(old, session=reads, kind="candidate")
        observed = make_record(old, checkpoint, kind="candidate")
        if observed.runtime_version != expected.runtime_version or observed.runtime_version != "15":
            raise DeploymentError("The retained legacy cleanup checkpoint drifted")
        publication = verify_publication(old, reads, root=loaded.root)
        s3 = reads.client("s3")
        settings = loaded.review.targets[0].settings
        manifest = get_ready_manifest(
            s3=s3,
            bucket=settings.source_bucket,
            dataset_version="retail-v1",
            expected_account_id=ACCOUNT,
        )
        source_identity = verified_snapshot_identity(
            manifest=manifest,
            s3=s3,
            glue=reads.client("glue"),
            config=PublicationConfig(
                bucket=settings.source_bucket,
                database=settings.database,
                expected_account_id=ACCOUNT,
                table_prefix=settings.table_prefix,
            ),
        )
        if source_identity is None:
            raise DeploymentError(
                "Current publication cannot establish reliable cache source identity"
            )
        targets: dict[str, Any] = {}
        for change in plan.changes:
            stack = self._stack(change, reads)
            if change.operation == "create":
                if stack is not None:
                    raise DeploymentError("A reviewed new target already has a stack")
                name = next(
                    target.runtime_name
                    for target in loaded.review.targets
                    if target.model_key == change.model_key
                )
                if any(item.get("agentRuntimeName") == name for item in inventory):
                    raise DeploymentError("A reviewed new target has an orphan/surviving Runtime")
                targets[change.model_key] = {"operation": "create", "stack_absent": True}
            else:
                if stack is None or stack.get("StackId") != change.baseline_stack_id:
                    raise DeploymentError("An original stack was replaced or is unavailable")
                target = next(
                    t for t in loaded.baseline_review.targets if t.model_key == change.model_key
                )
                release = next(
                    r for r in loaded.baseline_releases.models if r.model_key == change.model_key
                )
                targets[change.model_key] = verify_target(
                    reads, loaded.baseline_review, loaded.baseline_releases, target, release
                )
        # No developer IAM inspection or guessed missing grants. Validate the
        # administrator's current policy/attachment readback and concrete CFN-role
        # simulations independently, accepting broader existing grants without
        # requiring duplicate exact-document attachments.
        evidence_path = local_path(loaded.root, plan.administrator_evidence_path)
        administrator = json.loads(evidence_path.read_bytes()) if evidence_path.is_file() else None
        administrator_validation = (
            validate_report(
                local_path(loaded.root, plan.permission_proposal_path).read_bytes(),
                administrator,
                collector_source_sha256=plan.pinned_files[
                    "infrastructure/agentcore/model_cache_admin.py"
                ],
            )
            if isinstance(administrator, dict)
            else {
                "passed": False,
                "reasons": ["Current administrator evidence is not available"],
                "effective_workload_access_verified": False,
            }
        )
        administrator_ready = administrator_validation["passed"] is True
        result = {
            "identity": identity,
            "legacy": checkpoint,
            "publication": publication,
            "cache_source_identity": vars(source_identity),
            "targets": targets,
            "runtime_inventory": inventory,
            "model_access_observations": models,
            "administrator_ready": administrator_ready,
            "administrator_validation": administrator_validation,
            "at": datetime.now(UTC),
        }
        if self.approval is not None and not administrator_ready:
            write_evidence(self.output / "administrator-blocker.json", result)
            raise DeploymentError(
                "Fresh administrator evidence is incomplete; no mutation permitted"
            )
        return result

    def upload(self) -> str:
        assert self.session is not None
        review = self.loaded.review
        content = local_path(self.loaded.root, self.loaded.plan.artifact_path).read_bytes()
        if (
            hashlib.sha256(content).hexdigest() != review.artifact_sha256
            or len(content) != review.artifact_bytes
        ):
            raise DeploymentError("Candidate archive changed before conditional upload")
        s3 = self.session.client("s3", config=SDK_CONFIG)
        result = s3.put_object(
            Bucket=BUCKET,
            Key=review.artifact_key,
            Body=content,
            IfNoneMatch="*",
            ExpectedBucketOwner=ACCOUNT,
            ChecksumSHA256=base64.b64encode(bytes.fromhex(review.artifact_sha256)).decode(),
        )
        write_evidence(self.output / "candidate-upload.response.json", result)
        version = result.get("VersionId")
        if not isinstance(version, str) or not version.strip() or version == "null":
            raise DeploymentError("Upload did not return a real immutable S3 VersionId")
        self.uploaded_version = version
        head = s3.head_object(
            Bucket=BUCKET,
            Key=review.artifact_key,
            VersionId=version,
            ChecksumMode="ENABLED",
            ExpectedBucketOwner=ACCOUNT,
        )
        if (
            head.get("VersionId") != version
            or head.get("ContentLength") != len(content)
            or head.get("ChecksumSHA256")
            != base64.b64encode(bytes.fromhex(review.artifact_sha256)).decode()
        ):
            raise DeploymentError("Uploaded actual version checksum or size differs")
        write_evidence(
            self.output / "candidate-version.json",
            {
                "artifact_sha256": review.artifact_sha256,
                "version_id": version,
                "put": result,
                "head": head,
            },
        )
        return version

    def _proof(
        self, target: StreamTarget, version: str, deadline: float, *, original: bool = False
    ) -> dict[str, Any]:
        assert self.pool is not None
        reads = self.pool.view(deadline, "original-proof" if original else "candidate-proof")
        stack = self._stack(TargetChange(target.model_key, "create"), reads)
        if stack is None:
            raise DeploymentError("The deployed target stack is absent")
        outputs = {item["OutputKey"]: item["OutputValue"] for item in stack.get("Outputs", [])}
        arn = outputs.get("RuntimeArn")
        if not isinstance(arn, str) or not arn.startswith(
            f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{target.runtime_name}-"
        ):
            raise DeploymentError("The stack has no exact expected Runtime ARN output")
        runtime = reads.client("bedrock-agentcore-control").get_agent_runtime(
            agentRuntimeId=arn.rsplit("/", 1)[1]
        )
        release = StreamRelease(
            model_key=target.model_key,
            runtime_arn=arn,
            runtime_version=runtime["agentRuntimeVersion"],
            configuration_sha256=target.configuration_sha256,
            template_sha256=target.template_sha256,
        )
        # This projection is read-only verification of one member of the approved
        # review. It grants no smaller execution/allowance or invented other ARNs.
        review = self.loaded.baseline_review if original else self.loaded.review
        projected = review.model_copy(update={"targets": (target,)})
        releases = StreamingReleases(
            review_sha256=projected.sha256, artifact_version_id=version, models=(release,)
        )
        proof = verify_target(reads, projected, releases, target, release)
        return {
            "release": release.model_dump(mode="json"),
            "stack": stack,
            "runtime": runtime,
            "verification": proof,
        }

    def _new_group(self, arn: str) -> None:
        assert self.session is not None
        group = "/aws/bedrock-agentcore/runtimes/" + arn.rsplit("/", 1)[1] + "-DEFAULT"
        logs = self.session.client("logs", config=SDK_CONFIG)
        try:
            logs.create_log_group(
                logGroupName=group, tags={"Project": "enterprise-analytics-stream"}
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ResourceAlreadyExistsException":
                raise
        logs.put_retention_policy(logGroupName=group, retentionInDays=7)
        write_evidence(
            self.output / ("log-retention-" + arn.rsplit("/", 1)[1] + ".json"),
            {"group": group, "retention_days": 7},
        )

    def deploy(self, change: TargetChange, version: str) -> dict[str, Any]:
        assert self.pool is not None
        pool = self.pool
        plan, loaded = self.loaded.plan, self.loaded
        target = next(t for t in loaded.review.targets if t.model_key == change.model_key)
        template = (
            local_path(loaded.root, plan.candidate_assembly)
            / f"enterprise-analytics-stream-{change.model_key}.template.json"
        )
        verify_assembly(
            loaded.root,
            plan.candidate_assembly,
            plan.pinned_files,
            {"enterprise-analytics-stream-" + item.model_key for item in loaded.review.targets},
        )
        template_pin = plan.pinned_files[str(template.relative_to(loaded.root))]
        group_prepared = False

        def verify(deadline: float) -> dict[str, Any]:
            nonlocal group_prepared
            if change.operation == "create" and not group_prepared:
                stack = self._stack(change, pool.view(deadline, "new-log-group-identity"))
                if stack is None:
                    raise DeploymentError("New stack is not available for logging setup")
                arn = next(
                    item["OutputValue"]
                    for item in stack["Outputs"]
                    if item["OutputKey"] == "RuntimeArn"
                )
                if (
                    not isinstance(arn, str)
                    or re.fullmatch(
                        rf"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/{target.runtime_name}-[A-Za-z0-9]+",
                        arn,
                    )
                    is None
                ):
                    raise DeploymentError("Unexpected Runtime identity; log-group mutation stopped")
                group_prepared = True
                try:
                    self._new_group(arn)
                except Exception as exc:
                    raise DeploymentError("Approved new log-group setup failed; no retry") from exc
            return self._proof(target, version, deadline)

        def baseline(stack: dict[str, Any], body: dict[str, Any]) -> None:
            if stack.get("StackId") != change.baseline_stack_id:
                raise DeploymentError("The captured existing stack was replaced")
            old = next(t for t in loaded.baseline_review.targets if t.model_key == change.model_key)
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            if digest != old.template_sha256:
                raise DeploymentError("The original template changed after preflight")
            self._proof(
                old,
                loaded.baseline_releases.artifact_version_id,
                time.monotonic() + 120,
                original=True,
            )

        cls = CreationDeploymentController if change.operation == "create" else DeploymentController
        controller = cls(
            self.output / "deployments",
            None,
            lock_path=local_path(loaded.root, plan.controller_lock_path),
            stack_name="enterprise-analytics-stream-" + change.model_key,
            template_name=template.name,
            expected_execution_role=EXECUTION_ROLE,
            baseline_validator=baseline if change.operation == "update" else None,
            read_client=lambda deadline: pool.view(deadline, "deploy-" + change.model_key).client(
                "cloudformation"
            ),
            limits=DeploymentLimits(
                deployment_seconds=900,
                settle_seconds=120,
                verification_seconds=120,
                cleanup_seconds=5,
            ),
        )
        previous = os.environ.get("AWS_MAX_ATTEMPTS")
        os.environ["AWS_MAX_ATTEMPTS"] = "1"
        try:
            proof = controller.deploy(
                str(template.parent),
                version,
                "deploy-" + change.model_key,
                verify,
                template_sha256=template_pin,
            )
        finally:
            if previous is None:
                os.environ.pop("AWS_MAX_ATTEMPTS", None)
            else:
                os.environ["AWS_MAX_ATTEMPTS"] = previous
        if change.operation == "create":
            self.created_ids[change.model_key] = proof["stack"]["StackId"]
        write_evidence(self.output / f"deploy-{change.model_key}.verified.json", proof)
        return proof

    def validate_releases(self, proofs: list[dict[str, Any]]) -> None:
        assert self.uploaded_version is not None
        releases = StreamingReleases(
            review_sha256=self.loaded.review.sha256,
            artifact_version_id=self.uploaded_version,
            models=tuple(StreamRelease.model_validate(p["release"]) for p in proofs),
        )
        releases.validate_review(self.loaded.review)
        write_evidence(self.output / "releases.bound.json", releases.model_dump(mode="json"))

    def safe_to_restore(self, attempted: list[TargetChange]) -> bool:
        lock = local_path(self.loaded.root, self.loaded.plan.controller_lock_path)
        if lock.exists() and unresolved_process_guard(json.loads(lock.read_bytes())):
            return False
        assert self.pool is not None
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            reader = self.pool.view(deadline, "safe-restoration")
            budget = StreamingLedger(self.loaded.root, self.loaded.review).summary()
            failures = budget.get("request_failures", [])
            waiting = (
                max(
                    (
                        int(item.get("wait_seconds", 0))
                        for item in failures
                        if isinstance(item, dict)
                    ),
                    default=0,
                )
                if isinstance(failures, list)
                else 0
            )
            busy = bool(budget.get("incomplete")) or waiting > 0
            for change in attempted:
                stack = self._stack(change, reader)
                busy |= stack is not None and str(stack.get("StackStatus", "")).endswith(
                    "_IN_PROGRESS"
                )
                if change.operation == "update" and (
                    stack is None or stack.get("StackId") != change.baseline_stack_id
                ):
                    return False
            if not busy:
                return True
            time.sleep(min(3, max(0, deadline - time.monotonic())))
        return False

    def restore(self, change: TargetChange) -> dict[str, Any]:
        assert self.session is not None and self.pool is not None
        pool = self.pool
        loaded, plan = self.loaded, self.loaded.plan
        reader = self.reads("restore-identity-" + change.model_key)
        stack = self._stack(change, reader)
        if change.operation == "create":
            if stack is None:
                return {"model_key": change.model_key, "already_absent": True}
            expected = self.created_ids.get(change.model_key)
            retained = self.original_operation or self.output
            controller_record = (
                retained / "deployments" / f"deploy-{change.model_key}.controller.json"
            )
            if expected is None and controller_record.is_file():
                controller_evidence = json.loads(controller_record.read_bytes())
                expected = controller_evidence.get("created_stack_id")
                if (
                    expected is None
                    and controller_evidence.get("initially_absent") is True
                    and controller_evidence.get("process_started") is True
                ):
                    intent = json.loads(
                        (retained / f"deploy-{change.model_key}.intent.json").read_bytes()
                    )
                    cfn = self.session.client("cloudformation", config=SDK_CONFIG)
                    body = cfn.get_template(StackName=stack["StackId"], TemplateStage="Original")[
                        "TemplateBody"
                    ]
                    body = json.loads(body) if isinstance(body, str) else body
                    target = next(
                        t for t in loaded.review.targets if t.model_key == change.model_key
                    )
                    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
                    parameters = {
                        item["ParameterKey"]: item["ParameterValue"]
                        for item in stack.get("Parameters", [])
                    }
                    created = stack.get("CreationTime")
                    intent_time = datetime.fromisoformat(intent["at"])
                    if (
                        digest == target.template_sha256
                        and parameters.get("ArtifactVersionId") == intent.get("artifact_version_id")
                        and isinstance(created, datetime)
                        and created.tzinfo is not None
                        and created >= intent_time
                    ):
                        expected = stack["StackId"]
                        write_evidence(
                            self.output / f"delete-{change.model_key}.ownership.json",
                            {"controller": controller_evidence, "intent": intent, "stack": stack},
                        )
            if expected is None or stack.get("StackId") != expected:
                raise DeploymentError("Cannot prove ownership of the new stack; deletion stopped")
            cfn = self.session.client("cloudformation", config=SDK_CONFIG)
            write_evidence(
                self.output / f"delete-{change.model_key}.before.json",
                cfn.describe_stack_events(StackName=expected),
            )
            cfn.delete_stack(StackName=expected)
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                current = self._stack(
                    change, self.pool.view(deadline, "delete-" + change.model_key)
                )
                if current is None:
                    return {"model_key": change.model_key, "deleted_stack_id": expected}
                if (
                    current.get("StackId") != expected
                    or current.get("StackStatus") == "DELETE_FAILED"
                ):
                    raise DeploymentError("Deletion failed or stack identity changed")
                time.sleep(min(3, max(0, deadline - time.monotonic())))
            raise DeploymentError("Owned stack deletion remains unresolved")
        if stack is None or stack.get("StackId") != change.baseline_stack_id:
            raise DeploymentError("The restoration baseline identity is unavailable")
        old = next(t for t in loaded.baseline_review.targets if t.model_key == change.model_key)
        template = (
            local_path(loaded.root, plan.restoration_assemblies[change.model_key])
            / f"enterprise-analytics-stream-{change.model_key}.template.json"
        )
        verify_assembly(
            loaded.root,
            plan.restoration_assemblies[change.model_key],
            plan.pinned_files,
            {
                "enterprise-analytics-stream-" + item.model_key
                for item in loaded.baseline_review.targets
            },
        )
        template_pin = plan.pinned_files[str(template.relative_to(loaded.root))]
        head = reader.client("s3").head_object(
            Bucket=BUCKET,
            Key=loaded.baseline_review.artifact_key,
            VersionId=loaded.baseline_releases.artifact_version_id,
            ChecksumMode="ENABLED",
            ExpectedBucketOwner=ACCOUNT,
        )
        if (
            head.get("VersionId") != loaded.baseline_releases.artifact_version_id
            or head.get("ContentLength") != loaded.baseline_review.artifact_bytes
            or head.get("ChecksumSHA256")
            != base64.b64encode(bytes.fromhex(loaded.baseline_review.artifact_sha256)).decode()
        ):
            raise DeploymentError("The pinned original restoration object differs")

        def baseline(actual: dict[str, Any], body: dict[str, Any]) -> None:
            if actual.get("StackId") != change.baseline_stack_id:
                raise DeploymentError("The restoration stack was replaced")
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            candidate = next(t for t in loaded.review.targets if t.model_key == change.model_key)
            params = {p["ParameterKey"]: p["ParameterValue"] for p in actual.get("Parameters", [])}
            if (digest, params.get("ArtifactVersionId")) not in {
                (old.template_sha256, loaded.baseline_releases.artifact_version_id),
                (candidate.template_sha256, self.uploaded_version),
            }:
                raise DeploymentError("Restoration baseline is outside the approved old/new pair")

        controller = DeploymentController(
            self.output / "deployments",
            None,
            lock_path=local_path(loaded.root, plan.controller_lock_path),
            stack_name="enterprise-analytics-stream-" + change.model_key,
            template_name=template.name,
            expected_execution_role=EXECUTION_ROLE,
            baseline_validator=baseline,
            read_client=lambda deadline: pool.view(deadline, "restore-" + change.model_key).client(
                "cloudformation"
            ),
            limits=DeploymentLimits(
                deployment_seconds=900,
                settle_seconds=120,
                verification_seconds=120,
                cleanup_seconds=5,
            ),
        )
        proof = controller.deploy(
            str(template.parent),
            loaded.baseline_releases.artifact_version_id,
            "restore-" + change.model_key,
            lambda deadline: self._proof(
                old, loaded.baseline_releases.artifact_version_id, deadline, original=True
            ),
            template_sha256=template_pin,
        )
        write_evidence(self.output / f"restore-{change.model_key}.verified.json", proof)
        return proof

    def cleanup_smoke(self) -> dict[str, Any]:
        from enterprise_analytics_agent.adapters.model_stream_cli import _cleanup

        path = self.output / "legacy-cleanup.json"
        if _cleanup(self.loaded.review, self.approval, path) != 0:
            raise DeploymentError("The protected legacy cleanup smoke failed")
        return dict(json.loads(path.read_bytes()))

    def restore_operation(self, operation: Path) -> dict[str, Any]:
        """Resume only a retained claim; no upload, evaluation or new campaign."""
        import boto3

        loaded, plan = self.loaded, self.loaded.plan
        verify_approval(loaded.review, self.approval, now=datetime.now(UTC))
        if (
            not isinstance(self.approval, dict)
            or self.approval.get("preparation_sha256") != plan.sha256
        ):
            raise DeploymentError("Restoration approval differs from the exact preparation")
        claim = (
            loaded.root
            / "artifacts/bedrock-streaming/model-cache-claims"
            / (loaded.review.campaign_id + ".json")
        )
        retained = json.loads(claim.read_bytes())
        if (
            retained.get("review_sha256") != loaded.review.sha256
            or retained.get("preparation_sha256") != plan.sha256
            or retained.get("output") != str(operation)
        ):
            raise DeploymentError("Retained operation claim differs; no restoration permitted")
        if (operation / "protected-cleanup.json").exists():
            raise DeploymentError("Protected cleanup already completed; do not repeat the campaign")
        self.original_operation = operation
        attempted = [
            change
            for change in plan.changes
            if (operation / f"deploy-{change.model_key}.intent.json").is_file()
        ]
        if not attempted:
            return {"status": "no-target-mutation-recorded", "preserve_claim": True}
        version_record = json.loads((operation / "candidate-version.json").read_bytes())
        self.uploaded_version = version_record["version_id"]
        if (
            version_record.get("artifact_sha256") != loaded.review.artifact_sha256
            or not isinstance(self.uploaded_version, str)
            or not self.uploaded_version
            or self.uploaded_version == "null"
        ):
            raise DeploymentError("Retained candidate version evidence is invalid")
        for change in attempted:
            intent = json.loads((operation / f"deploy-{change.model_key}.intent.json").read_bytes())
            if intent.get("artifact_version_id") != self.uploaded_version:
                raise DeploymentError(
                    "Retained mutation intent differs from the actual upload version"
                )
        self.session = boto3.Session(profile_name="analytics-dev", region_name=REGION)
        self.pool = ReadPool(self.session, self.output / "restoration-reads.jsonl")
        verify_developer_identity(
            self.reads("restoration-identity").client("sts").get_caller_identity()
        )
        restored = []
        errors = []
        with self.lease():
            if not self.safe_to_restore(attempted):
                raise DeploymentError("Retained deployment remains unresolved; restoration stopped")
            for change in reversed(attempted):
                try:
                    restored.append(self.restore(change))
                except BaseException as exc:
                    errors.append(
                        {
                            "model_key": change.model_key,
                            "error": error_record(exc, "restore-target"),
                        }
                    )
        if errors:
            write_evidence(self.output / "restoration-target-errors.json", errors)
            write_evidence(
                self.output / "restoration.outcome.json",
                {
                    "status": "restoration-required",
                    "restored": restored,
                    "preserve_claim": True,
                    "protected_cleanup_sent": False,
                },
            )
            raise DeploymentError("Some targets remain unrestored; inspect retained errors")
        smoke = self.cleanup_smoke()
        outcome = {"status": "restored", "restored": restored, "protected_cleanup": smoke}
        write_evidence(self.output / "restoration.outcome.json", outcome)
        return outcome

    def collect_failure(self, attempted: list[TargetChange]) -> None:
        if self.session is None:
            return
        evidence: dict[str, Any] = {
            "at": datetime.now(UTC),
            "stacks": {},
            "cloudtrail": [],
            "bounded_not_exhaustive": True,
        }
        cfn = self.session.client("cloudformation", config=SDK_CONFIG)
        for change in attempted:
            try:
                evidence["stacks"][change.model_key] = cfn.describe_stack_events(
                    StackName=self.created_ids.get(change.model_key)
                    or change.baseline_stack_id
                    or "enterprise-analytics-stream-" + change.model_key
                )
            except Exception as exc:
                evidence["stacks"][change.model_key] = error_record(exc, "failure-stack-events")
        trail = self.session.client("cloudtrail", config=SDK_CONFIG)
        deadline = time.monotonic() + 120
        for source in (
            "bedrock-agentcore.amazonaws.com",
            "bedrock.amazonaws.com",
            "iam.amazonaws.com",
            "logs.amazonaws.com",
            "sts.amazonaws.com",
        ):
            token = None
            for _ in range(5):
                if time.monotonic() >= deadline:
                    break
                arguments: dict[str, Any] = {
                    "LookupAttributes": [{"AttributeKey": "EventSource", "AttributeValue": source}],
                    "StartTime": self.started_at,
                    "EndTime": datetime.now(UTC),
                    "MaxResults": 50,
                }
                if token:
                    arguments["NextToken"] = token
                try:
                    time.sleep(min(0.6, max(0, deadline - time.monotonic())))
                    response = trail.lookup_events(**arguments)
                    for record in response.get("Events", []):
                        event = json.loads(record["CloudTrailEvent"])
                        if "enterprise-analytics-stream" in json.dumps(
                            event
                        ) or "enterprise_analytics_stream" in json.dumps(event):
                            evidence["cloudtrail"].append(event)
                    token = response.get("NextToken")
                    if not token:
                        break
                except Exception as exc:
                    evidence["cloudtrail"].append(error_record(exc, "failure-cloudtrail"))
                    break
        write_evidence(self.output / "failure-aws-evidence.json", evidence)

    def evaluate(self, proofs: list[dict[str, Any]]) -> dict[str, Any]:
        loaded = self.loaded
        assert loaded.validation is not None
        verify_case_allocation(
            loaded.validation, {target.model_key for target in loaded.review.targets}
        )
        releases = StreamingReleases.model_validate_json(
            (self.output / "releases.bound.json").read_bytes()
        )
        campaign = ValidationCampaign(
            loaded.root,
            campaign_id=loaded.review.campaign_id,
            review_sha256=loaded.review.sha256,
            plan_path=local_path(loaded.root, loaded.plan.validation_plan_path),
            plan_sha256=loaded.validation.sha256,
            ordinary_limit=38,
        )
        cache = MetricResultCache(loaded.review.targets[0].metric_cache or MetricCacheSettings())
        sessions = (
            RuntimeSessionManager(loaded.review.runtime_session_reuse)
            if loaded.review.runtime_session_reuse
            else None
        )
        backends = []
        for target in loaded.review.targets:
            backend = StreamingQuestions(
                loaded.root,
                loaded.review,
                releases,
                self.approval,
                target.model_key,
                local_path(loaded.root, loaded.plan.canonical_directory),
                model_testing=True,
                metric_cache=cache,
                runtime_sessions=sessions,
                validation_campaign=campaign,
            )
            model = get_model(target.model_key)
            backends.append(
                AgentModel(
                    model.key, model.label, model.model_id, local_agent=backend, live=backend
                )
            )
        with TemporaryDirectory(prefix="model-cache-ui-") as directory:
            app = ValidationWorkbench(
                Path(directory), model_backends=tuple(backends), metric_cache=cache
            )
            server = make_server(app, loaded.plan.ui_port)
            # HTTP readers may be stalled or disconnected. Their lifetime must
            # not prevent bounded cleanup; the separate question worker remains
            # non-daemon and retains its own lock through durable SDK accounting.
            server.daemon_threads = True
            server.block_on_close = False
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            write_evidence(
                self.output / "ui-listening.json",
                {
                    "url": f"http://127.0.0.1:{loaded.plan.ui_port}/?mode=live",
                    "review_sha256": loaded.review.sha256,
                    "plan_sha256": loaded.validation.sha256,
                },
            )
            print(
                json.dumps(
                    {
                        "validation_ui": f"http://127.0.0.1:{loaded.plan.ui_port}/?mode=live",
                        "browser_evidence_directory": str(self.output / "browser"),
                        "ordinary_cases": 38,
                    }
                ),
                flush=True,
            )
            deadline = time.monotonic() + loaded.plan.evaluation_seconds
            primary: BaseException | None = None
            try:
                while time.monotonic() < deadline:
                    outcome = self._validation_outcome(campaign)
                    if outcome is not None:
                        return outcome
                    time.sleep(0.5)
                raise DeploymentError(
                    "Reviewed browser validation did not finish within its budget"
                )
            except BaseException as exc:
                primary = exc
                raise
            finally:
                app.stop_dispatch()
                server.shutdown()
                thread.join(timeout=5)
                server.server_close()
                # Disconnecting HTTP/SSE does not release the backend's execution
                # lock. Finish its durable accounting before attempting rollback.
                if not drain_backend(app):
                    try:
                        write_evidence(
                            self.output / "ui-worker-unresolved.json",
                            {
                                "backend_accounting_complete": False,
                                "restoration_must_wait": True,
                                "preserve_claim": True,
                            },
                        )
                    except Exception:
                        pass
                    if primary is None:
                        raise DeploymentError(
                            "The UI backend remains active; restoration must wait"
                        )

    def _validation_outcome(self, campaign: ValidationCampaign) -> dict[str, Any] | None:
        assert self.loaded.validation is not None
        resolved: dict[str, dict[str, Any]] = {}
        for case in self.loaded.validation.cases:
            path = campaign.directory / f"{case.case_id}.result.json"
            if path.is_file():
                receipt = campaign._receipt(case.case_id)
                browser_path = self.output / "browser" / f"{case.case_id}.browser.json"
                if not browser_path.is_file():
                    return None
                browser = json.loads(browser_path.read_bytes())
                if (
                    browser.get("case_id") != case.case_id
                    or browser.get("request_id") != receipt.get("request_id")
                    or browser.get("review_sha256") != self.loaded.review.sha256
                    or browser.get("plan_sha256") != self.loaded.validation.sha256
                ):
                    raise DeploymentError(
                        "Browser proof scope/request differs from the judged UI case"
                    )
                passed = receipt.get("passed") is True and all(
                    browser.get(key) is True
                    for key in ("model_selected", "provider_stream_readable", "composer_cleared")
                )
                resolved[case.case_id] = {"passed": passed, "receipt": receipt, "browser": browser}
                if case.phase == "cache" and not passed:
                    raise DeploymentError("A required real-UI cache validation gate failed")
            elif any(key in resolved and not resolved[key]["passed"] for key in case.depends_on):
                resolved[case.case_id] = {"passed": False, "skipped_failed_dependency": True}
            else:
                return None
        verify_case_allocation(
            self.loaded.validation, {target.model_key for target in self.loaded.review.targets}
        )
        models = []
        for target in self.loaded.review.targets:
            own = [
                case
                for case in self.loaded.validation.cases
                if case.model_key == target.model_key and case.phase != "cache"
            ]
            passed = len(own) == 3 and all(resolved[case.case_id]["passed"] for case in own)
            path = campaign.directory.parent / "acceptance" / f"{target.model_key}.json"
            if not path.exists():
                write_evidence(
                    path,
                    {
                        "review_sha256": self.loaded.review.sha256,
                        "model_key": target.model_key,
                        "passed": passed,
                        "cases": ["Q18", "all-five-regionals"],
                        "local_browser_passed": passed,
                    },
                )
            models.append(
                {
                    "model_key": target.model_key,
                    "aws": all(resolved[c.case_id]["passed"] for c in own if c.mode == "live"),
                    "local": all(
                        resolved[c.case_id]["passed"] for c in own if c.mode == "local_agent"
                    ),
                    "enabled": passed,
                }
            )
        cache_cases = [case for case in self.loaded.validation.cases if case.phase == "cache"]
        if len(cache_cases) != 8 or not all(resolved[c.case_id]["passed"] for c in cache_cases):
            raise DeploymentError("The eight cache validation gates are incomplete")
        if not any(model["enabled"] for model in models):
            raise DeploymentError("No model passed the complete Local/AWS acceptance gates")
        final = []
        releases = StreamingReleases.model_validate_json(
            (self.output / "releases.bound.json").read_bytes()
        )
        reads = self.reads("final-candidate-proof", 600)
        for target in self.loaded.review.targets:
            release = next(r for r in releases.models if r.model_key == target.model_key)
            final.append(verify_target(reads, self.loaded.review, releases, target, release))
        result = {
            "status": "accepted" if all(m["enabled"] for m in models) else "partially_accepted",
            "models": models,
            "cache_gates_passed": 8,
            "cases": resolved,
            "final_proofs": final,
            "budget": StreamingLedger(self.loaded.root, self.loaded.review).summary(),
        }
        write_evidence(self.output / "acceptance.summary.json", result)
        return result


def main(
    argv: list[str] | None = None,
    *,
    root: Path = ROOT,
    factory: Callable[..., LiveBoundaries] = LiveBoundaries,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify-offline")
    check = commands.add_parser("preflight")
    check.add_argument("--read-only-aws", action="store_true")
    check.add_argument("--output", type=Path, required=True)
    execute = commands.add_parser("execute")
    execute.add_argument("--execute-approved", action="store_true")
    execute.add_argument("--approval", type=Path, required=True)
    execute.add_argument("--output", type=Path, required=True)
    restore = commands.add_parser("restore")
    restore.add_argument("--execute-approved", action="store_true")
    restore.add_argument("--approval", type=Path, required=True)
    restore.add_argument("--operation", type=Path, required=True)
    restore.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        loaded = load_plan(root, args.plan, restoring=args.command == "restore")
        if args.command == "verify-offline":
            print(
                json.dumps(
                    {
                        "passed": True,
                        "preparation_sha256": loaded.plan.sha256,
                        "review_sha256": loaded.review.sha256,
                        "aws_calls": 0,
                        "budget": StreamingLedger(root, loaded.review).summary(),
                    }
                )
            )
            return 0
        if args.command == "preflight" and not args.read_only_aws:
            raise ValueError("Explicit read-only AWS preflight gate is required")
        if args.command in {"execute", "restore"} and not args.execute_approved:
            raise ValueError("Explicit approved-execution gate is required")
        output = args.output.absolute()
        if (
            output.resolve() != output
            or not output.is_relative_to(root.resolve())
            or output.exists()
        ):
            raise ValueError("Use a new unaliased operation directory inside this checkout")
        approval = (
            json.loads(args.approval.read_bytes())
            if args.command in {"execute", "restore"}
            else None
        )
        if args.command in {"execute", "restore"}:
            verify_approval(loaded.review, approval, now=datetime.now(UTC))
            if (
                not isinstance(approval, dict)
                or approval.get("preparation_sha256") != loaded.plan.sha256
            ):
                raise ValueError("Approval does not bind this exact deployment preparation")
        boundaries = factory(loaded, output, approval)
        if args.command == "preflight":
            output.mkdir(parents=True)
            with boundaries.lease():
                write_evidence(output / "preflight.json", boundaries.preflight())
        elif args.command == "restore":
            operation = args.operation.absolute()
            if (
                operation.resolve() != operation
                or not operation.is_relative_to(root.resolve())
                or not operation.is_dir()
            ):
                raise ValueError("Use the retained unaliased operation directory")
            output.mkdir(parents=True)
            boundaries.restore_operation(operation)
        else:
            claim = (
                root
                / "artifacts/bedrock-streaming/model-cache-claims"
                / (loaded.review.campaign_id + ".json")
            )
            ModelCacheWorkflow(
                loaded.review,
                loaded.plan.sha256,
                loaded.plan.changes,
                output,
                claim,
                approval,
                boundaries,
            ).run()
        print(json.dumps({"passed": True, "operation": args.command, "output": str(output)}))
        return 0
    except BaseException as exc:
        print(
            json.dumps({"passed": False, "error": error_record(exc, "model-cache-cli")}),
            file=sys.stderr,
        )
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


if __name__ == "__main__":
    raise SystemExit(main())
