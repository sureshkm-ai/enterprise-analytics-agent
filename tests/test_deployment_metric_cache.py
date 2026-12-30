"""Trusted cache deployment settings and exact readback bindings, without AWS."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Environment
from aws_cdk.assertions import Template
from pydantic import ValidationError
from test_model_stream_ui import aws_proof
from test_model_streams_review import review as review
from test_streaming_infrastructure import configuration as deployment_configuration

from enterprise_analytics_agent.adapters.model_stream_ui import verify_target
from enterprise_analytics_agent.metric_cache import MetricCacheSettings
from enterprise_analytics_agent.ui.model_streams import StreamingReview, StreamTarget
from enterprise_analytics_agent.ui.models import UiError
from infrastructure.agentcore.prepare_workbench_models import ModelSelection, configuration
from infrastructure.cdk.streaming_app import StreamingDeploymentConfig, StreamingRuntimeStack

ROOT = Path(__file__).resolve().parents[1]
CACHE = MetricCacheSettings(enabled=True, ttl_seconds=300, capacity=128)


def cached_review(reviewed: StreamingReview) -> StreamingReview:
    raw = reviewed.model_dump(mode="json")
    raw["schema_version"] = "bedrock-model-workbench-v1"
    raw["targets"][0]["metric_cache"] = CACHE.model_dump(mode="json")
    return StreamingReview.model_validate(raw)


def cached_proof(
    reviewed: StreamingReview, *, reuse: bool = False, idle: int = 600, lifetime: int = 1800
) -> tuple[Any, Any]:
    selected = cached_review(reviewed)
    if reuse:
        raw = selected.model_dump(mode="json")
        raw["runtime_session_reuse"] = {
            "idle_seconds": 540,
            "max_lifetime_seconds": 1740,
            "capacity": 32,
        }
        selected = StreamingReview.model_validate(raw)
    proof, binding = aws_proof(selected)
    environment = binding.target.environment_variables()
    proof.runtime["environmentVariables"] = environment
    proof.template["Resources"]["Runtime"]["Properties"]["EnvironmentVariables"] = environment
    if reuse:
        proof.runtime["lifecycleConfiguration"] = {
            "idleRuntimeSessionTimeout": idle,
            "maxLifetime": lifetime,
        }
        proof.template["Resources"]["Runtime"]["Properties"]["LifecycleConfiguration"] = {
            "IdleRuntimeSessionTimeout": idle,
            "MaxLifetime": lifetime,
        }
    digest = hashlib.sha256(json.dumps(proof.template, sort_keys=True).encode()).hexdigest()
    binding.target = binding.target.model_copy(update={"template_sha256": digest})
    binding.release = binding.release.model_copy(
        update={
            "template_sha256": digest,
            "configuration_sha256": binding.target.configuration_sha256,
        }
    )
    binding.review = binding.review.model_copy(update={"targets": (binding.target,)})
    binding.releases = binding.releases.model_copy(
        update={"review_sha256": binding.review.sha256, "models": (binding.release,)}
    )
    return proof, binding


@pytest.mark.parametrize("enabled", [True, False])
def test_cdk_emits_only_explicit_validated_cache_environment(tmp_path: Path, enabled: bool) -> None:
    raw = deployment_configuration()
    raw["metric_cache"] = {"enabled": enabled, "ttl_seconds": 300, "capacity": 128}
    config = StreamingDeploymentConfig.model_validate(raw)
    app = App(outdir=str(tmp_path / "assembly"), analytics_reporting=False)
    model = config.models[0]
    stack = StreamingRuntimeStack(
        app,
        "cache-settings-test",
        config=config,
        model=model,
        env=Environment(account=config.account, region=config.region),
    )
    app.synth()
    template = Template.from_stack(stack).to_json()
    resource = next(
        r["Properties"]
        for r in template["Resources"].values()
        if r["Type"] == "AWS::BedrockAgentCore::Runtime"
    )
    assert resource["EnvironmentVariables"] == {
        "ANALYTICS_RUNTIME_CONFIG": model.settings.model_dump_json(),
        "ANALYTICS_METRIC_CACHE": MetricCacheSettings.model_validate(
            raw["metric_cache"]
        ).model_dump_json(),
    }


def test_absent_cache_keeps_historical_serialization_and_configuration_hashes(
    review: StreamingReview,
) -> None:
    config = StreamingDeploymentConfig.model_validate(deployment_configuration())
    assert config.metric_cache is None and "metric_cache" not in config.model_dump(mode="json")
    target = review.targets[0]
    assert target.metric_cache is None and "metric_cache" not in target.model_dump(mode="json")
    assert target.environment_variables() == {
        "ANALYTICS_RUNTIME_CONFIG": target.settings.model_dump_json()
    }
    assert (
        target.configuration_sha256
        == hashlib.sha256(
            json.dumps(target.settings.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest()
    )
    for path in (ROOT / "evaluations/bedrock-streaming").glob("review*.json"):
        raw = json.loads(path.read_bytes())
        parsed = StreamingReview.model_validate(raw)
        assert (
            parsed.sha256 == hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
        ), path


def test_model_preparation_propagates_cache_and_reviewed_session_lifecycle() -> None:
    baseline = StreamingDeploymentConfig.model_validate(deployment_configuration())
    selection = ModelSelection(
        schema_version="bedrock-workbench-model-selection-v1", requested_models=("nova-lite",)
    )
    config = configuration(
        baseline,
        selection,
        "b" * 64,
        metric_cache=CACHE,
        idle_session_timeout_seconds=600,
        max_lifetime_seconds=900,
    )
    assert config.metric_cache == CACHE
    assert config.idle_session_timeout_seconds == 600 and config.max_lifetime_seconds == 900
    assert baseline.metric_cache is None and baseline.idle_session_timeout_seconds == 300


@pytest.mark.parametrize(
    "changes", [{"ttl_seconds": 0}, {"capacity": 0}, {"enabled": True, "extra": 1}]
)
def test_invalid_cache_settings_fail_before_synthesis(changes: dict[str, object]) -> None:
    raw = deployment_configuration()
    raw["metric_cache"] = changes
    with pytest.raises(ValidationError):
        StreamingDeploymentConfig.model_validate(raw)


def test_cache_settings_are_bound_by_review_and_actual_release(review: StreamingReview) -> None:
    reviewed = cached_review(review)
    _, binding = cached_proof(review)
    binding.releases.validate_review(binding.review)
    assert reviewed.sha256 != review.sha256
    raw = binding.review.model_dump(mode="json")
    raw["targets"][0]["metric_cache"]["ttl_seconds"] = 301
    changed = StreamingReview.model_validate(raw)
    record = binding.releases.model_copy(update={"review_sha256": changed.sha256})
    with pytest.raises(UiError, match="configuration checksum"):
        record.validate_review(changed)


def test_fresh_verification_accepts_exact_reviewed_cache_environment(
    review: StreamingReview,
) -> None:
    _, binding = cached_proof(review)
    proof = verify_target(
        binding.session, binding.review, binding.releases, binding.target, binding.release
    )
    assert proof["runtime_version"] == binding.release.runtime_version


@pytest.mark.parametrize("drift", ["missing", "ttl", "extra", "unreviewed"])
def test_fresh_verification_rejects_cache_environment_drift(
    review: StreamingReview, drift: str
) -> None:
    proof, binding = cached_proof(review) if drift != "unreviewed" else aws_proof(review)
    environment = dict(proof.runtime["environmentVariables"])
    if drift == "missing":
        environment.pop("ANALYTICS_METRIC_CACHE")
    elif drift == "ttl":
        environment["ANALYTICS_METRIC_CACHE"] = CACHE.model_copy(
            update={"ttl_seconds": 1}
        ).model_dump_json()
    elif drift == "extra":
        environment["UNREVIEWED_SETTING"] = "true"
    else:
        environment["ANALYTICS_METRIC_CACHE"] = CACHE.model_dump_json()
    proof.runtime["environmentVariables"] = environment
    with pytest.raises(UiError, match="trusted settings differ"):
        verify_target(
            binding.session, binding.review, binding.releases, binding.target, binding.release
        )


def test_cache_options_cannot_be_added_to_historical_scope(review: StreamingReview) -> None:
    raw = review.model_dump(mode="json")
    raw["targets"][0]["metric_cache"] = CACHE.model_dump(mode="json")
    with pytest.raises(ValidationError, match="fresh reviewed workbench"):
        StreamingReview.model_validate(raw)


def test_target_revalidates_nested_cache_settings(review: StreamingReview) -> None:
    raw = review.targets[0].model_dump(mode="json")
    raw["metric_cache"] = {"enabled": True, "ttl_seconds": "NaN", "capacity": 128}
    with pytest.raises(ValidationError):
        StreamTarget.model_validate(raw)


@pytest.mark.parametrize(
    ("idle", "lifetime", "accepted"), [(600, 1800, True), (500, 1800, False), (600, 1700, False)]
)
def test_reuse_rotates_inside_exact_verified_runtime_lifecycle(
    review: StreamingReview, idle: int, lifetime: int, accepted: bool
) -> None:
    _, binding = cached_proof(review, reuse=True, idle=idle, lifetime=lifetime)
    if accepted:
        assert (
            verify_target(
                binding.session, binding.review, binding.releases, binding.target, binding.release
            )["runtime_version"]
            == binding.release.runtime_version
        )
    else:
        with pytest.raises(UiError, match="reuse exceeds"):
            verify_target(
                binding.session, binding.review, binding.releases, binding.target, binding.release
            )
