"""Caching removes semantic execution, never the model or Runtime request boundary."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from test_agent import Model, config, query, tool, turn
from test_runtime_hosting import runtime_settings as runtime_settings
from test_streaming_agent import (
    Planner,
    Presenter,
    canonical,
    configured,
    events,
    final_turn,
    tool_turn,
)

from enterprise_analytics_agent.adapters.bedrock_agent import BedrockAnalyticsAgent
from enterprise_analytics_agent.adapters.duckdb import DuckDBSemanticAdapter
from enterprise_analytics_agent.agent.contracts import AgentRequest
from enterprise_analytics_agent.contracts import AuthorizationContext
from enterprise_analytics_agent.hosting import application
from enterprise_analytics_agent.hosting.cache import runtime_metric_cache
from enterprise_analytics_agent.hosting.config import RuntimeSettings
from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache
from enterprise_analytics_agent.snapshots import prepare_snapshot


def test_agent_hit_keeps_model_calls_and_validated_answer(
    snapshot_dir: Path, context: AuthorizationContext
) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    outputs = []
    for _ in range(2):
        model = Model(turn(tool(arguments=query())), turn())
        with DuckDBSemanticAdapter(snapshot_dir, metric_cache=cache) as adapter:
            result = BedrockAnalyticsAgent(
                config(), client=model, adapter=adapter, dataset_version="handwritten-v1"
            ).run(AgentRequest(question="Show net_revenue for January 2025."), context=context)
            outputs.append(result)
        assert len(model.calls) == result.diagnostics.model_calls == 2
        assert result.diagnostics.input_tokens == 40
        assert result.diagnostics.output_tokens == 20
        assert result.diagnostics.athena == ()
        assert result.model_dump(mode="json")["results"][0]["rows"][0]["value"] == "32.50"
    assert outputs[0].answer == outputs[1].answer
    assert outputs[0].results == outputs[1].results
    assert outputs[0].diagnostics.metric_cache[0]["status"] == "miss"
    assert outputs[1].diagnostics.metric_cache[0]["status"] == "hit"


def test_runtime_cache_is_explicit_shared_and_replaced_on_configuration_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANALYTICS_METRIC_CACHE", raising=False)
    assert runtime_metric_cache() is None
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":true,"capacity":2}')
    first = runtime_metric_cache()
    assert first is not None and runtime_metric_cache() is first
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":true,"capacity":3}')
    assert runtime_metric_cache() is not first
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":false}')
    assert runtime_metric_cache() is None
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":true,"ttl_seconds":0}')
    with pytest.raises(ValidationError):
        runtime_metric_cache()


def test_provider_words_and_invocation_accounting_are_unchanged_on_a_metric_hit(
    snapshot_dir: Path, context: AuthorizationContext
) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    answer = canonical("net_revenue", "32.50", "USD")
    for expected_status in ("miss", "hit"):
        planner, presenter = (
            Planner(tool_turn("net_revenue"), final_turn()),
            Presenter(events(answer)),
        )
        words: list[str] = []
        records: list[dict[str, object]] = []
        with DuckDBSemanticAdapter(snapshot_dir, metric_cache=cache) as adapter:
            result = configured(adapter, planner, presenter).run(
                AgentRequest(question="Show net_revenue for January 2025."),
                context=context,
                on_word=words.append,
                record=records.append,
            )
        assert "".join(words) == answer == result.response.answer
        assert result.presentation == "streamed"
        assert len(planner.calls) == 2 and len(presenter.calls) == 1
        assert [event["event"] for event in records] == ["reserved", "returned"] * 3
        assert result.response.diagnostics.model_calls == 3
        assert result.response.diagnostics.metric_cache[0]["status"] == expected_status


def test_runtime_factory_shares_cache_and_injects_fresh_publication_verification(
    runtime_settings: RuntimeSettings,
    snapshot_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":true}')
    workload, credentials, agent, adapter, verify = Mock(), Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(application, "workload_session", Mock(return_value=workload))
    monkeypatch.setattr(application, "QueryRoleCredentials", Mock(return_value=credentials))
    monkeypatch.setattr(application, "AthenaSemanticAdapter", adapter)
    monkeypatch.setattr(application, "BedrockAnalyticsAgent", agent)
    monkeypatch.setattr(application, "verified_snapshot_identity", verify)
    with prepare_snapshot(snapshot_dir, "parity-v1") as prepared:
        monkeypatch.setattr(application, "get_ready_manifest", Mock(return_value=prepared.manifest))
        for _ in range(2):
            application.build_agent(runtime_settings)
        first, second = adapter.call_args_list
        assert first.kwargs["metric_cache"] is second.kwargs["metric_cache"]
        verify.assert_not_called()
        second.kwargs["cache_identity_provider"]()
        second.kwargs["cache_identity_provider"]()
        assert verify.call_count == 2
        assert verify.call_args.kwargs["manifest"] == prepared.manifest
        assert verify.call_args.kwargs["config"].bucket == runtime_settings.source_bucket
    # Process-global cache holds only immutable metric entries, not clients/agents.
    monkeypatch.delenv("ANALYTICS_METRIC_CACHE")
    assert runtime_metric_cache() is None
