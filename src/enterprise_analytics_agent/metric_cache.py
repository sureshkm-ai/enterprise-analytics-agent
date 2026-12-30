"""Opt-in exact-request caching after the semantic adapter's authorization boundary.

Adapters must validate the request and current trusted authorization before calling
``execute``. Only adapters able to identify their actual immutable input supply an
identity; unidentified sources bypass the cache. Concurrent misses may execute the
same query independently: no backend work runs while the cache lock is held.
"""

import json
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal
from hashlib import sha256
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from enterprise_analytics_agent.catalog import MetricSpecification
from enterprise_analytics_agent.contracts import (
    AuthorizationContext,
    QueryMetricRequest,
    QueryMetricResponse,
)
from enterprise_analytics_agent.contracts_v2 import QueryMetricRequestV2, QueryMetricResponseV2
from enterprise_analytics_agent.errors import DataValidationError

type QueryRequest = QueryMetricRequest | QueryMetricRequestV2
type QueryResponse = QueryMetricResponse | QueryMetricResponseV2


def revalidate_query(request: QueryRequest) -> QueryRequest:
    """Revalidate nested state, even when a caller passes an existing model."""
    model = (
        QueryMetricRequestV2 if isinstance(request, QueryMetricRequestV2) else QueryMetricRequest
    )
    return model.model_validate(request.model_dump())


def revalidate_context(context: AuthorizationContext) -> AuthorizationContext:
    return AuthorizationContext.model_validate(context.model_dump())


class MetricCacheSettings(BaseModel):
    """Trusted process configuration, never a semantic tool argument."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    ttl_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 60.0
    capacity: Annotated[int, Field(ge=1, le=10_000, strict=True)] = 256


@dataclass(frozen=True)
class MetricDataIdentity:
    backend: str
    source: str
    data_version: str
    fingerprint: str

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in asdict(self).values()):
            raise ValueError("Metric cache identities require nonempty trusted fields")


@dataclass(frozen=True)
class MetricCacheDiagnostic:
    metric_id: str
    status: Literal["disabled", "bypass", "miss", "hit"]
    age_seconds: float | None
    data_version: str | None
    source_provenance: tuple[dict[str, object], ...] = ()
    cache_instance_id: str | None = None
    miss_reason: Literal["not_found", "expired"] | None = None


@dataclass(frozen=True)
class _Entry:
    response: str
    stored_at: float
    provenance: tuple[dict[str, object], ...]


def _validated_response(
    value: QueryResponse, request: QueryRequest, metric: MetricSpecification
) -> QueryResponse:
    expected = (
        QueryMetricResponseV2 if isinstance(request, QueryMetricRequestV2) else QueryMetricResponse
    )
    if type(value) is not expected:
        raise DataValidationError("Metric execution returned the wrong response contract")
    # JSON round-tripping revalidates nested mutated/model_construct objects, and
    # retains exact Decimal strings instead of introducing binary floats.
    response = expected.model_validate_json(value.model_dump_json())
    if (
        metric.metric_id != request.metric_id
        or response.metric_id != request.metric_id
        or response.definition_version != metric.definition_version
        or response.time_range != request.time_range
        or response.group_by != request.group_by
        or response.unit != metric.unit
        or response.currency != metric.currency
    ):
        raise DataValidationError("Metric execution returned inconsistent result metadata")
    if not request.group_by and len(response.rows) != 1:
        raise DataValidationError("Ungrouped metric execution must return one aggregate row")
    seen_groups: set[tuple[str, ...]] = set()
    for row in response.rows:
        if set(row.dimensions) != set(request.group_by):
            raise DataValidationError("Metric execution returned inconsistent grouping dimensions")
        group = tuple(row.dimensions[name] for name in request.group_by)
        if group in seen_groups:
            raise DataValidationError("Metric execution returned a duplicate group")
        seen_groups.add(group)
        if row.value is None and not metric.nullable:
            raise DataValidationError("Metric execution returned an unexpected null value")
        if isinstance(row.value, Decimal) and (
            not row.value.is_finite() or row.value.as_tuple().exponent != -metric.decimal_places
        ):
            raise DataValidationError("Metric execution returned inconsistent result precision")
    return response


class MetricResultCache:
    """A process-local bounded TTL/LRU cache storing isolated validated results.

    The cache does not authorize requests or suppress agent/model invocations.
    TTL begins after a successful load. Errors and incomplete responses never
    populate entries. Simultaneous misses may perform duplicate backend work.
    """

    def __init__(
        self, settings: MetricCacheSettings, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.settings = MetricCacheSettings.model_validate(settings.model_dump())
        # Created during trusted cache construction, not at import/snapshot time.
        # This distinguishes TTL expiry from a replaced/restarted Runtime cache.
        self.instance_id = str(uuid4())
        self._clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def execute(
        self,
        request: QueryRequest,
        *,
        context: AuthorizationContext,
        metric: MetricSpecification,
        identity: MetricDataIdentity | None,
        load: Callable[[], QueryResponse],
        provenance: Callable[[], tuple[dict[str, object], ...]] = lambda: (),
    ) -> tuple[QueryResponse, MetricCacheDiagnostic]:
        """Run only after adapter authorization, catalog and source validation."""
        request = revalidate_query(request)
        context = revalidate_context(context)
        version = identity.data_version if identity is not None else None
        if not self.settings.enabled or identity is None:
            response = _validated_response(load(), request, metric)
            return response, MetricCacheDiagnostic(
                request.metric_id,
                "disabled" if not self.settings.enabled else "bypass",
                None,
                version,
                deepcopy(provenance()),
                cache_instance_id=self.instance_id,
            )
        key = sha256(
            json.dumps(
                {
                    "cache_schema": "validated-metric-v1",
                    "request": request.model_dump(mode="json"),
                    "authorization": context.model_dump(mode="json"),
                    "metric": asdict(metric),
                    "identity": asdict(identity),
                },
                separators=(",", ":"),
                allow_nan=False,
            ).encode()
        ).hexdigest()
        with self._lock:
            now = self._clock()
            prior = self._entries.get(key)
            was_expired = prior is not None and now - prior.stored_at >= self.settings.ttl_seconds
            expired = [
                candidate
                for candidate, entry in self._entries.items()
                if now - entry.stored_at >= self.settings.ttl_seconds
            ]
            for candidate in expired:
                del self._entries[candidate]
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                model = (
                    QueryMetricResponseV2
                    if isinstance(request, QueryMetricRequestV2)
                    else QueryMetricResponse
                )
                response = _validated_response(
                    model.model_validate_json(entry.response), request, metric
                )
                return response, MetricCacheDiagnostic(
                    request.metric_id,
                    "hit",
                    max(0.0, now - entry.stored_at),
                    version,
                    deepcopy(entry.provenance),
                    cache_instance_id=self.instance_id,
                )
        response = _validated_response(load(), request, metric)
        source = deepcopy(provenance())
        with self._lock:
            self._entries[key] = _Entry(response.model_dump_json(), self._clock(), source)
            self._entries.move_to_end(key)
            while len(self._entries) > self.settings.capacity:
                self._entries.popitem(last=False)
        return response, MetricCacheDiagnostic(
            request.metric_id,
            "miss",
            0.0,
            version,
            deepcopy(source),
            cache_instance_id=self.instance_id,
            miss_reason="expired" if was_expired else "not_found",
        )
