"""Independent exact-value fixtures for the shared semantic-result cache."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier, Lock
from typing import Literal

import pytest
from pydantic import ValidationError

from enterprise_analytics_agent.catalog import MetricSpecification, get_metric
from enterprise_analytics_agent.contracts import (
    AuthorizationContext,
    MetricRow,
    QueryMetricRequest,
    QueryMetricResponse,
)
from enterprise_analytics_agent.contracts_v2 import (
    MetricRowV2,
    QueryMetricRequestV2,
    QueryMetricResponseV2,
)
from enterprise_analytics_agent.errors import DataValidationError
from enterprise_analytics_agent.metric_cache import (
    MetricCacheDiagnostic,
    MetricCacheSettings,
    MetricDataIdentity,
    MetricResultCache,
    revalidate_context,
    revalidate_query,
)

CONTEXT = AuthorizationContext(
    principal_id="operator", tenant_id="tenant-a", allowed_regions=("North", "South")
)
IDENTITY = MetricDataIdentity("duckdb", "loaded-fixture", "snapshot-v1", "a" * 64)


def request(**changes: object) -> QueryMetricRequestV2:
    values: dict[str, object] = {
        "metric_id": "net_revenue",
        "time_range": {"start": "2025-01-01", "end": "2025-02-01"},
        "group_by": ("region",),
    }
    values.update(changes)
    return QueryMetricRequestV2.model_validate(values)


def result(
    query: QueryMetricRequestV2,
    metric: MetricSpecification | None = None,
    *,
    value: Decimal | int | None = Decimal("42.50"),
    empty: bool = False,
) -> QueryMetricResponseV2:
    metric = metric or get_metric(query.metric_id, api_version="v2")
    return QueryMetricResponseV2(
        metric_id=query.metric_id,
        definition_version=metric.definition_version,
        time_range=query.time_range,
        group_by=query.group_by,
        unit=metric.unit,
        currency=metric.currency,
        rows=()
        if empty
        else (
            MetricRowV2(
                dimensions={
                    name: "North" if name == "region" else "online" for name in query.group_by
                },
                value=value,
            ),
        ),
    )


def test_reuse_exact_response_and_original_provenance_are_isolated() -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    query = request()
    original = result(query)
    source: tuple[dict[str, object], ...] = ({"query_id": "original", "scanned_bytes": 125},)
    calls = 0

    def load() -> QueryMetricResponseV2:
        nonlocal calls
        calls += 1
        return original

    first, miss = cache.execute(
        query,
        context=CONTEXT,
        metric=get_metric("net_revenue", api_version="v2"),
        identity=IDENTITY,
        load=load,
        provenance=lambda: source,
    )
    first.rows[0].dimensions["region"] = "mutated"
    original.rows[0].dimensions["region"] = "source mutation"
    source[0]["query_id"] = "mutated"
    miss.source_provenance[0]["query_id"] = "diagnostic mutation"
    for _ in range(2):
        cached, hit = cache.execute(
            query,
            context=CONTEXT,
            metric=get_metric("net_revenue", api_version="v2"),
            identity=IDENTITY,
            load=load,
        )
        assert cached.rows[0].dimensions == {"region": "North"}
        assert cached.rows[0].value == Decimal("42.50")
        assert '"value":"42.50"' in cached.model_dump_json()
        assert hit.status == "hit"
        assert hit.data_version == "snapshot-v1"
        assert hit.source_provenance == ({"query_id": "original", "scanned_bytes": 125},)
        cached.rows[0].dimensions.clear()
        hit.source_provenance[0].clear()
    assert miss.status == "miss"
    assert calls == 1


@pytest.mark.parametrize(
    "change",
    [
        "tenant",
        "principal",
        "regions",
        "backend",
        "source",
        "version",
        "hash",
        "definition",
        "calculation",
        "dates",
        "filters",
        "groups",
        "group_order",
    ],
)
def test_all_result_and_permission_inputs_separate_entries(change: str) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    query = request()
    context = CONTEXT
    identity = IDENTITY
    metric = get_metric("net_revenue", api_version="v2")
    cache.execute(
        query, context=context, metric=metric, identity=identity, load=lambda: result(query)
    )
    if change == "tenant":
        context = context.model_copy(update={"tenant_id": "tenant-b"})
    elif change == "principal":
        context = context.model_copy(update={"principal_id": "other"})
    elif change == "regions":
        context = context.model_copy(update={"allowed_regions": ("South",)})
    elif change in {"backend", "source", "version", "hash"}:
        field = {"version": "data_version", "hash": "fingerprint"}.get(change, change)
        identity = replace(identity, **{field: "different"})
    elif change == "definition":
        metric = replace(metric, definition_version="2.0.0")
    elif change == "calculation":
        metric = replace(metric, calculation="changed-governed-rule")
    elif change == "dates":
        query = request(time_range={"start": "2025-02-01", "end": "2025-03-01"})
    elif change == "filters":
        query = request(dimension_filters={"region": ("North",)})
    elif change == "groups":
        query = request(group_by=())
    elif change == "group_order":
        query = request(group_by=("channel", "region"))
        other = request(group_by=("region", "channel"))
        cache.execute(
            other, context=context, metric=metric, identity=identity, load=lambda: result(other)
        )
    _, diagnostic = cache.execute(
        query, context=context, metric=metric, identity=identity, load=lambda: result(query, metric)
    )
    assert diagnostic.status == "miss"


def test_ttl_expires_at_boundary_and_capacity_uses_lru() -> None:
    now = [0.0]
    cache = MetricResultCache(
        MetricCacheSettings(enabled=True, ttl_seconds=10, capacity=2), clock=lambda: now[0]
    )
    metric = get_metric("net_revenue", api_version="v2")

    def execute(query: QueryMetricRequestV2) -> str:
        return cache.execute(
            query, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: result(query)
        )[1].status

    first = request()
    second = request(dimension_filters={"region": ("North",)})
    third = request(dimension_filters={"region": ("South",)})
    assert execute(first) == execute(second) == "miss"
    now[0] = 2
    response, hit = cache.execute(
        first, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: result(first)
    )
    assert response.rows[0].value == Decimal("42.50")
    assert hit.age_seconds == 2
    assert execute(third) == "miss"
    assert execute(first) == "hit"
    assert execute(second) == "miss"  # untouched second entry was evicted
    now[0] = 10
    assert execute(first) == "miss"  # reads did not extend the TTL


def test_cache_instance_and_expiry_diagnostics_distinguish_restart_from_ttl() -> None:
    now = [0.0]
    metric = get_metric("net_revenue", api_version="v2")
    cache = MetricResultCache(
        MetricCacheSettings(enabled=True, ttl_seconds=300), clock=lambda: now[0]
    )
    query = request()

    def run(current: MetricResultCache) -> MetricCacheDiagnostic:
        return current.execute(
            query, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: result(query)
        )[1]

    miss = run(cache)
    assert miss.miss_reason == "not_found"
    now[0] = 10
    hit = run(cache)
    assert hit.status == "hit" and hit.cache_instance_id == miss.cache_instance_id
    now[0] = 300
    expired = run(cache)
    assert expired.status == "miss" and expired.miss_reason == "expired"
    assert expired.cache_instance_id == miss.cache_instance_id
    restarted = run(MetricResultCache(cache.settings, clock=lambda: now[0]))
    assert restarted.miss_reason == "not_found"
    assert restarted.cache_instance_id != miss.cache_instance_id


@pytest.mark.parametrize(
    "enabled,identity,status", [(False, IDENTITY, "disabled"), (True, None, "bypass")]
)
def test_disabled_or_unidentified_sources_always_execute(
    enabled: bool, identity: MetricDataIdentity | None, status: str
) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=enabled))
    query = request()
    calls = 0

    def load() -> QueryMetricResponseV2:
        nonlocal calls
        calls += 1
        return result(query)

    for _ in range(2):
        response, diagnostic = cache.execute(
            query,
            context=CONTEXT,
            metric=get_metric("net_revenue", api_version="v2"),
            identity=identity,
            load=load,
        )
        assert response == result(query)
        assert diagnostic.status == status
        assert diagnostic.age_seconds is None
    assert calls == 2


@pytest.mark.parametrize(
    "kind", ["exception", "metadata", "dimensions", "nested_invalid", "wrong_api"]
)
def test_failures_never_populate_the_cache(kind: str) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    query = request()

    def load() -> QueryMetricResponseV2:
        response = result(query)
        if kind == "exception":
            raise RuntimeError("backend incomplete")
        if kind == "metadata":
            return response.model_copy(update={"definition_version": "wrong"})
        if kind == "dimensions":
            response.rows[0].dimensions.clear()
        if kind == "nested_invalid":
            response.rows[0].dimensions["region"] = None  # type: ignore[assignment]
        if kind == "wrong_api":
            return QueryMetricResponse.model_validate(  # type: ignore[return-value]
                {
                    "metric_id": "net_revenue",
                    "definition_version": "1.0.0",
                    "time_range": {"start": "2025-01-01", "end": "2025-02-01"},
                    "group_by": ["region"],
                    "rows": [],
                }
            )
        return response

    for _ in range(2):
        with pytest.raises((RuntimeError, DataValidationError, ValidationError)):
            cache.execute(
                query,
                context=CONTEXT,
                metric=get_metric("net_revenue", api_version="v2"),
                identity=IDENTITY,
                load=load,
            )
    _, diagnostic = cache.execute(
        query,
        context=CONTEXT,
        metric=get_metric("net_revenue", api_version="v2"),
        identity=IDENTITY,
        load=lambda: result(query),
    )
    assert diagnostic.status == "miss"


@pytest.mark.parametrize(
    "metric_id,value,empty",
    [
        ("net_revenue", Decimal("0.00"), True),
        ("average_order_value", None, False),
        ("return_rate", None, False),
        ("return_rate", Decimal("0.333333"), False),
        ("order_count", 3, False),
    ],
)
def test_empty_null_count_and_exact_decimal_results(
    metric_id: str, value: Decimal | int | None, empty: bool
) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    query = request(metric_id=metric_id, group_by=("region",) if empty else ())
    expected = result(query, value=value, empty=empty)
    for status in ("miss", "hit"):
        response, diagnostic = cache.execute(
            query,
            context=CONTEXT,
            metric=get_metric(metric_id, api_version="v2"),
            identity=IDENTITY,
            load=lambda: expected,
        )
        assert response == expected
        assert diagnostic.status == status
        if not empty:
            assert type(response.rows[0].value) is type(value)


@pytest.mark.parametrize("api_version", ["v1", "v2"])
@pytest.mark.parametrize(
    "corruption", ["missing_aggregate", "duplicate_aggregate", "duplicate_group"]
)
def test_invalid_result_cardinality_never_populates_cache(
    api_version: Literal["v1", "v2"], corruption: str
) -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    groups = ("region",) if corruption == "duplicate_group" else ()
    v2 = request(group_by=groups)
    metric = get_metric("net_revenue", api_version=api_version)
    query: QueryMetricRequest | QueryMetricRequestV2 = v2
    valid: QueryMetricResponse | QueryMetricResponseV2 = result(v2)
    if api_version == "v1":
        query = QueryMetricRequest.model_validate(
            {
                "metric_id": "net_revenue",
                "time_range": {"start": "2025-01-01", "end": "2025-02-01"},
                "group_by": groups,
            }
        )
        valid = QueryMetricResponse(
            metric_id="net_revenue",
            definition_version="1.0.0",
            time_range=query.time_range,
            group_by=groups,
            rows=(
                MetricRow(dimensions={"region": "North"} if groups else {}, value=Decimal("42.50")),
            ),
        )
    invalid_rows = () if corruption == "missing_aggregate" else valid.rows + valid.rows
    invalid = valid.model_copy(update={"rows": invalid_rows})
    calls = 0

    def load() -> QueryMetricResponse | QueryMetricResponseV2:
        nonlocal calls
        calls += 1
        return invalid

    for _ in range(2):
        with pytest.raises(DataValidationError, match="aggregate row|duplicate group"):
            cache.execute(query, context=CONTEXT, metric=metric, identity=IDENTITY, load=load)
    assert calls == 2
    response, diagnostic = cache.execute(
        query, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: valid
    )
    assert diagnostic.status == "miss"
    assert response == valid


def test_v1_compatibility_and_schema_key_isolation() -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True))
    query = QueryMetricRequest.model_validate(
        request().model_dump(exclude={"api_version", "time_range"})
        | {"time_range": {"start": "2025-01-01", "end": "2025-02-01"}}
    )
    expected = QueryMetricResponse(
        metric_id="net_revenue",
        definition_version="1.0.0",
        time_range=query.time_range,
        group_by=("region",),
        rows=(MetricRow(dimensions={"region": "North"}, value=Decimal("42.50")),),
    )
    metric = get_metric("net_revenue", api_version="v1")
    for status in ("miss", "hit"):
        response, diagnostic = cache.execute(
            query, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: expected
        )
        assert response.model_dump_json() == expected.model_dump_json()
        assert diagnostic.status == status
    v2 = request()
    assert (
        cache.execute(
            v2, context=CONTEXT, metric=metric, identity=IDENTITY, load=lambda: result(v2)
        )[1].status
        == "miss"
    )


def test_concurrent_misses_do_not_hold_cache_lock_during_backend_execution() -> None:
    cache = MetricResultCache(MetricCacheSettings(enabled=True, capacity=2))
    barrier = Barrier(8)
    query = request()
    calls = 0
    count_lock = Lock()

    def load() -> QueryMetricResponseV2:
        nonlocal calls
        barrier.wait(timeout=10)
        with count_lock:
            calls += 1
        return result(query)

    def execute(_: int) -> QueryMetricResponse | QueryMetricResponseV2:
        return cache.execute(
            query,
            context=CONTEXT,
            metric=get_metric("net_revenue", api_version="v2"),
            identity=IDENTITY,
            load=load,
        )[0]

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(execute, range(8)))
    assert calls == 8  # duplicate concurrent misses are explicitly permitted
    results[0].rows[0].dimensions.clear()
    assert all(item.rows[0].dimensions == {"region": "North"} for item in results[1:])
    assert (
        cache.execute(
            query,
            context=CONTEXT,
            metric=get_metric("net_revenue", api_version="v2"),
            identity=IDENTITY,
            load=lambda: result(query),
        )[1].status
        == "hit"
    )


def test_nested_requests_and_context_are_revalidated() -> None:
    query = request()
    query.dimension_filters["region"] = ()
    with pytest.raises(ValidationError):
        revalidate_query(query)
    with pytest.raises(ValidationError):
        revalidate_context(CONTEXT.model_copy(update={"tenant_id": ""}))


@pytest.mark.parametrize(
    "changes",
    [
        {"ttl_seconds": 0},
        {"ttl_seconds": float("inf")},
        {"ttl_seconds": float("nan")},
        {"capacity": 0},
        {"capacity": 10_001},
        {"capacity": True},
        {"capacity": 1.5},
        {"unknown": True},
    ],
)
def test_configuration_is_explicit_bounded_and_validated(changes: dict[str, object]) -> None:
    assert MetricCacheSettings().enabled is False
    with pytest.raises(ValidationError):
        MetricCacheSettings.model_validate(changes)
