"""Normal UI → Runtime wire dispatch with per-session isolated process-cache fakes.

These are offline boundary regressions, never evidence of live AWS acceptance.
The real question boundary, semantic agent, typed cache and provider-word checks
execute; only AWS SDK preflight/transport and authored model replies are faked.
"""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import boto3
import pytest
from pydantic import ValidationError
from test_agent import Model, query, tool, turn
from test_local_agent_metric_cache import PRESENTATION, QUESTION, canonical
from test_model_stream_ui import Body, operator
from test_model_streams_review import review as review
from test_streaming_agent import Presenter, events

from enterprise_analytics_agent.adapters.bedrock_agent import (
    BedrockAgentConfig,
    BedrockAnalyticsAgent,
)
from enterprise_analytics_agent.adapters.duckdb import DuckDBSemanticAdapter
from enterprise_analytics_agent.adapters.streaming_agent import StreamingAnalyticsAgent
from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.hosting.config import RuntimeSettings
from enterprise_analytics_agent.hosting.streaming_server import StreamingApplication
from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache
from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.models import AskRequest, UiError
from enterprise_analytics_agent.ui.runtime_sessions import (
    RuntimeSessionManager,
    RuntimeSessionReuseSettings,
)
from enterprise_analytics_agent.ui.server import AgentModel, Workbench


def reviewed(review: StreamingReview, *, reuse: bool) -> StreamingReview:
    payload = review.model_dump(mode="json")
    payload["schema_version"] = "bedrock-model-workbench-v1"
    payload["targets"][0]["metric_cache"] = {"enabled": True, "ttl_seconds": 300, "capacity": 128}
    if reuse:
        payload["runtime_session_reuse"] = {}
    return StreamingReview.model_validate(payload)


@pytest.mark.parametrize("reuse", [False, True])
def test_workbench_reaches_same_isolated_runtime_cache_only_with_reviewed_affinity(
    tmp_path: Path,
    review: StreamingReview,
    snapshot_rows: dict[str, list[DataRow]],
    monkeypatch: pytest.MonkeyPatch,
    reuse: bool,
) -> None:
    current = reviewed(review, reuse=reuse)
    backend, sdk_state = operator(tmp_path, current, monkeypatch)
    backend.model_testing = True
    canonical(backend.canonical, snapshot_rows)
    # Each simulated Runtime session owns a separate process cache. The normal
    # operator path chooses its ID; the harness never supplies one to the UI.
    caches: dict[str, MetricResultCache] = {}
    sdk_invocations: list[dict[str, object]] = []
    runtime_logs: list[str] = []
    open_adapters: list[DuckDBSemanticAdapter] = []
    original_session = boto3.Session

    class Session:
        def __init__(self, original: Any) -> None:
            self.original = original

        def client(self, name: str, *, config: Any) -> Any:
            original = self.original.client(name, config=config)
            if name == "sts":

                class Identity:
                    def get_caller_identity(self) -> dict[str, str]:
                        return {**original.get_caller_identity(), "UserId": "authored-role:owner"}

                return Identity()
            assert name == "bedrock-agentcore" and config.retries["total_max_attempts"] == 1

            class Runtime:
                def invoke_agent_runtime(self, **kwargs: Any) -> dict[str, object]:
                    sdk_invocations.append(kwargs)
                    rows = [
                        json.loads(line) for line in backend.ledger.path.read_text().splitlines()
                    ]
                    assert rows[-1]["event"] == "sdk_reserved"
                    payload = json.loads(kwargs["payload"])
                    assert payload == {"question": QUESTION}
                    identifier = kwargs["runtimeSessionId"]
                    cache = caches.setdefault(
                        identifier, MetricResultCache(MetricCacheSettings(enabled=True))
                    )

                    def factory(settings: RuntimeSettings) -> StreamingAnalyticsAgent:
                        adapter = DuckDBSemanticAdapter(
                            backend.canonical, metric_cache=cache, dataset_version="retail-v1"
                        )
                        open_adapters.append(adapter)
                        planner = Model(turn(tool(arguments=query(group_by=["region"]))), turn())
                        agent = BedrockAnalyticsAgent(
                            BedrockAgentConfig(
                                model_id=settings.model_id, reference_date=settings.reference_date
                            ),
                            client=planner,
                            adapter=adapter,
                            dataset_version="retail-v1",
                        )
                        return StreamingAnalyticsAgent(
                            agent,
                            presentation_client=Presenter(events(PRESENTATION)),
                            readable=True,
                        )

                    emitted: list[dict[str, object]] = []
                    try:
                        StreamingApplication(
                            backend.target.settings, factory=factory, log=runtime_logs.append
                        ).execute(payload, emitted.append)
                    finally:
                        for adapter in open_adapters:
                            adapter.close()
                        open_adapters.clear()
                    return {
                        "runtimeSessionId": identifier,
                        "statusCode": 200,
                        "contentType": "text/event-stream",
                        "response": Body(emitted),
                    }

            return Runtime()

    monkeypatch.setattr(boto3, "Session", lambda **kwargs: Session(original_session(**kwargs)))
    app = Workbench(
        tmp_path / "sample",
        model_backends=(
            AgentModel("nova-lite", "Nova Lite", backend.target.settings.model_id, live=backend),
        ),
    )
    results: list[dict[str, Any]] = []
    for expected in ("miss", "hit") if reuse else ("miss", "miss"):
        output = list(
            app.ask_stream(
                {
                    "mode": "live",
                    "model_key": "nova-lite",
                    "question": QUESTION,
                    "request_id": str(uuid4()),
                }
            )
        )
        assert not [event for event in output if event["type"] == "error"], output
        result = next(event["result"] for event in output if event["type"] == "result")
        assert isinstance(result, dict)
        results.append(result)
        response = result["response"]
        assert response["diagnostics"]["metric_cache"][0]["status"] == expected
        assert response["diagnostics"]["model_calls"] == 3
        assert [row["value"] for row in response["results"][0]["rows"]] == ["19.50", "13.00"]
        assert (
            result["display_answer"] == PRESENTATION and result["presentation_status"] == "streamed"
        )
        assert (
            "".join(str(event["text"]) for event in output if event["type"] == "answer_delta")
            == PRESENTATION
        )
    assert results[0]["response"]["results"] == results[1]["response"]["results"]
    assert len(caches) == (1 if reuse else 2)
    assert len(sdk_invocations) == backend.ledger.summary()["used"] == 2
    assert len(sdk_state.sessions) == 2  # Fresh authenticated source preflight per question.
    records = [json.loads(line) for line in backend.ledger.path.read_text().splitlines()]
    assert len([row for row in records if row["event"] == "sdk_reserved"]) == 2
    assert len([row for row in records if row["event"] == "sdk_returned"]) == 2
    runtime_records = [json.loads(row) for row in runtime_logs]
    assert (
        sum(
            item.get("event") == "streaming_model_call" and item["call"]["event"] == "reserved"
            for item in runtime_records
        )
        == 6
    )
    assert (
        sum(
            item.get("event") == "streaming_model_call" and item["call"]["event"] == "returned"
            for item in runtime_records
        )
        == 6
    )
    if reuse:
        first = results[0]["metadata"][-1]["runtime_session"]
        second = results[1]["metadata"][-1]["runtime_session"]
        assert first["reused"] is False and second["reused"] is True
        assert second["session_id_confirmed"] is True
        assert first["session_sha256"] == second["session_sha256"]
        first_session = sdk_invocations[0]["runtimeSessionId"]
        assert isinstance(first_session, str) and first_session not in json.dumps(results)


def test_missing_authenticated_user_id_stops_before_reservation_or_billable_call(
    tmp_path: Path,
    review: StreamingReview,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, state = operator(tmp_path, reviewed(review, reuse=True), monkeypatch)
    with pytest.raises(UiError, match="complete authenticated AWS identity"):
        backend.ask(AskRequest(mode="live", question=QUESTION, request_id=uuid4()))
    assert backend.ledger.summary()["used"] == 0
    assert state.invocations == []
    errors = list(backend.ledger.directory.glob("error-*.json"))
    assert len(errors) == 1 and json.loads(errors[0].read_text())["phase"] == "preflight"


def test_constructor_rejects_a_manager_with_different_reviewed_limits(
    tmp_path: Path,
    review: StreamingReview,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_model_streams_review import releases

    from enterprise_analytics_agent.adapters import model_stream_ui as transport

    current = reviewed(review, reuse=True)
    monkeypatch.setattr(transport, "verify_local_inputs", lambda *args: None)
    approval = {
        "review_sha256": current.sha256,
        "approved": True,
        "maximum_attempts": 40,
        "expires_at": current.expires_at.isoformat(),
    }
    with pytest.raises(UiError, match="reviewed configuration"):
        transport.StreamingQuestions(
            tmp_path,
            current,
            releases(current),
            approval,
            "nova-lite",
            tmp_path / "canonical",
            runtime_sessions=RuntimeSessionManager(RuntimeSessionReuseSettings(capacity=1)),
        )


@pytest.mark.parametrize(
    "field", ["runtimeSessionId", "runtime_session_id", "session_id", "history"]
)
def test_browser_cannot_supply_runtime_session_or_conversation_history(field: str) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        AskRequest.model_validate(
            {
                "mode": "live",
                "question": QUESTION,
                "request_id": str(uuid4()),
                field: "browser-controlled-session-or-history",
            }
        )
