"""Real local agent/tool/cache execution through both ordinary operator paths.

Only external source/checkpoint inputs and provider transport are faked. No AWS
session, question allowance, archive or historical journal is touched.
"""

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import boto3
import pytest
from conftest import write_snapshot
from test_agent import Model, query, tool, turn
from test_model_stream_ui import operator
from test_model_streams_review import review as review
from test_streaming_agent import events
from test_ui_shared_boundary import boundary as boundary
from test_ui_shared_boundary import enable_questions, request

from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache
from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.models import AskRequest, UiResult

QUESTION = "Show net_revenue for January 2025 by region."
PRESENTATION = (
    "### Net revenue\n\nFor **January 1, 2025 to January 31, 2025**:\n\n"
    "| Region | Net revenue |\n| --- | --- |\n"
    "| North | 19.50 USD |\n| South | 13.00 USD |"
)


def canonical(directory: Path, rows: dict[str, list[DataRow]]) -> None:
    """Tenant-label the existing handwritten fixture; do not calculate expectations."""
    write_snapshot(
        directory,
        {
            table: [("retail_demo", *row[1:]) if row[0] == "t1" else row for row in values]
            for table, values in rows.items()
        },
    )


def assert_results(result: UiResult, *, status: str) -> None:
    assert result.mode == "local_agent" and result.response.status == "answer"
    assert [(row.dimensions, row.value) for row in result.response.results[0].rows] == [
        ({"region": "North"}, Decimal("19.50")),
        ({"region": "South"}, Decimal("13.00")),
    ]
    assert result.response.dataset_version == "retail-v1"
    assert result.response.metric_versions == {"net_revenue": "1.0.0"}
    assert result.response.diagnostics.metric_cache[0]["status"] == status
    assert result.response.diagnostics.athena == ()


@pytest.mark.parametrize("enabled", [False, True])
def test_shared_operator_keeps_sdk_and_question_reservations_on_cache_hit(
    boundary: SimpleNamespace,
    snapshot_rows: dict[str, list[DataRow]],
    enabled: bool,
) -> None:
    canonical(boundary.root / "canonical", snapshot_rows)
    enable_questions(boundary)
    boundary.backend.metric_cache = MetricResultCache(MetricCacheSettings(enabled=enabled))
    boundary.client = Model(
        turn(tool(arguments=query(group_by=["region"]))),
        turn(),
        turn(tool(arguments=query(group_by=["region"]))),
        turn(),
    )
    first = boundary.backend.ask(request("local_agent"))
    second = boundary.backend.ask(request("local_agent"))
    assert_results(first, status="miss" if enabled else "disabled")
    assert_results(second, status="hit" if enabled else "disabled")
    assert first.response.results == second.response.results
    assert first.response.answer == second.response.answer
    assert first.response.diagnostics.model_calls == second.response.diagnostics.model_calls == 2
    assert len(boundary.client.calls) == 4
    assert not boundary.calls  # No AgentCore invocation; these are Local Bedrock questions.
    summary = boundary.backend.ledger.summary()
    assert summary["used"] == 3  # Authored gate plus both submitted questions.
    assert summary["sdk_attempts"]["local_converse_attempts"] == 4
    assert summary["sdk_attempts"]["agentcore_invocations"] == 0
    assert summary["sdk_attempts"]["failed_sdk_attempts"] == 0
    assert not summary["incomplete"] and not summary["failed"]
    assert boundary.events.count("fresh-release") == 2
    assert boundary.events.count("canonical-publication-heads") == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_streaming_operator_keeps_real_provider_words_and_billable_reservations(
    tmp_path: Path,
    review: StreamingReview,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_rows: dict[str, list[DataRow]],
    enabled: bool,
) -> None:
    backend, state = operator(tmp_path, review, monkeypatch)
    canonical(tmp_path / "canonical", snapshot_rows)
    backend.metric_cache = MetricResultCache(MetricCacheSettings(enabled=enabled))
    provider_records: list[dict[str, Any]] = []

    class StreamingModel(Model):
        def converse(self, **kwargs: object) -> dict[str, object]:
            assert_reserved("Converse")
            return super().converse(**kwargs)

        def converse_stream(self, **kwargs: object) -> dict[str, object]:
            assert_reserved("ConverseStream")
            provider_records.append(deepcopy(kwargs))
            return {"stream": events(PRESENTATION)}

    def assert_reserved(operation: str) -> None:
        rows = [json.loads(line) for line in backend.ledger.path.read_text().splitlines()]
        assert rows[-1]["event"] == "sdk_reserved"
        assert rows[-1]["operation"] == operation

    provider = StreamingModel(
        turn(tool(arguments=query(group_by=["region"]))),
        turn(),
        turn(tool(arguments=query(group_by=["region"]))),
        turn(),
    )
    existing_session = boto3.Session

    class Session:
        def __init__(self, original: Any) -> None:
            self.original = original

        def client(self, name: str, *, config: Any) -> Any:
            assert config.retries["total_max_attempts"] == 1
            return (
                provider if name == "bedrock-runtime" else self.original.client(name, config=config)
            )

    monkeypatch.setattr(boto3, "Session", lambda **kwargs: Session(existing_session(**kwargs)))
    outcomes: list[UiResult] = []
    for expected in ("miss", "hit") if enabled else ("disabled", "disabled"):
        words: list[dict[str, object]] = []
        result = backend.ask_with_events(
            AskRequest(mode="local_agent", question=QUESTION, request_id=uuid4()), words.append
        )
        assert_results(result, status=expected)
        assert result.presentation_status == "streamed"
        assert result.display_answer == PRESENTATION
        assert "".join(str(event["text"]) for event in words) == PRESENTATION
        assert all(event["source"] == "bedrock" and event["validated"] for event in words)
        assert result.response.diagnostics.model_calls == 3
        outcomes.append(result)
    assert outcomes[0].response.results == outcomes[1].response.results
    assert len(provider.calls) == 4 and len(provider_records) == 2
    assert not state.invocations
    rows = [json.loads(line) for line in backend.ledger.path.read_text().splitlines()]
    assert len([row for row in rows if row["event"] == "sdk_reserved"]) == 6
    assert len([row for row in rows if row["event"] == "sdk_returned"]) == 6
    summary = backend.ledger.summary()
    assert summary["used"] == summary["ordinary_used"] == 2
    assert summary["protected_cleanup"] == 1
    assert not summary["failed"] and not summary["incomplete"]
