"""Preparation binds fixed validation plans before writing review/readiness evidence."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.runtime_sessions import RuntimeSessionReuseSettings
from enterprise_analytics_agent.ui.validation_campaign import ValidationPlan
from infrastructure.agentcore import prepare_workbench_models as preparation
from infrastructure.cdk.streaming_app import StreamingDeploymentConfig

ROOT = Path(__file__).resolve().parents[1]


def plan(count: int = 38, *, unknown_model: bool = False) -> ValidationPlan:
    raw = json.loads((ROOT / "evaluations/model-cache/validation.proposed.json").read_bytes())
    raw["cases"] = raw["cases"][:count]
    if unknown_model:
        raw["cases"][0]["model_key"] = "unreviewed-model"
    return ValidationPlan.model_validate(raw)


@pytest.fixture
def prepared_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    # Archive verification has separate full-source/lock/checksum tests. This
    # fixture fakes only that prior boundary, not review construction or CDK.
    for name in (
        preparation.BASELINE,
        preparation.SELECTION,
        "infrastructure/cdk/streaming-deployment-policy.roles.proposed.json",
        "infrastructure/cdk/streaming-deployment-policy.agentcore.proposed.json",
    ):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    artifact = tmp_path / "candidate.zip"
    artifact.write_bytes(b"authored previously verified archive boundary")
    monkeypatch.setattr(preparation, "verify_archive", lambda root, artifact: "d" * 64)
    return tmp_path, artifact, tmp_path / "proposal"


def prepare(
    paths: tuple[Path, Path, Path], validation: ValidationPlan, *, reuse: bool = True
) -> StreamingReview:
    from enterprise_analytics_agent.metric_cache import MetricCacheSettings

    root, artifact, output = paths
    return preparation.prepare(
        root,
        artifact,
        output,
        campaign_id="bedrock-stream-authored-plan-binding",
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        metric_cache=MetricCacheSettings(enabled=True, ttl_seconds=300, capacity=128),
        idle_session_timeout_seconds=600,
        max_lifetime_seconds=1800,
        runtime_session_reuse=RuntimeSessionReuseSettings() if reuse else None,
        validation_plan=validation,
    )


def test_full_review_and_readiness_pin_plan_before_hashing(
    prepared_root: tuple[Path, Path, Path],
) -> None:
    validation = plan()
    reviewed = prepare(prepared_root, validation)
    output = prepared_root[2]
    raw_review = json.loads((output / "review.proposed.json").read_bytes())
    readiness = json.loads((output / "readiness.json").read_bytes())
    assert raw_review["validation_plan_sha256"] == validation.sha256
    assert readiness["validation_plan_sha256"] == validation.sha256
    assert readiness["review_sha256"] == reviewed.sha256
    assert json.loads(
        (output / "validation-plan.proposed.json").read_bytes()
    ) == validation.model_dump(mode="json")
    config = StreamingDeploymentConfig.model_validate_json(
        (output / "deployment.proposed.json").read_bytes()
    )
    assert config.metric_cache is not None and config.metric_cache.enabled
    for kind in ("roles", "agentcore", "code"):
        policy = output / f"permissions.{kind}.additions.proposed.json"
        assert policy.stat().st_size <= 6144
        assert set(json.loads(policy.read_bytes())) == {"Version", "Statement"}


@pytest.mark.parametrize("kind", ["short", "unknown_model", "no_reuse"])
def test_incomplete_or_unselected_validation_scope_fails_before_writes(
    prepared_root: tuple[Path, Path, Path], kind: str
) -> None:
    validation = plan(37 if kind == "short" else 38, unknown_model=kind == "unknown_model")
    with pytest.raises(ValueError, match="38 cases|selected model|reviewed session reuse"):
        prepare(prepared_root, validation, reuse=kind != "no_reuse")
    assert not prepared_root[2].exists()


def test_vacuous_local_only_acceptance_plan_is_rejected_before_writes(
    prepared_root: tuple[Path, Path, Path],
) -> None:
    raw = plan().model_dump(mode="json")
    for item in raw["cases"]:
        item["mode"] = "local_agent"
    with pytest.raises(ValueError, match="AWS Q18, AWS all-five and Local Q18"):
        prepare(prepared_root, ValidationPlan.model_validate(raw))
    assert not prepared_root[2].exists()
