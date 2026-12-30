"""Opt-in server-owned Runtime affinity without retaining question/history state.

AgentCore isolates process memory per session. A reviewed affinity window allows
independent questions from the same authenticated operator and exact target to
reach its metric cache. This mapping is not authorization and is never populated
from browser arguments. It creates no SDK clients or calls.
"""

import hashlib
import json
import math
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Annotated, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterprise_analytics_agent.contracts import AuthorizationContext
from enterprise_analytics_agent.ui.models import UiError


class RuntimeSessionReuseSettings(BaseModel):
    """Trusted, review-bound limits; shorter than the verified Runtime lifecycle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    idle_seconds: Annotated[int, Field(strict=True, ge=1, le=900)] = 540
    max_lifetime_seconds: Annotated[int, Field(strict=True, ge=301, le=1800)] = 1740
    capacity: Annotated[int, Field(strict=True, ge=1, le=128)] = 32

    @model_validator(mode="after")
    def idle_within_lifetime(self) -> Self:
        if self.idle_seconds >= self.max_lifetime_seconds:
            raise ValueError("Session reuse idle limit must be shorter than its lifetime")
        return self


@dataclass(frozen=True)
class RuntimeSessionBinding:
    """Only fresh STS identity and trusted reviewed application scope belong here."""

    caller_account: str
    caller_arn: str
    caller_user_id: str
    authorization: AuthorizationContext
    campaign_id: str
    review_sha256: str
    model_key: str
    runtime_arn: str
    runtime_version: str
    artifact_sha256: str
    artifact_version_id: str
    configuration_sha256: str

    def _encoded(self, *, slot: bool = False) -> bytes:
        value: dict[str, object] = {
            "caller_account": self.caller_account,
            "caller_arn": self.caller_arn,
            "caller_user_id": self.caller_user_id,
            "model_key": self.model_key,
        }
        if not slot:
            value.update(
                authorization=self.authorization.model_dump(mode="json"),
                campaign_id=self.campaign_id,
                review_sha256=self.review_sha256,
                runtime_arn=self.runtime_arn,
                runtime_version=self.runtime_version,
                artifact_sha256=self.artifact_sha256,
                artifact_version_id=self.artifact_version_id,
                configuration_sha256=self.configuration_sha256,
            )
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    @property
    def slot(self) -> str:
        # One current binding per authenticated caller/model. Changing scope,
        # campaign or release replaces it, even if a later request changes back.
        return hashlib.sha256(self._encoded(slot=True)).hexdigest()

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self._encoded()).hexdigest()

    def __post_init__(self) -> None:
        values = (
            self.caller_account,
            self.caller_arn,
            self.caller_user_id,
            self.campaign_id,
            self.review_sha256,
            self.model_key,
            self.runtime_arn,
            self.runtime_version,
            self.artifact_sha256,
            self.artifact_version_id,
            self.configuration_sha256,
        )
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise UiError("A reusable Runtime session requires a complete trusted binding.")
        # Frozen contracts can still arrive through unchecked model_copy paths.
        scope = AuthorizationContext.model_validate(self.authorization.model_dump())
        if (
            not scope.principal_id.strip()
            or not scope.tenant_id.strip()
            or not scope.allowed_regions
            or any(not region.strip() for region in scope.allowed_regions)
        ):
            raise UiError("A reusable Runtime session requires a nonempty trusted scope.")


@dataclass(frozen=True)
class RuntimeSessionChoice:
    session_id: str
    binding_sha256: str
    reused: bool
    age_seconds: float

    def diagnostic(self) -> dict[str, object]:
        """Correlate reuse without publishing caller identity or a usable session ID."""
        return {
            "session_sha256": hashlib.sha256(self.session_id.encode()).hexdigest(),
            "binding_sha256": self.binding_sha256,
            "reused": self.reused,
            "age_seconds": self.age_seconds,
        }


@dataclass
class _Session:
    session_id: str
    binding_sha256: str
    created_at: float
    last_completed_at: float
    active: bool = False


class RuntimeSessionManager:
    """A bounded per-process affinity map; active workers retain exclusive leases.

    Any exceptional invocation/stream exit retires its mapping. This neither
    retries the question nor clears a failed/pending durable attempt. Expiration
    or local eviction never calls StopRuntimeSession or mutates AWS resources.
    """

    def __init__(
        self,
        settings: RuntimeSessionReuseSettings,
        *,
        clock: Callable[[], float] = time.monotonic,
        new_id: Callable[[], str] = lambda: str(uuid4()),
    ) -> None:
        self.settings = RuntimeSessionReuseSettings.model_validate(settings.model_dump())
        self.clock, self.new_id = clock, new_id
        self._lock = Lock()
        self._sessions: OrderedDict[str, _Session] = OrderedDict()

    @contextmanager
    def lease(
        self, binding: RuntimeSessionBinding, *, minimum_remaining_seconds: float = 300.0
    ) -> Iterator[RuntimeSessionChoice]:
        if (
            not math.isfinite(minimum_remaining_seconds)
            or minimum_remaining_seconds <= 0
            or minimum_remaining_seconds >= self.settings.max_lifetime_seconds
        ):
            raise UiError("Session reuse cannot cover the bounded Runtime request timeout.")
        with self._lock:
            now, slot = self.clock(), binding.slot
            entry = self._sessions.get(slot)
            if entry is not None and entry.active:
                raise UiError("The server-owned Runtime session still has an active request.")
            for key, old in list(self._sessions.items()):
                if not old.active and (
                    now - old.last_completed_at >= self.settings.idle_seconds
                    or now - old.created_at + minimum_remaining_seconds
                    >= self.settings.max_lifetime_seconds
                ):
                    del self._sessions[key]
            entry = self._sessions.get(slot)
            reused = entry is not None and entry.binding_sha256 == binding.sha256
            if not reused:
                if entry is not None:
                    del self._sessions[slot]
                while len(self._sessions) >= self.settings.capacity:
                    available = next(
                        (key for key, value in self._sessions.items() if not value.active), None
                    )
                    if available is None:
                        raise UiError("All reviewed Runtime session slots are occupied.")
                    del self._sessions[available]
                identifier = self.new_id()
                if (
                    not isinstance(identifier, str)
                    or re.fullmatch(r"[A-Za-z0-9_-]{33,256}", identifier) is None
                ):
                    raise UiError("The server generated an invalid Runtime session identifier.")
                entry = _Session(identifier, binding.sha256, now, now)
                self._sessions[slot] = entry
            assert entry is not None
            entry.active = True
            self._sessions.move_to_end(slot)
            choice = RuntimeSessionChoice(
                entry.session_id, binding.sha256, reused, max(0.0, now - entry.created_at)
            )
        try:
            yield choice
        except BaseException:
            with self._lock:
                if self._sessions.get(slot) is entry:
                    del self._sessions[slot]
            raise
        else:
            with self._lock:
                entry.active = False
                entry.last_completed_at = self.clock()
