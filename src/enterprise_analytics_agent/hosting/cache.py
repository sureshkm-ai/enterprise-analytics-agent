"""Optional process-lifetime cache from trusted deployment environment settings."""

import os
from threading import Lock

from enterprise_analytics_agent.metric_cache import MetricCacheSettings, MetricResultCache

_lock = Lock()
_cache: MetricResultCache | None = None


def runtime_metric_cache() -> MetricResultCache | None:
    """Keep cache lifetime independent of per-invocation agent/client construction.

    No SDK or credential work occurs here. A changed configuration replaces the
    one bounded cache; disabling it drops the old entries. Defaults stay off.
    """
    global _cache
    settings = MetricCacheSettings.model_validate_json(
        os.environ.get("ANALYTICS_METRIC_CACHE", "{}")
    )
    with _lock:
        if not settings.enabled:
            _cache = None
        elif _cache is None or _cache.settings != settings:
            _cache = MetricResultCache(settings)
        return _cache
