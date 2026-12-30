"""Server-owned Runtime affinity, not conversation state or authorization input."""

from dataclasses import replace
from threading import Event, Thread

import pytest
from pydantic import ValidationError
from test_model_streams_review import review as review

from enterprise_analytics_agent.contracts import AuthorizationContext
from enterprise_analytics_agent.metric_cache import MetricCacheSettings
from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.models import UiError
from enterprise_analytics_agent.ui.runtime_sessions import (
    RuntimeSessionBinding,
    RuntimeSessionManager,
    RuntimeSessionReuseSettings,
)


def binding(**changes: object) -> RuntimeSessionBinding:
    original = RuntimeSessionBinding(
        caller_account="453711491609",
        caller_arn="arn:aws:sts::453711491609:assumed-role/reviewed-role/owner",
        caller_user_id="reviewed-role-id:owner",
        authorization=AuthorizationContext(
            principal_id="trusted-app", tenant_id="t1", allowed_regions=("North", "South")
        ),
        campaign_id="bedrock-stream-session-fixture",
        review_sha256="a" * 64,
        model_key="nova-lite",
        runtime_arn="arn:aws:bedrock-agentcore:us-west-2:453711491609:runtime/nova-fixture",
        runtime_version="5",
        artifact_sha256="b" * 64,
        artifact_version_id="actual-s3-version",
        configuration_sha256="c" * 64,
    )
    return replace(original, **changes)  # type: ignore[arg-type]


def test_reuses_only_the_server_generated_id_and_reports_redacted_affinity() -> None:
    clock = [0.0]
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings(), clock=lambda: clock[0])
    with manager.lease(binding()) as first:
        assert len(first.session_id) == 36 and not first.reused
        evidence = first.diagnostic()
        assert first.session_id not in str(evidence)
        assert "caller" not in str(evidence) and "tenant" not in str(evidence)
    clock[0] = 5
    with manager.lease(binding()) as second:
        assert second.session_id == first.session_id and second.reused
        assert second.age_seconds == 5
        assert second.diagnostic()["session_sha256"] == evidence["session_sha256"]


@pytest.mark.parametrize(
    "changes",
    [
        {"caller_account": "111122223333"},
        {"caller_arn": "arn:aws:sts::453711491609:assumed-role/reviewed-role/other"},
        {"caller_user_id": "reviewed-role-id:other"},
        {
            "authorization": AuthorizationContext(
                principal_id="other", tenant_id="t1", allowed_regions=("North", "South")
            )
        },
        {
            "authorization": AuthorizationContext(
                principal_id="trusted-app", tenant_id="t2", allowed_regions=("North", "South")
            )
        },
        {
            "authorization": AuthorizationContext(
                principal_id="trusted-app", tenant_id="t1", allowed_regions=("South",)
            )
        },
        {"campaign_id": "bedrock-stream-other"},
        {"review_sha256": "d" * 64},
        {"model_key": "deepseek-v3-2"},
        {"runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:453711491609:runtime/other-fixture"},
        {"runtime_version": "6"},
        {"artifact_sha256": "d" * 64},
        {"artifact_version_id": "other-version"},
        {"configuration_sha256": "d" * 64},
    ],
)
def test_no_cross_user_scope_campaign_model_release_or_configuration_reuse(
    changes: dict[str, object],
) -> None:
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings())
    with manager.lease(binding()) as first:
        pass
    with manager.lease(binding(**changes)) as different:
        assert different.session_id != first.session_id and not different.reused


def test_changing_a_binding_back_cannot_reopen_the_old_release_session() -> None:
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings())
    identifiers = []
    for version in ("5", "6", "5"):
        with manager.lease(binding(runtime_version=version)) as choice:
            identifiers.append(choice.session_id)
            assert not choice.reused
    assert len(set(identifiers)) == 3


def test_idle_expiry_and_remaining_request_lifetime_rotate_at_exact_boundary() -> None:
    clock = [0.0]
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings(), clock=lambda: clock[0])
    with manager.lease(binding()) as first:
        pass
    clock[0] = 539
    with manager.lease(binding()) as still_idle:
        assert still_idle.session_id == first.session_id
    clock[0] = 1079
    with manager.lease(binding()) as expired_idle:
        assert expired_idle.session_id != first.session_id
    clock[0] = 1400
    with manager.lease(binding()) as later:
        assert later.session_id == expired_idle.session_id
    # This is a new manager to make its absolute lifetime boundary explicit.
    clock[0] = 0
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings(), clock=lambda: clock[0])
    with manager.lease(binding()) as original:
        pass
    for instant in (500, 1000, 1400):
        clock[0] = instant
        with manager.lease(binding()) as same:
            assert same.session_id == original.session_id
    clock[0] = 1440  # 1740 lifetime minus the protected 300-second request window.
    with manager.lease(binding()) as rotated:
        assert rotated.session_id != original.session_id and not rotated.reused


def test_capacity_evicts_only_inactive_lru_entries() -> None:
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings(capacity=1))
    with manager.lease(binding()) as first:
        with pytest.raises(UiError, match="slots are occupied"):
            with manager.lease(binding(model_key="other")):
                pytest.fail("An active worker cannot be evicted")
    with manager.lease(binding(model_key="other")) as other:
        pass
    with manager.lease(binding()) as restored:
        assert restored.session_id not in {first.session_id, other.session_id}
    assert len(manager._sessions) == 1


def test_failed_or_interrupted_request_retires_mapping_without_retry() -> None:
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings())
    for failure in (RuntimeError("transport outcome uncertain"), KeyboardInterrupt()):
        with pytest.raises(type(failure)):
            with manager.lease(binding()) as failed:
                raise failure
        assert not manager._sessions
        with manager.lease(binding()) as next_manual:
            assert next_manual.session_id != failed.session_id and not next_manual.reused


def test_concurrent_request_does_not_take_an_active_workers_session() -> None:
    manager = RuntimeSessionManager(RuntimeSessionReuseSettings())
    active, release = Event(), Event()
    identifiers: list[str] = []

    def worker() -> None:
        with manager.lease(binding()) as choice:
            identifiers.append(choice.session_id)
            active.set()
            assert release.wait(5)

    thread = Thread(target=worker)
    thread.start()
    try:
        assert active.wait(5)
        with pytest.raises(UiError, match="active request"):
            with manager.lease(binding()):
                pytest.fail("No overlapping dispatch is allowed")
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    with manager.lease(binding()) as subsequent:
        assert subsequent.session_id == identifiers[0] and subsequent.reused


@pytest.mark.parametrize(
    "changes",
    [
        {"idle_seconds": 0},
        {"idle_seconds": True},
        {"idle_seconds": 901},
        {"max_lifetime_seconds": 300},
        {"max_lifetime_seconds": 1801},
        {"idle_seconds": 540, "max_lifetime_seconds": 400},
        {"capacity": 0},
        {"capacity": 129},
        {"capacity": 1.0},
    ],
)
def test_settings_are_strict_bounded_and_validated(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        RuntimeSessionReuseSettings.model_validate(changes)


def test_missing_identity_or_scope_cannot_create_a_reusable_session() -> None:
    with pytest.raises(UiError, match="complete trusted binding"):
        binding(caller_user_id="")
    with pytest.raises(UiError, match="trusted scope"):
        binding(
            authorization=AuthorizationContext(
                principal_id="app", tenant_id="t1", allowed_regions=()
            )
        )


def test_review_omission_preserves_history_and_explicit_reuse_requires_new_cache_scope(
    review: StreamingReview,
) -> None:
    original = review.model_dump(mode="json")
    assert "runtime_session_reuse" not in original
    assert StreamingReview.model_validate(original).sha256 == review.sha256
    with pytest.raises(ValidationError, match="cache-enabled workbench"):
        StreamingReview.model_validate({**original, "runtime_session_reuse": {}})
    original["schema_version"] = "bedrock-model-workbench-v1"
    original["targets"][0]["metric_cache"] = MetricCacheSettings(enabled=True).model_dump(
        mode="json"
    )
    current = StreamingReview.model_validate({**original, "runtime_session_reuse": {}})
    assert current.runtime_session_reuse == RuntimeSessionReuseSettings()
    assert current.sha256 != review.sha256
