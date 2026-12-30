"""Fixed reviewed case authorization and evidence grading, with no AWS clients."""

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from typing import Any, Literal
from uuid import uuid4

import boto3
import pytest
from pydantic import ValidationError
from test_model_streams_review import review as review
from test_model_streams_review import settings

from enterprise_analytics_agent.agent.contracts import (
    AgentDiagnostics,
    AgentResponse,
    ToolCallRecord,
)
from enterprise_analytics_agent.contracts_v2 import QueryMetricRequestV2, QueryMetricResponseV2
from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.retail_evaluation.models import GoldenCase, RetailCase
from enterprise_analytics_agent.ui import validation_campaign as validation
from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.models import AskRequest, UiError, UiResult
from enterprise_analytics_agent.ui.validation_campaign import (
    ValidationCampaign,
    ValidationCase,
    ValidationPlan,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)
CACHE_ID = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(autouse=True)
def no_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("Validation gating/grading must not construct an AWS session")

    monkeypatch.setattr(boto3, "Session", forbidden)


def query(*, changed: bool = False) -> QueryMetricRequestV2:
    return QueryMetricRequestV2.model_validate(
        {
            "metric_id": "net_revenue",
            "time_range": {
                "start": "2025-02-01" if changed else "2025-01-01",
                "end": "2025-03-01" if changed else "2025-02-01",
            },
            "group_by": ["region"],
        }
    )


def metric_result(*, changed: bool = False) -> QueryMetricResponseV2:
    requested = query(changed=changed)
    return QueryMetricResponseV2.model_validate(
        {
            "metric_id": "net_revenue",
            "definition_version": "1.0.0",
            "time_range": requested.time_range.model_dump(mode="json"),
            "group_by": ["region"],
            "unit": "currency",
            "currency": "USD",
            "rows": []
            if changed
            else [
                {"dimensions": {"region": "North"}, "value": "19.50"},
                {"dimensions": {"region": "South"}, "value": "13.00"},
            ],
        }
    )


def case(
    case_id: str,
    *,
    expectation: Literal["miss", "hit", "expired", "changed"] | None = None,
    mode: Literal["live", "local_agent"] = "live",
    anchor: str | None = None,
    depends_on: tuple[str, ...] = (),
    wait: int = 0,
) -> ValidationCase:
    changed = expectation == "changed"
    authored = RetailCase(
        id="Q02" if changed else "Q01",
        question="Show net_revenue for February 2025 by region."
        if changed
        else "Show net_revenue for January 2025 by region.",
        kind="metric",
        expected_queries=(query(changed=changed),),
    )
    return ValidationCase(
        case_id=case_id,
        model_key="nova-lite",
        mode=mode,
        phase="cache" if expectation else "aws_q18" if mode == "live" else "local_q18",
        case=authored,
        golden=GoldenCase(case_id=authored.id, results=(metric_result(changed=changed),)),
        depends_on=depends_on,
        cache_expectation=expectation,
        cache_anchor=anchor,
        minimum_wait_seconds=wait,
    )


def request(item: ValidationCase, *, identifier: str | None = None, **changes: Any) -> AskRequest:
    return AskRequest.model_validate(
        {
            "mode": item.mode,
            "model_key": item.model_key,
            "question": item.case.question,
            "request_id": identifier or str(uuid4()),
            **changes,
        }
    )


def response(item: ValidationCase, **changes: Any) -> UiResult:
    trace = [
        {
            "number": 1,
            "operation": "Converse",
            "event": "returned",
            "status": "returned",
            "input_tokens": 20,
            "output_tokens": 10,
            "usage_complete": True,
        },
        {
            "number": 2,
            "operation": "Converse",
            "event": "returned",
            "status": "returned",
            "input_tokens": 20,
            "output_tokens": 10,
            "usage_complete": True,
        },
        {
            "number": 3,
            "operation": "ConverseStream",
            "event": "returned",
            "status": "returned",
            "input_tokens": 11,
            "output_tokens": 12,
            "usage_complete": True,
        },
    ]
    query_provenance = {
        "operation": "query_metric",
        "query_id": "source-query-1",
        "state": "SUCCEEDED",
        "scanned_bytes": 12,
        "metric_id": "net_revenue",
    }
    cache_record = {
        "metric_id": "net_revenue",
        "status": "hit" if item.cache_expectation == "hit" else "miss",
        "age_seconds": 1.5 if item.cache_expectation == "hit" else 0.0,
        "data_version": "retail-v1",
        "cache_instance_id": CACHE_ID,
        "miss_reason": None
        if item.cache_expectation == "hit"
        else ("expired" if item.cache_expectation == "expired" else "not_found"),
        "source_provenance": [query_provenance] if item.mode == "live" else [],
    }
    metadata: list[dict[str, object]] = [{"streaming_model_calls": trace}]
    if item.mode == "live":
        metadata.append(
            {
                "runtime_session": {
                    "session_sha256": "1" * 64,
                    "binding_sha256": "2" * 64,
                    "session_id_confirmed": True,
                    "reused": item.cache_expectation != "miss",
                    "age_seconds": 1.5,
                }
            }
        )
    agent = AgentResponse(
        status="answer",
        answer="Validated independent metric values.",
        dataset_version="retail-v1",
        results=item.golden.results,
        metric_versions={"net_revenue": "1.0.0"},
        diagnostics=AgentDiagnostics(
            model_id=settings().model_id,
            configuration={"reference_date": settings().reference_date.isoformat()},
            model_calls=3,
            input_tokens=51,
            output_tokens=32,
            latency_ms=5,
            tool_calls=(
                ToolCallRecord(
                    tool_use_id="authored-query-1",
                    name="query_metric",
                    status="success",
                    arguments=item.case.expected_queries[0].model_dump(mode="json"),
                ),
            ),
            athena=(query_provenance,)
            if item.mode == "live" and item.cache_expectation != "hit"
            else (),
            metric_cache=(cache_record,),
        ),
    )
    return UiResult.model_validate(
        {
            "mode": item.mode,
            "response": agent.model_dump(mode="json"),
            "presentation_status": "streamed",
            "metadata": metadata,
            **changes,
        }
    )


def campaign(
    tmp_path: Path,
    cases: tuple[ValidationCase, ...],
    *,
    clock: list[datetime] | None = None,
) -> ValidationCampaign:
    plan = ValidationPlan(cases=cases)
    path = tmp_path / "evaluations/offline-plan.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(plan.model_dump_json())
    return ValidationCampaign(
        tmp_path,
        campaign_id="bedrock-stream-offline-cases",
        review_sha256="a" * 64,
        plan_path=path,
        plan_sha256=plan.sha256,
        ordinary_limit=len(cases),
        now=(lambda: clock[0]) if clock is not None else lambda: NOW,
    )


def finish(
    current: ValidationCampaign, item: ValidationCase, result: UiResult | None = None
) -> bool:
    with current.attempt(request(item), item.model_key) as attempt:
        return attempt.finish(result or response(item), settings())


def test_construction_and_status_selection_create_no_claims_or_sdk(tmp_path: Path) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    assert not current.directory.exists()
    assert current.select(request(item), "nova-lite") == item
    assert not current.directory.exists()


@pytest.mark.parametrize("change", ["question", "mode", "model", "unknown_model"])
def test_only_complete_exact_next_question_mode_and_model_are_authorized(
    tmp_path: Path,
    change: str,
) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    supplied = request(item)
    model = item.model_key
    if change == "question":
        supplied = request(item, question=item.case.question + " ")
    elif change == "mode":
        supplied = request(item, mode="local_agent")
    else:
        model = "deepseek-v3-2" if change == "model" else "not-configured"
    with pytest.raises(UiError, match="exact reviewed validation question"):
        current.select(supplied, model)
    assert not current.directory.exists()


def test_plan_mutation_is_rechecked_before_any_claim_or_dispatch(tmp_path: Path) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    payload = json.loads(current.plan_path.read_text())
    payload["cases"][0]["case"]["question"] = "Show gross_sales for January 2025."
    current.plan_path.write_text(json.dumps(payload))
    with pytest.raises(UiError, match="reviewed binding"):
        current.select(request(item), item.model_key)
    assert not current.directory.exists()


def test_failed_case_and_exception_claims_are_consumed_without_replay(tmp_path: Path) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    original = RuntimeError("original offline transport failure")
    with pytest.raises(RuntimeError) as error:
        with current.attempt(request(item), item.model_key):
            raise original
    assert error.value is original
    receipt = current._receipt(item.case_id)
    assert receipt["passed"] is False and receipt["reasons"] == ["RuntimeError"]
    with pytest.raises(UiError, match="next exact"):
        current.select(request(item), item.model_key)
    assert len(list(current.directory.glob("*.claim.json"))) == 1


def test_incomplete_operation_retains_failed_receipt_and_no_automatic_retry(tmp_path: Path) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    with pytest.raises(UiError, match="complete evidence"):
        with current.attempt(request(item), item.model_key):
            pass
    assert current._receipt("first")["reasons"] == ["incomplete validation operation"]
    with pytest.raises(UiError):
        current.select(request(item), item.model_key)


def test_failed_prerequisite_blocks_next_case_even_when_wording_matches(tmp_path: Path) -> None:
    first = case("first")
    second = case("second", depends_on=("first",))
    current = campaign(tmp_path, (first, second))
    assert not finish(current, first, response(first, presentation_status="fallback"))
    with pytest.raises(UiError, match="did not pass"):
        current.select(request(second), second.model_key)
    assert not (current.directory / "second.claim.json").exists()


def test_request_uuid_cannot_be_transferred_to_a_later_case(tmp_path: Path) -> None:
    first, second = case("first"), case("second", depends_on=("first",))
    current = campaign(tmp_path, (first, second))
    supplied = request(first)
    with current.attempt(supplied, first.model_key) as attempt:
        assert attempt.finish(response(first), settings())
    with pytest.raises(UiError, match="request|claimed|replay"):
        with current.attempt(
            request(second, identifier=str(supplied.request_id)), second.model_key
        ):
            pytest.fail("A prior request UUID cannot consume another validation case")
    assert not (current.directory / "second.claim.json").exists()


def test_prerequisite_receipt_must_match_its_real_claim_request(tmp_path: Path) -> None:
    first, second = case("first"), case("second", depends_on=("first",))
    current = campaign(tmp_path, (first, second))
    assert finish(current, first)
    path = current.directory / "first.result.json"
    value = json.loads(path.read_text())
    value["request_id"] = str(uuid4())
    path.write_text(json.dumps(value))
    with pytest.raises(UiError, match="claim|scope|request"):
        current.select(request(second), second.model_key)


@pytest.mark.parametrize("mode", ["live", "local_agent"])
def test_sequential_identical_miss_hit_expiry_and_changed_requests_require_full_evidence(
    tmp_path: Path,
    mode: Literal["live", "local_agent"],
) -> None:
    clock = [NOW]
    miss = case("miss", expectation="miss", mode=mode)
    hit = case("hit", expectation="hit", mode=mode, anchor="miss", depends_on=("miss",))
    expired = case(
        "expired", expectation="expired", mode=mode, anchor="miss", depends_on=("hit",), wait=301
    )
    changed = case(
        "changed", expectation="changed", mode=mode, anchor="miss", depends_on=("expired",)
    )
    current = campaign(tmp_path, (miss, hit, expired, changed), clock=clock)
    assert finish(current, miss)
    assert current.select(request(hit), hit.model_key).case_id == "hit"
    assert finish(current, hit)
    with pytest.raises(UiError, match="Wait for.*TTL"):
        current.select(request(expired), expired.model_key)
    assert not (current.directory / "expired.claim.json").exists()
    clock[0] += timedelta(seconds=300)
    with pytest.raises(UiError, match="Wait for.*TTL"):
        current.select(request(expired), expired.model_key)
    clock[0] += timedelta(seconds=1)
    assert finish(current, expired)
    assert finish(current, changed)
    assert len(list(current.directory.glob("*.claim.json"))) == 4
    assert all(current._receipt(item.case_id)["passed"] is True for item in current.plan.cases)


@pytest.mark.parametrize(
    "fault",
    [
        "new_cache",
        "new_session",
        "no_session",
        "empty_session",
        "unconfirmed_session",
        "status",
        "new_query",
        "version",
        "metric",
        "no_trace",
        "trace_count",
        "trace_tokens",
        "failed_trace",
        "zero_calls",
        "fallback",
        "wrong_value",
    ],
)
def test_hit_grader_rejects_false_affinity_new_execution_or_incomplete_accounting(
    tmp_path: Path,
    fault: str,
) -> None:
    miss = case("miss", expectation="miss")
    hit = case("hit", expectation="hit", anchor="miss", depends_on=("miss",))
    current = campaign(tmp_path, (miss, hit))
    assert finish(current, miss)
    raw = response(hit).model_dump(mode="json")
    diagnostic = raw["response"]["diagnostics"]
    cached = diagnostic["metric_cache"][0]
    if fault == "new_cache":
        cached["cache_instance_id"] = "other-process"
    elif fault == "new_session":
        raw["metadata"][-1]["runtime_session"]["session_sha256"] = "3" * 64
    elif fault == "no_session":
        raw["metadata"].pop()
    elif fault == "empty_session":
        raw["metadata"][-1]["runtime_session"] = {}
    elif fault == "unconfirmed_session":
        raw["metadata"][-1]["runtime_session"]["session_id_confirmed"] = False
    elif fault == "status":
        cached["status"] = "miss"
    elif fault == "new_query":
        diagnostic["athena"] = [{"operation": "query_metric", "query_id": "new"}]
    elif fault == "version":
        cached["data_version"] = "other-v1"
    elif fault == "metric":
        cached["metric_id"] = "gross_sales"
    elif fault == "no_trace":
        raw["metadata"].pop(0)
    elif fault == "trace_count":
        raw["metadata"][0]["streaming_model_calls"].pop()
    elif fault == "trace_tokens":
        raw["metadata"][0]["streaming_model_calls"][0]["input_tokens"] += 1
    elif fault == "failed_trace":
        raw["metadata"][0]["streaming_model_calls"][0]["status"] = "failed"
    elif fault == "zero_calls":
        diagnostic["model_calls"] = 0
    elif fault == "fallback":
        raw["presentation_status"] = "fallback"
    elif fault == "wrong_value":
        raw["response"]["results"][0]["rows"][0]["value"] = "999.00"
    assert not finish(current, hit, UiResult.model_validate(raw))
    assert current._receipt("hit")["passed"] is False


def test_two_missing_runtime_session_proofs_cannot_equal_each_other(tmp_path: Path) -> None:
    miss = case("miss", expectation="miss")
    hit = case("hit", expectation="hit", anchor="miss", depends_on=("miss",))
    current = campaign(tmp_path, (miss, hit))
    first = response(miss).model_copy(update={"metadata": response(miss).metadata[:1]})
    assert not finish(current, miss, first)


def test_expired_case_rejects_a_cold_process_miss_even_after_waiting(tmp_path: Path) -> None:
    clock = [NOW]
    miss = case("miss", expectation="miss")
    expired = case("expired", expectation="expired", anchor="miss", depends_on=("miss",), wait=301)
    current = campaign(tmp_path, (miss, expired), clock=clock)
    assert finish(current, miss)
    clock[0] += timedelta(seconds=301)
    raw = response(expired).model_dump(mode="json")
    raw["response"]["diagnostics"]["metric_cache"][0]["miss_reason"] = "not_found"
    assert not finish(current, expired, UiResult.model_validate(raw))
    reasons = current._receipt("expired")["reasons"]
    assert isinstance(reasons, list)
    assert any("cold miss" in reason for reason in reasons)


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate_case",
        "forward_dependency",
        "different_mode_anchor",
        "different_query_hit",
        "unchanged_query_changed",
        "changed_without_anchor",
    ],
)
def test_plan_rejects_ambiguous_order_or_invalid_cache_proofs(fault: str) -> None:
    miss = case("miss", expectation="miss")
    hit = case("hit", expectation="hit", anchor="miss", depends_on=("miss",))
    if fault == "duplicate_case":
        cases = (miss, miss)
    elif fault == "forward_dependency":
        cases = (hit, miss)
    elif fault == "different_mode_anchor":
        cases = (miss, hit.model_copy(update={"mode": "local_agent"}))
    elif fault == "different_query_hit":
        changed = case("changed", expectation="changed", anchor="miss")
        cases = (miss, changed.model_copy(update={"cache_expectation": "hit"}))
    elif fault == "unchanged_query_changed":
        cases = (miss, hit.model_copy(update={"cache_expectation": "changed"}))
    else:
        with pytest.raises(ValidationError):
            case("changed", expectation="changed")
        return
    with pytest.raises(ValidationError):
        ValidationPlan.model_validate({"cases": [item.model_dump(mode="json") for item in cases]})


def test_plan_must_account_for_every_ordinary_slot_and_cannot_escape_checkout(
    tmp_path: Path,
) -> None:
    item = case("first")
    current = campaign(tmp_path, (item,))
    with pytest.raises(UiError, match="every ordinary slot"):
        ValidationCampaign(
            tmp_path,
            campaign_id="bedrock-stream-offline",
            review_sha256="a" * 64,
            plan_path=current.plan_path,
            plan_sha256=current.plan_sha256,
            ordinary_limit=2,
        )
    with pytest.raises(UiError, match="inside this checkout"):
        ValidationCampaign(
            tmp_path / "other",
            campaign_id="bedrock-stream-offline",
            review_sha256="a" * 64,
            plan_path=current.plan_path,
            plan_sha256=current.plan_sha256,
            ordinary_limit=1,
        )


def test_normal_workbench_gates_before_sdk_and_grades_real_local_execution(
    tmp_path: Path,
    review: StreamingReview,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_rows: dict[str, list[DataRow]],
) -> None:
    from test_agent import Model, tool, turn
    from test_local_agent_metric_cache import PRESENTATION, canonical
    from test_model_stream_ui import operator
    from test_model_streams_review import releases
    from test_streaming_agent import events

    from enterprise_analytics_agent.adapters import model_stream_ui as transport
    from enterprise_analytics_agent.metric_cache import MetricResultCache
    from enterprise_analytics_agent.ui.server import AgentModel, Workbench

    # The review requires 38 explicit case slots. Only the first authored
    # question executes here; the other fixture cases remain deliberately unrun.
    first = case("local-first", mode="local_agent")
    plan = ValidationPlan(
        cases=(
            first,
            *(
                case(f"unrun-{index}", mode="local_agent", depends_on=("local-first",))
                for index in range(37)
            ),
        )
    )
    path = tmp_path / "evaluations/validation.json"
    path.parent.mkdir(parents=True)
    path.write_text(plan.model_dump_json())
    raw = review.model_dump(mode="json")
    raw["schema_version"] = "bedrock-model-workbench-v1"
    raw["targets"][0]["metric_cache"] = {"enabled": True, "ttl_seconds": 300, "capacity": 128}
    raw["runtime_session_reuse"] = {}
    unbound = StreamingReview.model_validate(raw)
    _, sdk = operator(tmp_path, unbound, monkeypatch)
    raw["validation_plan_sha256"] = plan.sha256
    current = StreamingReview.model_validate(raw)
    gate = ValidationCampaign(
        tmp_path,
        campaign_id=current.campaign_id,
        review_sha256=current.sha256,
        plan_path=path,
        plan_sha256=plan.sha256,
        ordinary_limit=38,
    )
    approval = {
        "review_sha256": current.sha256,
        "approved": True,
        "maximum_attempts": 40,
        "expires_at": current.expires_at.isoformat(),
    }
    cache_settings = current.targets[0].metric_cache
    assert cache_settings is not None
    backend = transport.StreamingQuestions(
        tmp_path,
        current,
        releases(current),
        approval,
        "nova-lite",
        tmp_path / "canonical",
        model_testing=True,
        metric_cache=MetricResultCache(cache_settings),
        validation_campaign=gate,
    )
    canonical(backend.canonical, snapshot_rows)

    class Provider(Model):
        def converse_stream(self, **kwargs: object) -> dict[str, object]:
            return {"stream": events(PRESENTATION)}

    provider = Provider(turn(tool(arguments=query().model_dump(mode="json"))), turn())
    original_session = boto3.Session

    class Session:
        def __init__(self, original: Any) -> None:
            self.original = original

        def client(self, service: str, *, config: Any) -> Any:
            return (
                provider
                if service == "bedrock-runtime"
                else self.original.client(service, config=config)
            )

    monkeypatch.setattr(boto3, "Session", lambda **kwargs: Session(original_session(**kwargs)))
    app = Workbench(
        tmp_path / "sample",
        model_backends=(
            AgentModel(
                "nova-lite", "Nova Lite", backend.target.settings.model_id, local_agent=backend
            ),
        ),
    )
    with pytest.raises(UiError, match="exact reviewed validation question"):
        app.ask(
            {
                "mode": "local_agent",
                "model_key": "nova-lite",
                "question": "Show gross_sales for January 2025.",
                "request_id": str(uuid4()),
            }
        )
    assert not sdk.sessions and backend.ledger.summary()["used"] == 0
    output = list(
        app.ask_stream(
            {
                "mode": "local_agent",
                "model_key": "nova-lite",
                "question": first.case.question,
                "request_id": str(uuid4()),
            }
        )
    )
    assert not [event for event in output if event["type"] == "error"], output
    assert any(event["type"] == "result" for event in output)
    assert gate._receipt(first.case_id)["passed"] is True
    assert backend.ledger.summary()["used"] == 1 and len(provider.calls) == 2
    assert not sdk.invocations


@pytest.mark.parametrize("value", [{"unsupported": object()}, {"nonfinite": float("nan")}])
def test_evidence_serialization_finishes_before_any_final_file_or_directory(
    tmp_path: Path,
    value: object,
) -> None:
    path = tmp_path / "not-created/receipt.result.json"
    with pytest.raises((TypeError, ValueError)):
        validation._write_new(path, value)
    assert not path.exists() and not path.parent.exists()


def test_atomic_publication_preserves_existing_receipt_and_cleans_temporary_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "receipt.result.json"
    original = b'{"passed": false, "historical": "preserve-byte-for-byte"}\n'
    path.write_bytes(original)
    with pytest.raises(FileExistsError):
        validation._write_new(path, {"passed": True})
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".*.tmp"))


def test_reader_cannot_observe_final_receipt_before_complete_fsynced_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "receipt.result.json"
    value = {"passed": True, "complete": "validated-source-evidence" * 10_000}
    synced, publish = Event(), Event()
    errors: list[BaseException] = []
    original_fsync = os.fsync

    def delay_publication(descriptor: int) -> None:
        original_fsync(descriptor)
        synced.set()
        assert publish.wait(5)

    def writer() -> None:
        try:
            validation._write_new(path, value)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(os, "fsync", delay_publication)
    thread = Thread(target=writer)
    thread.start()
    try:
        assert synced.wait(5)
        assert not path.exists()  # A concurrent final-name poll sees only absence.
        temporary = list(tmp_path.glob(".*.tmp"))
        assert len(temporary) == 1
        assert json.loads(temporary[0].read_bytes()) == value
    finally:
        publish.set()
        thread.join(5)
    assert not thread.is_alive() and not errors
    assert json.loads(path.read_bytes()) == value
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".*.tmp"))


def test_publication_failure_leaves_no_empty_receipt_or_temporary_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "receipt.result.json"

    def denied(*args: object, **kwargs: object) -> None:
        raise PermissionError("offline publication failure")

    monkeypatch.setattr(os, "link", denied)
    with pytest.raises(PermissionError, match="offline publication failure"):
        validation._write_new(path, {"passed": True})
    assert not path.exists()
    assert not list(tmp_path.glob(".*.tmp"))


def test_aliased_evidence_cannot_overwrite_its_target(tmp_path: Path) -> None:
    original = tmp_path / "historical.result.json"
    original.write_text('{"passed": false}\n')
    alias = tmp_path / "alias.result.json"
    alias.symlink_to(original)
    with pytest.raises(UiError, match="unaliased"):
        validation._write_new(alias, {"passed": True})
    assert original.read_text() == '{"passed": false}\n'
