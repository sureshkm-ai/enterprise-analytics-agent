"""Cache integration preserves actual adapter validation and accounting boundaries."""

from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from conftest import write_snapshot
from pydantic import ValidationError
from test_athena import (
    SqlSubsetClient,
    manifest,
    request,
)
from test_athena import (
    athena_config as athena_config,
)
from test_athena import (
    athena_rows as athena_rows,
)
from test_athena_execution import FakeClient, page

from enterprise_analytics_agent.adapters.athena import AthenaConfig, AthenaSemanticAdapter
from enterprise_analytics_agent.adapters.duckdb import DuckDBSemanticAdapter
from enterprise_analytics_agent.contracts import AuthorizationContext
from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.errors import (
    AuthorizationError,
    DataValidationError,
    MissingMetricDataError,
    SemanticError,
)
from enterprise_analytics_agent.metric_cache import (
    MetricCacheSettings,
    MetricDataIdentity,
    MetricResultCache,
)
from enterprise_analytics_agent.snapshots import table_key


def enabled_cache() -> MetricResultCache:
    return MetricResultCache(MetricCacheSettings(enabled=True))


def publication_identity() -> MetricDataIdentity:
    # An injected trusted publication verifier; these tests create no AWS clients.
    return MetricDataIdentity("athena", "s3://verified-test-snapshot/", "fixture-v1", "a" * 64)


def test_duckdb_cache_reuses_results_without_repeating_execution(
    snapshot_dir: Path, context: AuthorizationContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DuckDBSemanticAdapter(snapshot_dir, metric_cache=enabled_cache()) as adapter:
        execution = Mock(wraps=adapter._query_uncached)
        monkeypatch.setattr(adapter, "_query_uncached", execution)
        query = request("net_revenue", grouped=True)
        first = adapter.query_metric(query, context=context)
        assert [(row.dimensions, row.value) for row in first.rows] == [
            ({"region": "North"}, Decimal("19.50")),
            ({"region": "South"}, Decimal("13.00")),
        ]
        first.rows[0].dimensions.clear()
        second = adapter.query_metric(query, context=context)
        assert second.rows[0].dimensions == {"region": "North"}
        assert execution.call_count == 1
        assert [item.status for item in adapter.cache_diagnostics] == ["miss", "hit"]


def test_duckdb_rechecks_scope_tenant_and_authorization_on_hits(
    snapshot_dir: Path, context: AuthorizationContext
) -> None:
    with DuckDBSemanticAdapter(snapshot_dir, metric_cache=enabled_cache()) as adapter:
        query = request("net_revenue")
        assert adapter.query_metric(query, context=context).rows[0].value == Decimal("32.50")
        north = context.model_copy(update={"allowed_regions": ("North",)})
        other_tenant = context.model_copy(update={"tenant_id": "t2"})
        assert adapter.query_metric(query, context=north).rows[0].value == Decimal("19.50")
        assert adapter.query_metric(query, context=other_tenant).rows[0].value == Decimal("950.00")
        with pytest.raises(AuthorizationError):
            adapter.query_metric(query, context=context.model_copy(update={"allowed_regions": ()}))
        with pytest.raises(AuthorizationError):
            adapter.query_metric(query, context=context.model_copy(update={"principal_id": " "}))
        assert [item.status for item in adapter.cache_diagnostics] == ["miss", "miss", "miss"]


def test_duckdb_hit_does_not_bypass_nested_validation_or_required_sources(
    snapshot_dir: Path, context: AuthorizationContext
) -> None:
    with DuckDBSemanticAdapter(snapshot_dir, metric_cache=enabled_cache()) as adapter:
        query = request("net_revenue")
        adapter.query_metric(query, context=context)
        query.dimension_filters["region"] = ()
        with pytest.raises(ValidationError):
            adapter.query_metric(query, context=context)
        adapter._loaded_tables.remove("refunds")
        with pytest.raises(MissingMetricDataError, match="refunds"):
            adapter.query_metric(request("net_revenue"), context=context)
        assert len(adapter.cache_diagnostics) == 1
    with pytest.raises(SemanticError, match="closed"):
        adapter.query_metric(request("net_revenue"), context=context)


def test_same_path_and_label_with_changed_loaded_data_cannot_reuse_old_result(
    snapshot_dir: Path,
    snapshot_rows: dict[str, list[DataRow]],
    context: AuthorizationContext,
) -> None:
    cache = enabled_cache()
    query = request("net_revenue")
    with DuckDBSemanticAdapter(
        snapshot_dir, metric_cache=cache, dataset_version="same-label"
    ) as first:
        assert first.query_metric(query, context=context).rows[0].value == Decimal("32.50")
        first_identity = first._cache_identity
    changed = {name: rows.copy() for name, rows in snapshot_rows.items()}
    changed["refunds"][0] = (*changed["refunds"][0][:-2], 500, "USD")
    write_snapshot(snapshot_dir, changed)
    with DuckDBSemanticAdapter(
        snapshot_dir, metric_cache=cache, dataset_version="same-label"
    ) as second:
        assert second.query_metric(query, context=context).rows[0].value == Decimal("31.50")
        assert second.cache_diagnostics[0].status == "miss"
        assert second._cache_identity != first_identity


def test_loaded_snapshot_identity_remains_bound_to_materialized_data(
    snapshot_dir: Path,
    snapshot_rows: dict[str, list[DataRow]],
    context: AuthorizationContext,
) -> None:
    with DuckDBSemanticAdapter(snapshot_dir, metric_cache=enabled_cache()) as adapter:
        query = request("net_revenue")
        adapter.query_metric(query, context=context)
        changed = {name: rows.copy() for name, rows in snapshot_rows.items()}
        changed["refunds"][0] = (*changed["refunds"][0][:-2], 500, "USD")
        write_snapshot(snapshot_dir, changed)
        assert adapter.query_metric(query, context=context).rows[0].value == Decimal("32.50")
        assert adapter.cache_diagnostics[-1].status == "hit"


def test_dataset_label_change_separates_otherwise_identical_local_snapshots(
    snapshot_dir: Path, context: AuthorizationContext
) -> None:
    cache = enabled_cache()
    for version in ("v1", "v2"):
        with DuckDBSemanticAdapter(
            snapshot_dir, metric_cache=cache, dataset_version=version
        ) as adapter:
            assert adapter.query_metric(request("net_revenue"), context=context).rows[
                0
            ].value == Decimal("32.50")
            assert adapter.cache_diagnostics[0].status == "miss"
            assert adapter.cache_diagnostics[0].data_version == version


def test_athena_hit_keeps_origin_provenance_distinct_from_current_queries(
    athena_rows: dict[str, list[DataRow]],
    athena_config: AthenaConfig,
    context: AuthorizationContext,
) -> None:
    client = SqlSubsetClient(athena_rows, athena_config)
    verifier = Mock(side_effect=publication_identity)
    adapter = AthenaSemanticAdapter(
        athena_config,
        manifest(),
        client=client,
        metric_cache=enabled_cache(),
        cache_identity_provider=verifier,
    )
    try:
        query = request("net_revenue", grouped=True)
        first = adapter.query_metric(query, context=context)
        assert [row.value for row in first.rows] == [Decimal("29.50"), Decimal("13.00")]
        second = adapter.query_metric(query, context=context)
        assert second == first
        assert verifier.call_count == 2
        assert len([call for call in client.calls if call[0] == "start"]) == 1
        assert len(adapter.diagnostics) == 1
        hit = adapter.cache_diagnostics[-1]
        assert hit.status == "hit"
        assert hit.source_provenance[0]["query_id"] == "offline-query"
        assert hit.source_provenance[0]["scanned_bytes"] == 12
        assert adapter.diagnostics[0].query_id == "offline-query"
    finally:
        client.close()


def test_athena_scope_and_validation_cannot_be_bypassed_by_a_hit(
    athena_rows: dict[str, list[DataRow]],
    athena_config: AthenaConfig,
    context: AuthorizationContext,
) -> None:
    client = SqlSubsetClient(athena_rows, athena_config)
    adapter = AthenaSemanticAdapter(
        athena_config,
        manifest(),
        client=client,
        metric_cache=enabled_cache(),
        cache_identity_provider=publication_identity,
    )
    try:
        query = request("net_revenue")
        assert adapter.query_metric(query, context=context).rows[0].value == Decimal("42.50")
        assert adapter.query_metric(
            query, context=context.model_copy(update={"allowed_regions": ("South",)})
        ).rows[0].value == Decimal("13.00")
        assert adapter.query_metric(
            query, context=context.model_copy(update={"tenant_id": "t2"})
        ).rows[0].value == Decimal("950.00")
        with pytest.raises(AuthorizationError):
            adapter.query_metric(query, context=context.model_copy(update={"allowed_regions": ()}))
        query.dimension_filters["region"] = ()
        with pytest.raises(ValidationError):
            adapter.query_metric(query, context=context)
        adapter.manifest.tables.pop("refunds")
        with pytest.raises(MissingMetricDataError, match="refunds"):
            adapter.query_metric(request("net_revenue"), context=context)
        assert len(adapter.diagnostics) == 3
    finally:
        client.close()


@pytest.mark.parametrize(
    "identity",
    [
        None,
        MetricDataIdentity("duckdb", "wrong-backend", "fixture-v1", "b"),
        MetricDataIdentity("athena", "wrong-version", "other-v1", "b"),
    ],
)
def test_athena_unverified_or_mismatched_identity_bypasses_cache(
    athena_rows: dict[str, list[DataRow]],
    athena_config: AthenaConfig,
    context: AuthorizationContext,
    identity: MetricDataIdentity | None,
) -> None:
    client = SqlSubsetClient(athena_rows, athena_config)
    adapter = AthenaSemanticAdapter(
        athena_config,
        manifest(),
        client=client,
        metric_cache=enabled_cache(),
        cache_identity_provider=lambda: identity,
    )
    try:
        for _ in range(2):
            assert adapter.query_metric(request("net_revenue"), context=context).rows[
                0
            ].value == Decimal("42.50")
        assert [item.status for item in adapter.cache_diagnostics] == ["bypass", "bypass"]
        assert len(adapter.diagnostics) == 2
    finally:
        client.close()


def test_athena_verifier_failure_stops_before_hit_or_query(
    athena_rows: dict[str, list[DataRow]],
    athena_config: AthenaConfig,
    context: AuthorizationContext,
) -> None:
    client = SqlSubsetClient(athena_rows, athena_config)
    verifier = Mock(side_effect=[publication_identity(), RuntimeError("fresh binding unavailable")])
    adapter = AthenaSemanticAdapter(
        athena_config,
        manifest(),
        client=client,
        metric_cache=enabled_cache(),
        cache_identity_provider=verifier,
    )
    try:
        adapter.query_metric(request("net_revenue"), context=context)
        with pytest.raises(RuntimeError, match="fresh binding unavailable"):
            adapter.query_metric(request("net_revenue"), context=context)
        assert len(adapter.diagnostics) == len(adapter.cache_diagnostics) == 1
    finally:
        client.close()


def metric_client() -> FakeClient:
    client = FakeClient()
    client.pages = [
        page(
            (("gross", "bigint"), ("net", "bigint"), ("orders", "bigint"), ("returned", "bigint")),
            [("5300", "4250", "3", "1")],
        )
    ]
    return client


@pytest.mark.parametrize("change", ["execution", "manifest", "publication", "dataset", "backend"])
def test_athena_execution_and_publication_inputs_separate_entries(
    athena_config: AthenaConfig, context: AuthorizationContext, change: str
) -> None:
    cache = enabled_cache()
    inventory = manifest()
    identity = publication_identity()
    first_client = metric_client()
    first = AthenaSemanticAdapter(
        athena_config,
        inventory,
        client=first_client,
        metric_cache=cache,
        cache_identity_provider=lambda: publication_identity(),
    )
    first.query_metric(request("net_revenue"), context=context)
    second_config = athena_config
    if change == "execution":
        second_config = replace(athena_config, workgroup="different-workgroup")
    elif change == "manifest":
        inventory.tables["orders"] = inventory.tables["orders"].model_copy(
            update={"sha256": "b" * 64}
        )
    elif change == "publication":
        identity = replace(identity, fingerprint="c" * 64)
    elif change == "dataset":
        inventory = inventory.model_copy(
            update={
                "dataset_version": "fixture-v2",
                "tables": {
                    name: item.model_copy(update={"key": table_key("fixture-v2", name)})
                    for name, item in inventory.tables.items()
                },
            }
        )
        identity = replace(identity, data_version="fixture-v2")
    elif change == "backend":
        identity = replace(identity, backend="duckdb")
    second_client = metric_client()
    second = AthenaSemanticAdapter(
        second_config,
        inventory,
        client=second_client,
        metric_cache=cache,
        cache_identity_provider=lambda: identity,
    )
    assert second.query_metric(request("net_revenue"), context=context).rows[0].value == Decimal(
        "42.50"
    )
    assert len(second.diagnostics) == 1
    assert second.cache_diagnostics[0].status == ("bypass" if change == "backend" else "miss")


def test_athena_invalid_backend_results_are_not_cached(
    athena_config: AthenaConfig, context: AuthorizationContext
) -> None:
    client = metric_client()
    valid = client.pages.copy()
    client.pages = [page((("unexpected", "bigint"),), [("1",)])]
    adapter = AthenaSemanticAdapter(
        athena_config,
        manifest(),
        client=client,
        metric_cache=enabled_cache(),
        cache_identity_provider=publication_identity,
    )
    with pytest.raises(DataValidationError):
        adapter.query_metric(request("net_revenue"), context=context)
    client.pages = valid
    assert adapter.query_metric(request("net_revenue"), context=context).rows[0].value == Decimal(
        "42.50"
    )
    assert adapter.cache_diagnostics[0].status == "miss"
    adapter.query_metric(request("net_revenue"), context=context)
    assert adapter.cache_diagnostics[-1].status == "hit"
    assert len(adapter.diagnostics) == 2
