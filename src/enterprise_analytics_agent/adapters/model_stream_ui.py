"""Opt-in Bedrock-only UI transport; no client is constructed during status/replay."""

import base64
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
from botocore.config import Config

from enterprise_analytics_agent.adapters.bedrock_agent import (
    BedrockAgentConfig,
    BedrockAnalyticsAgent,
    _render,
)
from enterprise_analytics_agent.adapters.bedrock_mantle import BedrockMantleClient
from enterprise_analytics_agent.adapters.bedrock_model_catalog import get_model
from enterprise_analytics_agent.adapters.bedrock_runtime_chat import BedrockRuntimeChatClient
from enterprise_analytics_agent.adapters.bedrock_word_stream import CanonicalWordGate
from enterprise_analytics_agent.adapters.duckdb import DuckDBSemanticAdapter
from enterprise_analytics_agent.adapters.operator_reads import ReadPool
from enterprise_analytics_agent.adapters.streaming_agent import StreamingAnalyticsAgent
from enterprise_analytics_agent.adapters.streaming_diagnostics import report_aws_failure
from enterprise_analytics_agent.adapters.ui_live import runtime_lease
from enterprise_analytics_agent.adapters.ui_release import verify_publication
from enterprise_analytics_agent.agent.contracts import AgentRequest, AgentResponse
from enterprise_analytics_agent.agent.presentation import readable_answer
from enterprise_analytics_agent.metric_cache import MetricResultCache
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
    RuntimeSessionBinding,
    RuntimeSessionChoice,
    RuntimeSessionManager,
)
from enterprise_analytics_agent.ui.shared import SharedReview
from enterprise_analytics_agent.ui.streaming_health import (
    TRANSPORT_ERRORS,
    acceptance_failure_message,
)
from enterprise_analytics_agent.ui.validation_campaign import ValidationCampaign
from enterprise_analytics_agent.ui.workbench_repair import (
    OperatorRepair,
    verify_operator_repair,
    verify_retained_attempts,
)

CODE_BUCKET = "enterprise-analytics-dev-453711491609-us-west-2-agent-code"
READ_CONFIG = Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 1})
# Invocations may cold-start before the first SSE heartbeat. Keep configuration
# reads short but allow the hosted 90s + 180s response window for invocation reads.
# https://docs.aws.amazon.com/botocore/latest/reference/config.html
INVOKE_CONFIG = Config(connect_timeout=5, read_timeout=300, retries={"total_max_attempts": 1})
CALLER = (
    "arn:aws:iam::453711491609:role/aws-reserved/sso.amazonaws.com/us-west-2/"
    "AWSReservedSSO_PowerUserAccess_95483085e85e3a9b"
)


def verify_developer_identity(identity: dict[str, Any]) -> None:
    role_name = CALLER.rsplit("/", 1)[1]
    caller = identity.get("Arn", "")
    if (
        identity.get("Account") != "453711491609"
        or not isinstance(caller, str)
        or not re.fullmatch(
            rf"arn:aws:sts::453711491609:assumed-role/{re.escape(role_name)}/[^/]+", caller
        )
    ):
        raise UiError("The selected AWS account/caller differs from the approved developer role.")


def source_digest(root: Path) -> str:
    inventory = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((root / "src").rglob("*"))
        if path.is_file() and path.suffix in {".py", ".js", ".css", ".html"}
    }
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def verify_local_inputs(
    root: Path, review: StreamingReview, canonical: Path, repair: OperatorRepair | None = None
) -> None:
    if repair is not None:
        verify_operator_repair(root, review, repair)
    elif source_digest(root) != review.source_sha256:
        raise UiError("Local streaming source differs from the reviewed package source.")
    archive = root / review.artifact_path
    data = archive.read_bytes()
    if (
        len(data) != review.artifact_bytes
        or hashlib.sha256(data).hexdigest() != review.artifact_sha256
    ):
        raise UiError(
            "The new streaming archive checksum/size differs; do not reuse old artifacts."
        )
    # The legacy publication verifier is data-specific; it does not authorize or
    # invoke its old Nova model. Its immutable canonical inputs are shared here.
    from enterprise_analytics_agent.adapters.retail_provenance import verify_local

    verify_local(canonical)
    manifest_hash = hashlib.sha256((canonical / "manifest.json").read_bytes()).hexdigest()
    if manifest_hash != review.canonical_manifest_sha256:
        raise UiError("The verified canonical manifest differs from the streaming review.")
    # verify_local checks the exact retained provenance inventory and source bytes;
    # the frozen manifest pin is also bound by this review schema.


def _resolve(value: Any, resources: dict[str, Any], runtime_arn: str, version: str) -> Any:
    if isinstance(value, list):
        return [_resolve(item, resources, runtime_arn, version) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"Fn::Join"}:
        separator, parts = value["Fn::Join"]
        return separator.join(
            str(_resolve(part, resources, runtime_arn, version)) for part in parts
        )
    if set(value) == {"Ref"} and value["Ref"] == "ArtifactVersionId":
        return version
    if set(value) == {"Fn::GetAtt"}:
        name, attribute = value["Fn::GetAtt"]
        resource = resources[name]
        if resource["Type"] == "AWS::BedrockAgentCore::Runtime" and attribute == "AgentRuntimeArn":
            return runtime_arn
        if resource["Type"] == "AWS::IAM::Role" and attribute == "Arn":
            return "arn:aws:iam::453711491609:role/" + resource["Properties"]["RoleName"]
        raise UiError("Unsupported reviewed CloudFormation reference.")
    if any(str(key).startswith("Fn::") or key == "Ref" for key in value):
        raise UiError("Unresolved reviewed CloudFormation value.")
    return {key: _resolve(item, resources, runtime_arn, version) for key, item in value.items()}


def verify_target(
    session: Any,
    review: StreamingReview,
    release_set: StreamingReleases,
    target: StreamTarget,
    release: StreamRelease,
) -> dict[str, object]:
    """Fresh read-only proof of exact code/configuration/template/policies, not READY alone."""
    release_set.validate_review(review)
    if target not in review.targets or release not in release_set.models:
        raise UiError("The requested target/release is outside the reviewed deployment.")
    control = session.client("bedrock-agentcore-control", config=READ_CONFIG)
    runtime_id = release.runtime_arn.rsplit("/", 1)[1]
    runtime = control.get_agent_runtime(agentRuntimeId=runtime_id)
    endpoint = control.get_agent_runtime_endpoint(agentRuntimeId=runtime_id, endpointName="DEFAULT")
    if (
        runtime.get("agentRuntimeArn") != release.runtime_arn
        or runtime.get("agentRuntimeName") != target.runtime_name
        or runtime.get("status") != "READY"
        or endpoint.get("status") != "READY"
        or runtime.get("agentRuntimeVersion") != release.runtime_version
        or endpoint.get("liveVersion") != release.runtime_version
        or endpoint.get("targetVersion", release.runtime_version) != release.runtime_version
        or endpoint.get("agentRuntimeEndpointArn")
        != release.runtime_arn + "/runtime-endpoint/DEFAULT"
    ):
        raise UiError("Streaming Runtime/DEFAULT identity, readiness or version differs.")
    if runtime.get("environmentVariables") != target.environment_variables():
        raise UiError("The streaming runtime's fixed trusted settings differ.")
    artifact = runtime["agentRuntimeArtifact"]["codeConfiguration"]
    if artifact != {
        "runtime": "PYTHON_3_12",
        "entryPoint": ["runtime_entry.py"],
        "code": {
            "s3": {
                "bucket": CODE_BUCKET,
                "prefix": review.artifact_key,
                "versionId": release_set.artifact_version_id,
            }
        },
    }:
        raise UiError("The streaming runtime uses different code or a different S3 version.")
    cfn = session.client("cloudformation", config=READ_CONFIG)
    stack_name = "enterprise-analytics-stream-" + target.model_key
    stacks = cfn.describe_stacks(StackName=stack_name)["Stacks"]
    if len(stacks) != 1 or stacks[0]["StackStatus"] not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
        raise UiError("The reviewed streaming stack is not stable.")
    template = cfn.get_template(StackName=stack_name, TemplateStage="Original")["TemplateBody"]
    if isinstance(template, str):
        template = json.loads(template)
    digest = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()
    if digest != release.template_sha256:
        raise UiError("The actual streaming stack template differs from the reviewed release.")
    expected_parameters = {}
    for key, parameter in template.get("Parameters", {}).items():
        if key == "ArtifactVersionId":
            expected_parameters[key] = release_set.artifact_version_id
        elif "Default" in parameter:
            expected_parameters[key] = str(parameter["Default"])
        else:
            raise UiError("The reviewed template has an unbound deployment parameter.")
    actual_parameters = {
        item["ParameterKey"]: item["ParameterValue"] for item in stacks[0].get("Parameters", [])
    }
    if actual_parameters != expected_parameters:
        raise UiError("Actual CloudFormation parameters differ from the reviewed deployment.")
    resources = template["Resources"]
    properties = next(
        item["Properties"]
        for item in resources.values()
        if item["Type"] == "AWS::BedrockAgentCore::Runtime"
    )
    wanted = _resolve(properties, resources, release.runtime_arn, release_set.artifact_version_id)
    for actual, expected in (
        ("roleArn", "RoleArn"),
        ("platformVersion", "PlatformVersion"),
        ("environmentVariables", "EnvironmentVariables"),
    ):
        if runtime.get(actual) != wanted[expected]:
            raise UiError("The actual streaming runtime differs from its reviewed template.")
    if runtime.get("networkConfiguration") != {
        "networkMode": wanted["NetworkConfiguration"]["NetworkMode"]
    }:
        raise UiError("Streaming runtime networking differs from the reviewed template.")
    if runtime.get("protocolConfiguration") != {"serverProtocol": wanted["ProtocolConfiguration"]}:
        raise UiError("Streaming runtime protocol differs from the reviewed template.")
    life = wanted["LifecycleConfiguration"]
    if runtime.get("lifecycleConfiguration") != {
        "idleRuntimeSessionTimeout": life["IdleRuntimeSessionTimeout"],
        "maxLifetime": life["MaxLifetime"],
    }:
        raise UiError("Streaming runtime lifecycle differs from the reviewed template.")
    reuse = review.runtime_session_reuse
    if reuse is not None and (
        reuse.idle_seconds >= life["IdleRuntimeSessionTimeout"]
        or reuse.max_lifetime_seconds >= life["MaxLifetime"]
    ):
        raise UiError("Reviewed session reuse exceeds the verified Runtime lifecycle limits.")
    policies = [
        resource
        for resource in resources.values()
        if resource["Type"] == "AWS::BedrockAgentCore::ResourcePolicy"
    ]
    if len(policies) != 2:
        raise UiError("The reviewed runtime must prove both Runtime and DEFAULT resource policies.")
    seen_policy_arns = set()
    for resource in policies:
        if resource["Type"] != "AWS::BedrockAgentCore::ResourcePolicy":
            continue
        policy = _resolve(
            resource["Properties"], resources, release.runtime_arn, release_set.artifact_version_id
        )
        seen_policy_arns.add(policy["ResourceArn"])
        expected = (
            json.loads(policy["Policy"]) if isinstance(policy["Policy"], str) else policy["Policy"]
        )
        actual = control.get_resource_policy(resourceArn=policy["ResourceArn"])["policy"]
        actual = json.loads(actual) if isinstance(actual, str) else actual
        if actual != expected:
            raise UiError("A streaming Runtime/DEFAULT resource policy differs.")
    if seen_policy_arns != {release.runtime_arn, release.runtime_arn + "/runtime-endpoint/DEFAULT"}:
        raise UiError("Both exact streaming resource-policy identities are required.")
    head = session.client("s3", config=READ_CONFIG).head_object(
        Bucket=CODE_BUCKET,
        Key=review.artifact_key,
        VersionId=release_set.artifact_version_id,
        ChecksumMode="ENABLED",
        ExpectedBucketOwner=review.account,
    )
    if (
        head.get("VersionId") != release_set.artifact_version_id
        or head.get("ContentLength") != review.artifact_bytes
        or head.get("ChecksumSHA256")
        != base64.b64encode(bytes.fromhex(review.artifact_sha256)).decode()
    ):
        raise UiError("The version-pinned streaming S3 object checksum or size differs.")
    logs = session.client("logs", config=READ_CONFIG)
    group = f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT"
    found = logs.describe_log_groups(logGroupNamePrefix=group)["logGroups"]
    if not any(
        item["logGroupName"] == group and item.get("retentionInDays") == 7 for item in found
    ):
        raise UiError("The streaming runtime does not have verified seven-day log retention.")
    return {
        "observed_at": datetime.now(UTC).isoformat(),
        "model_key": target.model_key,
        "runtime_version": release.runtime_version,
        "template_sha256": digest,
    }


def _sse(body: Any, *, maximum_bytes: int = 16 * 1024 * 1024) -> Iterator[dict[str, Any]]:
    data: list[str] = []
    size = 0
    # StreamingBody.read(large_amount) may wait to fill that amount. A one-byte
    # chunk lets iter_lines yield each SSE frame promptly, rather than buffering
    # several words/heartbeats behind an arbitrary kilobyte boundary.
    for raw in body.iter_lines(chunk_size=1):
        size += len(raw) + 1
        if size > maximum_bytes or len(raw) > 1048576:
            raise UiError("The Runtime stream exceeded its reviewed size bound.")
        line = raw.decode("utf-8", errors="strict")
        if not line:
            if data:
                value = json.loads("\n".join(data))
                if not isinstance(value, dict):
                    raise UiError("The Runtime stream contained an invalid event.")
                yield value
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not (line.startswith(":") or line.startswith("event:") or line.startswith("id:")):
            raise UiError("The Runtime stream used an unsupported event field.")
    if data:
        raise UiError("The Runtime stream ended inside an event.")


def read_runtime_stream(
    body: Any,
    target: StreamTarget,
    emit: Callable[[dict[str, object]], None],
) -> UiResult:
    verified: AgentResponse | None = None
    gate: CanonicalWordGate | None = None
    final: UiResult | None = None
    display_answer: str | None = None
    primary: BaseException | None = None

    def checked(value: object) -> AgentResponse:
        response = AgentResponse.model_validate(value)
        if (
            response.status == "answer"
            and response.results
            and response.answer != _render(list(response.results))
        ):
            raise UiError("The numeric answer differs from validated metric results.")
        return response

    try:
        for event in _sse(body):
            if final is not None:
                raise UiError("The Runtime emitted data after its final result.")
            kind = event.get("type")
            if kind == "verified" and verified is None:
                verified = checked(event["response"])
                if "display_answer" in event:
                    if event["display_answer"] != readable_answer(verified):
                        raise UiError("The readable answer differs from verified semantic results.")
                    display_answer = readable_answer(verified)
                if (
                    verified.diagnostics.model_id != target.settings.model_id
                    or verified.dataset_version != "retail-v1"
                ):
                    raise UiError("The verified Runtime answer has a different model/dataset.")
                gate = CanonicalWordGate(
                    display_answer if display_answer is not None else verified.answer,
                    lambda text: emit(
                        {
                            "type": "answer_delta",
                            "text": text,
                            "source": "bedrock",
                            "validated": True,
                        }
                    ),
                )
            elif (
                kind == "answer_delta"
                and gate is not None
                and event.get("validated") is True
                and event.get("source") == "bedrock"
            ):
                if not isinstance(event.get("text"), str):
                    raise UiError("The Runtime word event is invalid.")
                gate.feed(event["text"])
            elif kind == "result":
                response = checked(event["response"])
                if (
                    response.diagnostics.model_id != target.settings.model_id
                    or response.dataset_version != "retail-v1"
                ):
                    raise UiError("The Runtime result has a different model/dataset.")
                if verified is None:
                    if response.status != "error":
                        raise UiError("The Runtime omitted its verified answer prelude.")
                elif any(
                    getattr(response, field) != getattr(verified, field)
                    for field in (
                        "answer",
                        "results",
                        "dataset_version",
                        "metric_versions",
                        "status",
                        "error_code",
                    )
                ):
                    raise UiError("The Runtime changed its verified answer after streaming.")
                status = event.get("presentation_status")
                if event.get("display_answer") != display_answer:
                    raise UiError("The Runtime changed its readable answer after streaming.")
                if status == "streamed":
                    if gate is None:
                        raise UiError("The Runtime omitted verified word-stream evidence.")
                    gate.finish()
                final = UiResult(
                    mode="live",
                    response=response,
                    presentation_status=status,
                    display_answer=display_answer,
                    metadata=[{"streaming_model_calls": event.get("model_calls", [])}],
                    unreported_diagnostics=("input_tokens", "output_tokens")
                    if any(
                        call.get("usage_complete") is False or call.get("event") == "failed"
                        for call in event.get("model_calls", [])
                    )
                    else (),
                )
            else:
                raise UiError("The Runtime stream contains an unexpected or unverified event.")
        if final is None:
            raise UiError("The Runtime stream ended without a validated final result.")
        return final
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            body.close()
        except BaseException:
            if primary is None:
                raise


class StreamingQuestions:
    def __init__(
        self,
        root: Path,
        review: StreamingReview,
        releases: StreamingReleases,
        approval: object,
        model_key: str,
        canonical: Path,
        *,
        operator: bool = False,
        model_testing: bool = False,
        operator_repair: OperatorRepair | None = None,
        metric_cache: MetricResultCache | None = None,
        runtime_sessions: RuntimeSessionManager | None = None,
        validation_campaign: ValidationCampaign | None = None,
    ) -> None:
        if model_testing and review.schema_version != "bedrock-model-workbench-v1":
            raise UiError(
                "Model testing requires a new workbench review; historical campaigns stay closed."
            )
        verify_approval(review, approval, now=datetime.now(UTC))
        releases.validate_review(review)
        if operator_repair is not None:
            verify_local_inputs(root, review, canonical, operator_repair)
        else:
            verify_local_inputs(root, review, canonical)
        self.root, self.review, self.releases, self.approval = (
            root.resolve(),
            review,
            releases,
            approval,
        )
        if model_key not in {target.model_key for target in review.targets}:
            raise UiError("The selected model is not included in this streaming review.")
        self.target = next(target for target in review.targets if target.model_key == model_key)
        self.release = next(
            release for release in releases.models if release.model_key == model_key
        )
        self.canonical = canonical
        self.operator = operator
        self.model_testing = model_testing
        self.operator_repair = operator_repair
        self.metric_cache = metric_cache
        self.validation_campaign = validation_campaign
        if review.validation_plan_sha256 is not None:
            if (
                validation_campaign is None
                or validation_campaign.review_sha256 != review.sha256
                or validation_campaign.plan_sha256 != review.validation_plan_sha256
                or {case.model_key for case in validation_campaign.plan.cases}
                - {target.model_key for target in review.targets}
                or metric_cache is None
                or metric_cache.settings != self.target.metric_cache
            ):
                raise UiError("The fixed validation plan/cache configuration differs from review")
        elif validation_campaign is not None:
            raise UiError("A validation campaign must be explicitly bound by the new review")
        if (
            runtime_sessions is not None
            and runtime_sessions.settings != review.runtime_session_reuse
        ):
            raise UiError("Runtime session reuse differs from the reviewed configuration.")
        self.runtime_sessions = runtime_sessions or (
            RuntimeSessionManager(review.runtime_session_reuse)
            if review.runtime_session_reuse is not None
            else None
        )
        self.ledger = StreamingLedger(root, review, recover_requests=operator_repair is not None)
        if operator_repair is not None:
            verify_retained_attempts(self.ledger, operator_repair)

    def _verify_inputs(self) -> None:
        if self.operator_repair is not None:
            verify_local_inputs(self.root, self.review, self.canonical, self.operator_repair)
            verify_retained_attempts(self.ledger, self.operator_repair)
        else:
            verify_local_inputs(self.root, self.review, self.canonical)

    def _accepted(self) -> bool:
        independent = self.review.schema_version == "bedrock-model-workbench-v1"
        path = (
            self.ledger.directory / "acceptance" / f"{self.target.model_key}.json"
            if independent
            else self.ledger.directory / "accepted.json"
        )
        if not path.is_file() or path.resolve() != path:
            return False
        try:
            value = json.loads(path.read_bytes())
        except (ValueError, OSError):
            return False
        if not isinstance(value, dict):
            return False
        if independent:
            return (
                value.get("review_sha256") == self.review.sha256
                and value.get("model_key") == self.target.model_key
                and value.get("passed") is True
                and value.get("cases") == ["Q18", "all-five-regionals"]
            )
        return bool(
            value.get("review_sha256") == self.review.sha256
            and value.get("passed") is True
            and isinstance(value.get("models"), list)
            and all(isinstance(key, str) for key in value["models"])
            and set(value["models"]) == {target.model_key for target in self.review.targets}
            and self.target.model_key in value["models"]
        )

    def public_state(self, mode: str) -> dict[str, object]:
        state = self.ledger.summary()
        model = get_model(self.target.model_key)
        accepted = self._accepted()
        blocked = state.get("blocked_models", [])
        model_blocked = isinstance(blocked, list) and self.target.model_key in blocked
        model_blocked = model_blocked or self._failed_acceptance()
        source_error = ""
        try:
            self._verify_inputs()
        except (UiError, OSError, ValueError):
            source_error = "Local streaming source or data differs from the approved release."
        failures = state.get("request_failures", [])
        own = (
            [item for item in failures if item["model_key"] == self.target.model_key]
            if isinstance(failures, list)
            else []
        )
        waiting = max((item["wait_seconds"] for item in own), default=0)
        label, notice = "", ""
        acceptance_error = ""
        if source_error:
            label = "Configuration changed"
        elif state["blocked"]:
            label = "Allowance unavailable"
        elif self._failed_acceptance():
            label, acceptance_error = acceptance_failure_message(
                self.root, self.review.sha256, self.target.model_key
            )
        elif waiting:
            label = "Waiting after connection failure"
        elif model_blocked:
            label = "Request failed — inspect details"
        elif not accepted and not self.model_testing:
            label = "Not yet tested"
        elif own:
            notice = (
                "A previous question failed; this model passed acceptance. "
                "A new submission is a separate billable attempt. "
                "Nothing was retried automatically."
            )
        validation_question = (
            self.validation_campaign.next_question(self.target.model_key, mode)
            if self.validation_campaign is not None
            else None
        )
        validation_done = self.validation_campaign is not None and validation_question is None
        return {
            "enabled": not validation_done
            and not state["blocked"]
            and not model_blocked
            and (accepted or self.model_testing)
            and not source_error,
            "error": (
                "Reviewed validation is complete; no manual allowance is authorized."
                if validation_done
                else ""
            )
            or source_error
            or acceptance_error
            or (
                f"The previous response was interrupted. Wait {waiting}s before a new question; "
                "the AWS request may have completed. Its attempt remains counted."
                if waiting
                else ""
            )
            or (
                "This model failed its last attempt. Inspect its diagnostics; "
                "other models can still be tested."
                if model_blocked
                else ""
            )
            or (
                "The model needs its reviewed deployed acceptance gates."
                if not accepted and not self.model_testing
                else ""
            ),
            "acceptance_status": "accepted"
            if accepted
            else "testing"
            if self.model_testing
            else "unverified",
            "dataset": "retail-v1",
            "tenant": "retail_demo",
            "regions": ["North", "South"],
            "reference_date": "2025-04-01",
            "model_id": model.model_id,
            "runtime_version": self.release.runtime_version,
            "description": f"{model.label} · configured Bedrock streaming target",
            "cost_notice": (
                "BILLABLE: up to five planning calls plus one verified presentation stream."
            ),
            "word_streaming": True,
            "validation_only": self.validation_campaign is not None,
            "validation_next_question": validation_question,
            "metric_cache_enabled": (
                bool(self.metric_cache and self.metric_cache.settings.enabled)
                if mode == "local_agent"
                else None
            ),
            "metric_cache_scope": "local process" if mode == "local_agent" else "deployed Runtime",
            "availability_label": label,
            "notice": notice,
        }

    def ask(self, request: AskRequest) -> UiResult:
        return self.ask_with_events(request, lambda event: None)

    def _failed_acceptance(self) -> bool:
        if self.review.schema_version != "bedrock-model-workbench-v1":
            return False
        path = self.ledger.directory / "acceptance" / f"{self.target.model_key}.json"
        if path.is_symlink():
            return True
        if not path.exists():
            return False
        # A malformed or mismatched record is unavailable, never a fresh attempt.
        return not self._accepted()

    def ask_with_events(
        self,
        request: AskRequest,
        emit: Callable[[dict[str, object]], None],
    ) -> UiResult:
        context: dict[str, object] = {"phase": "preflight"}
        try:
            return self._ask_with_events(request, emit, context)
        except Exception as exc:
            if self.operator_repair is None and self.review.runtime_session_reuse is None:
                raise
            saved = self._save_error(request, exc, context)
            if isinstance(exc, UiError):
                message = str(exc)
            elif type(exc).__name__ in TRANSPORT_ERRORS:
                message = (
                    f"The connection failed during {context['phase']} ({type(exc).__name__}). "
                    "AWS may have completed the request; it was not retried."
                )
            else:
                message = f"The request failed during {context['phase']} ({type(exc).__name__})."
            detail = f" Diagnostic: {saved}." if saved else " Diagnostic file could not be saved."
            raise UiError(message + detail) from exc

    def _save_error(
        self, request: AskRequest, exc: Exception, context: dict[str, object]
    ) -> str | None:
        record: dict[str, object] = {
            "request_id": str(request.request_id),
            "review_sha256": self.review.sha256,
            "model_key": self.target.model_key,
            "mode": request.mode,
            "error_type": type(exc).__name__,
            **context,
        }
        report_aws_failure(
            exc, operation=None, number=1, diagnostic=lambda value: record.update(value)
        )
        path = self.ledger.directory / f"error-{request.request_id}.json"
        try:
            if path.resolve() != path:
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as output:
                output.write(json.dumps(record, indent=2) + "\n")
                output.flush()
                os.fsync(output.fileno())
            return path.relative_to(self.root).as_posix()
        except OSError:
            return None

    def _ask_with_events(
        self,
        request: AskRequest,
        emit: Callable[[dict[str, object]], None],
        context: dict[str, object],
    ) -> UiResult:
        if request.mode not in ("local_agent", "live") or Path.cwd().resolve() != self.root:
            raise UiError("Start the approved streaming UI from the original checkout.")
        verify_approval(self.review, self.approval, now=datetime.now(UTC))
        if self._failed_acceptance():
            raise UiError("This model failed acceptance. Its recorded attempt cannot be replayed.")
        if not self.operator and not self.model_testing and not self._accepted():
            raise UiError("This model has not passed its deployed acceptance gates.")
        self._verify_inputs()
        if self.validation_campaign is not None:
            self.validation_campaign.select(request, self.target.model_key)
        # Reject a paused model before spending time on AWS preflight reads.
        state = self.ledger.summary()
        blocked_models = state.get("blocked_models", [])
        if state["blocked"] or (
            isinstance(blocked_models, list) and self.target.model_key in blocked_models
        ):
            raise UiError("This model or its allowance is paused. Inspect its request details.")
        with runtime_lease(self.root):
            pool = ReadPool(None, self.ledger.directory / "operator-reads.jsonl")
            pool.session = boto3.Session(profile_name="analytics-dev", region_name="us-west-2")
            reads = pool.view(time.monotonic() + 180, "model-stream-preflight")
            identity = reads.client("sts", config=READ_CONFIG).get_caller_identity()
            verify_developer_identity(identity)
            session_binding = (
                self._runtime_session_binding(identity)
                if request.mode == "live" and self.runtime_sessions is not None
                else None
            )
            proof = verify_target(reads, self.review, self.releases, self.target, self.release)
            old = SharedReview.model_validate_json(
                (self.root / "evaluations/ui-shared/interactive-02.proposed.json").read_bytes()
            )
            verify_publication(old, reads, root=self.root)
            self.ledger.directory.mkdir(parents=True, exist_ok=True)
            with (self.ledger.directory / f"preflight-{request.request_id}.json").open("x") as out:
                out.write(json.dumps(proof, indent=2) + "\n")
            started = time.monotonic()
            with self.ledger.attempt(
                str(request.request_id), self.target.model_key, mode=request.mode
            ) as record:
                case_scope = (
                    self.validation_campaign.attempt(request, self.target.model_key)
                    if self.validation_campaign is not None
                    else nullcontext(None)
                )
                with case_scope as validation:
                    if request.mode == "local_agent":
                        context["phase"] = "local Bedrock execution"
                        result = self._local(pool.session, request, emit, record)
                    else:
                        result = self._remote(
                            pool.session, request, emit, record, context, session_binding
                        )
                    if (
                        result.presentation_status == "fallback"
                        or result.response.status == "error"
                    ):
                        record({"event": "question_failed"})
                    result = result.model_copy(
                        update={"elapsed_ms": int((time.monotonic() - started) * 1000)}
                    )
                    if validation is not None and not validation.finish(
                        result, self.target.settings
                    ):
                        record({"event": "question_failed"})
            with (self.ledger.directory / f"result-{request.request_id}.json").open("x") as out:
                out.write(result.model_dump_json(indent=2) + "\n")
            return result

    def _runtime_session_binding(self, identity: dict[str, Any]) -> RuntimeSessionBinding:
        values = [identity.get(name) for name in ("Account", "Arn", "UserId")]
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise UiError("Runtime session reuse requires the complete authenticated AWS identity.")
        return RuntimeSessionBinding(
            caller_account=str(values[0]),
            caller_arn=str(values[1]),
            caller_user_id=str(values[2]),
            authorization=self.target.settings.authorization_context(),
            campaign_id=self.review.campaign_id,
            review_sha256=self.review.sha256,
            model_key=self.target.model_key,
            runtime_arn=self.release.runtime_arn,
            runtime_version=self.release.runtime_version,
            artifact_sha256=self.review.artifact_sha256,
            artifact_version_id=self.releases.artifact_version_id,
            configuration_sha256=self.target.configuration_sha256,
        )

    def _remote(
        self,
        session: Any,
        request: AskRequest,
        emit: Callable[[dict[str, object]], None],
        record: Callable[[dict[str, object]], None],
        context: dict[str, object],
        binding: RuntimeSessionBinding | None,
    ) -> UiResult:
        context["phase"] = "Runtime client setup"
        client = session.client("bedrock-agentcore", config=INVOKE_CONFIG)
        lease = (
            self.runtime_sessions.lease(binding, minimum_remaining_seconds=300)
            if self.runtime_sessions is not None and binding is not None
            else nullcontext(RuntimeSessionChoice(str(uuid4()), "", False, 0.0))
        )
        with lease as choice:
            session_id = choice.session_id
            evidence = choice.diagnostic() if binding is not None else None
            context.update(runtime_session_id=session_id, runtime_arn=self.release.runtime_arn)
            record(
                {
                    "event": "reserved",
                    "operation": "InvokeAgentRuntime",
                    "number": 1,
                    **({"runtime_session": evidence} if evidence is not None else {}),
                }
            )
            try:
                context["phase"] = "Runtime invocation / first response"
                response = client.invoke_agent_runtime(
                    agentRuntimeArn=self.release.runtime_arn,
                    qualifier="DEFAULT",
                    runtimeSessionId=session_id,
                    contentType="application/json",
                    accept="text/event-stream",
                    payload=AgentRequest(question=request.question).model_dump_json().encode(),
                )
                body = response["response"]
                context["phase"] = "Runtime response stream"
                metadata = response.get("ResponseMetadata", {})
                if isinstance(metadata, dict) and isinstance(metadata.get("RequestId"), str):
                    context["aws_request_id"] = metadata["RequestId"]
                content_type = response.get("contentType")
                reported = response.get("runtimeSessionId")
                if (
                    response.get("statusCode", 200) != 200
                    or not isinstance(content_type, str)
                    or content_type.split(";", 1)[0] != "text/event-stream"
                    or ("runtimeSessionId" in response and reported != session_id)
                ):
                    try:
                        body.close()
                    except Exception:
                        pass
                    raise UiError("Runtime did not return the reviewed stream protocol or session.")
                result = read_runtime_stream(body, self.target, emit)
                if evidence is not None:
                    evidence["session_id_confirmed"] = reported == session_id
                    result = result.model_copy(
                        update={"metadata": [*result.metadata, {"runtime_session": evidence}]}
                    )
            except BaseException as exc:
                aws_errors: list[dict[str, object]] = []
                report_aws_failure(
                    exc, operation="InvokeAgentRuntime", number=1, diagnostic=aws_errors.append
                )
                aws_error = aws_errors[0].get("aws_error", {}) if aws_errors else {}
                record(
                    {
                        "event": "failed",
                        "operation": "InvokeAgentRuntime",
                        "number": 1,
                        "error_type": type(exc).__name__,
                        **(
                            {"error_code": aws_error["Code"]}
                            if isinstance(aws_error, dict) and "Code" in aws_error
                            else {}
                        ),
                    }
                )
                raise
            record(
                {
                    "event": "returned",
                    "operation": "InvokeAgentRuntime",
                    "number": 1,
                    **({"runtime_session": evidence} if evidence is not None else {}),
                }
            )
            return result

    def _local(
        self,
        session: Any,
        request: AskRequest,
        emit: Callable[[dict[str, object]], None],
        record: Callable[[dict[str, object]], None],
    ) -> UiResult:
        model = get_model(self.target.model_key)
        client: Any
        if model.transport == "mantle_chat":
            client = BedrockMantleClient(session=session)
        elif model.transport == "runtime_chat":
            client = BedrockRuntimeChatClient(
                model_key=model.key,
                session=session,
                timeout_seconds=self.target.settings.timeout_seconds,
            )
        else:
            client = session.client("bedrock-runtime", config=READ_CONFIG)
        settings = self.target.settings
        with DuckDBSemanticAdapter(
            self.canonical, metric_cache=self.metric_cache, dataset_version=settings.dataset_version
        ) as adapter:
            agent = BedrockAnalyticsAgent(
                BedrockAgentConfig(
                    model_id=settings.model_id,
                    reference_date=settings.reference_date,
                    max_iterations=5,
                    max_tool_calls=settings.max_tool_calls,
                    max_output_tokens=settings.max_output_tokens,
                    max_total_tokens=settings.max_total_tokens,
                    timeout_seconds=settings.timeout_seconds,
                ),
                client=client,
                adapter=adapter,
                dataset_version="retail-v1",
            )
            outcome = StreamingAnalyticsAgent(
                agent,
                presentation_client=client,
                allow_temperature=model.temperature_supported,
                planner_operation="ChatCompletions"
                if model.transport != "converse"
                else "Converse",
                presentation_operation="ChatCompletionsStream"
                if model.transport != "converse"
                else "ConverseStream",
                readable=True,
            ).run(
                AgentRequest(question=request.question),
                context=settings.authorization_context(),
                on_word=lambda text: emit(
                    {"type": "answer_delta", "text": text, "source": "bedrock", "validated": True}
                ),
                record=record,
            )
        missing = (
            ("input_tokens", "output_tokens")
            if any(call["status"] == "failed" for call in outcome.calls)
            else ()
        )
        return UiResult(
            mode="local_agent",
            response=outcome.response,
            presentation_status=outcome.presentation,
            display_answer=outcome.display_answer,
            unreported_diagnostics=missing,
            metadata=[{"streaming_model_calls": list(outcome.calls)}],
        )
