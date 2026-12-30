"""Server-owned fixed-case authorization for a validation-only live allowance.

Browser input contains no case ID or purpose. A reviewed plan defines every allowed
question/model/mode and its prerequisites; durable claims cannot be replayed or
transferred to another case. Import/construction creates no client or ledger.
"""

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from enterprise_analytics_agent.hosting.config import RuntimeSettings
from enterprise_analytics_agent.retail_evaluation.judge import judge_response
from enterprise_analytics_agent.retail_evaluation.models import GoldenCase, RetailCase
from enterprise_analytics_agent.ui.models import AskRequest, UiError, UiResult


class ValidationCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,90}$")]
    model_key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,19}$")]
    mode: Literal["local_agent", "live"]
    phase: Literal["aws_q18", "aws_all_five", "local_q18", "cache"]
    case: RetailCase
    golden: GoldenCase
    depends_on: tuple[str, ...] = ()
    cache_expectation: Literal["miss", "hit", "expired", "changed"] | None = None
    cache_anchor: str | None = None
    minimum_wait_seconds: Annotated[int, Field(ge=0, le=600)] = 0

    @model_validator(mode="after")
    def coherent_case(self) -> Self:
        if self.case.kind != "metric" or self.case.id != self.golden.case_id:
            raise ValueError("Live validation requires a complete metric case and matching golden")
        if (self.phase == "cache") != (self.cache_expectation is not None):
            raise ValueError("Only cache cases carry cache expectations")
        if self.cache_expectation in ("hit", "expired", "changed") and not self.cache_anchor:
            raise ValueError("Cache hit/expiry proof requires a prior miss anchor")
        if self.minimum_wait_seconds and self.cache_expectation != "expired":
            raise ValueError("Only an expiry case may require waiting")
        return self


class ValidationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["workbench-cache-validation-v1"] = "workbench-cache-validation-v1"
    canonical_manifest_sha256: Literal[
        "99e9115edc990decf5b15e5de1ad693772e3bd03ec6767b880ebbdd4135b8797"
    ] = "99e9115edc990decf5b15e5de1ad693772e3bd03ec6767b880ebbdd4135b8797"
    cases: Annotated[tuple[ValidationCase, ...], Field(min_length=1, max_length=38)]

    @model_validator(mode="after")
    def ordered_dependencies(self) -> Self:
        previous: dict[str, ValidationCase] = {}
        for item in self.cases:
            if item.case_id in previous or any(key not in previous for key in item.depends_on):
                raise ValueError("Validation cases must be unique with earlier prerequisites")
            if item.cache_anchor is not None:
                anchor = previous.get(item.cache_anchor)
                if anchor is None or (anchor.model_key, anchor.mode) != (item.model_key, item.mode):
                    raise ValueError(
                        "A cache anchor must be an earlier case in the same mode/model"
                    )
                same_query = item.case.expected_queries == anchor.case.expected_queries
                if item.cache_expectation == "changed" and same_query:
                    raise ValueError("A changed-request case must actually change the query")
                if item.cache_expectation != "changed" and not same_query:
                    raise ValueError("A cache hit/expiry must use the complete identical query")
                if anchor.cache_expectation != "miss":
                    raise ValueError("A cache anchor must require a cold miss")
            previous[item.case_id] = item
        return self

    @property
    def sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True).encode()
        ).hexdigest()


def validate_deployment_allocation(plan: ValidationPlan, model_keys: set[str]) -> None:
    """Enforce the approved 20 AWS + 10 Local + 8 cache allocation, not just totals."""
    expected = {("live", "aws_q18"), ("live", "aws_all_five"), ("local_agent", "local_q18")}
    if len(model_keys) != 10 or len(plan.cases) != 38:
        raise ValueError("Deployment validation requires ten models and exactly 38 cases")
    if {item.model_key for item in plan.cases} != model_keys:
        raise ValueError("Validation must cover the exact selected model identities")
    for key in model_keys:
        own = [item for item in plan.cases if item.model_key == key and item.phase != "cache"]
        if len(own) != 3 or {(item.mode, item.phase) for item in own} != expected:
            raise ValueError("Each model needs AWS Q18, AWS all-five and Local Q18 exactly once")
        first = next(item for item in own if item.phase == "aws_q18")
        second = next(item for item in own if item.phase == "aws_all_five")
        local = next(item for item in own if item.phase == "local_q18")
        if first.case_id not in second.depends_on or not {first.case_id, second.case_id} <= set(
            local.depends_on
        ):
            raise ValueError("Local acceptance must follow both successful AWS acceptance cases")
    cache = [item for item in plan.cases if item.phase == "cache"]
    if len(cache) != 8 or any(item.model_key != "nova-lite" for item in cache):
        raise ValueError("The eight fixed cache checks must use the reviewed Nova target")
    for mode in ("live", "local_agent"):
        own = [item for item in cache if item.mode == mode]
        if len(own) != 4 or {item.cache_expectation for item in own} != {
            "miss",
            "hit",
            "expired",
            "changed",
        }:
            raise ValueError("Each mode requires cache miss, hit, expiry and changed-request proof")
        expiry = next(item for item in own if item.cache_expectation == "expired")
        if expiry.minimum_wait_seconds < 305:
            raise ValueError("The 300-second cache expiry needs its reviewed 305-second wait")


def _write_new(path: Path, value: object) -> None:
    payload = json.dumps(value, indent=2, allow_nan=False) + "\n"
    if path.resolve() != path:
        raise UiError("Validation evidence must use unaliased local files")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # Hard-link publication is atomic and refuses to replace an existing
        # claim/receipt. The evaluator never sees an empty/partial final file.
        os.link(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


class ValidationCampaign:
    def __init__(
        self,
        root: Path,
        *,
        campaign_id: str,
        review_sha256: str,
        plan_path: Path,
        plan_sha256: str,
        ordinary_limit: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.root, self.plan_path = root.resolve(), plan_path.resolve()
        self.plan_sha256, self.review_sha256, self.now = plan_sha256, review_sha256, now
        self.directory = (
            self.root / "artifacts/bedrock-streaming" / campaign_id / "validation-cases"
        )
        self.plan = self._plan()
        if len(self.plan.cases) != ordinary_limit:
            raise UiError("The validation plan must account for every ordinary slot")

    def _plan(self) -> ValidationPlan:
        if not self.plan_path.is_relative_to(self.root):
            raise UiError("The reviewed validation plan must remain inside this checkout")
        plan = ValidationPlan.model_validate_json(self.plan_path.read_bytes())
        if plan.sha256 != self.plan_sha256:
            raise UiError("The validation plan differs from the reviewed binding")
        return plan

    def _receipt(self, case_id: str) -> dict[str, object]:
        path = self.directory / f"{case_id}.result.json"
        if not path.is_file() or path.is_symlink():
            raise UiError("A required validation result is missing or unresolved")
        value = json.loads(path.read_bytes())
        claim_path = self.directory / f"{case_id}.claim.json"
        if not claim_path.is_file() or claim_path.is_symlink():
            raise UiError("A validation result has no corresponding immutable claim")
        claim = json.loads(claim_path.read_bytes())
        if (
            not isinstance(value, dict)
            or not isinstance(claim, dict)
            or value.get("review_sha256") != self.review_sha256
            or value.get("plan_sha256") != self.plan_sha256
            or value.get("case_id") != case_id
            or claim.get("review_sha256") != self.review_sha256
            or claim.get("plan_sha256") != self.plan_sha256
            or claim.get("case_id") != case_id
            or not value.get("request_id")
            or value.get("request_id") != claim.get("request_id")
        ):
            raise UiError("A validation receipt has a different scope")
        return value

    def select(self, request: AskRequest, model_key: str) -> ValidationCase:
        self._plan()  # Fresh local binding check; no SDK or quota mutation.
        for item in self.plan.cases:
            claim_path = self.directory / f"{item.case_id}.claim.json"
            if claim_path.exists():
                if claim_path.is_symlink():
                    raise UiError("Validation claims must use unaliased files")
                claim = json.loads(claim_path.read_bytes())
                if not isinstance(claim, dict) or (
                    claim.get("review_sha256") != self.review_sha256
                    or claim.get("plan_sha256") != self.plan_sha256
                    or claim.get("case_id") != item.case_id
                ):
                    raise UiError("A validation claim has a different reviewed scope")
                if claim.get("request_id") == str(request.request_id):
                    raise UiError("A validation request ID cannot be replayed")
        candidates = [
            item
            for item in self.plan.cases
            if item.model_key == model_key and item.mode == request.mode
        ]
        next_case = next(
            (
                item
                for item in candidates
                if not (self.directory / f"{item.case_id}.claim.json").exists()
            ),
            None,
        )
        if next_case is None or request.question != next_case.case.question:
            raise UiError("Only the next exact reviewed validation question is authorized")
        for dependency in next_case.depends_on:
            if self._receipt(dependency).get("passed") is not True:
                raise UiError("A required earlier validation case did not pass")
        if next_case.minimum_wait_seconds:
            anchor = self._receipt(str(next_case.cache_anchor))
            finished = datetime.fromisoformat(str(anchor["finished_at"]))
            if (self.now() - finished).total_seconds() < next_case.minimum_wait_seconds:
                raise UiError("Wait for the reviewed cache TTL interval; no call was sent")
        return next_case

    def next_question(self, model_key: str, mode: str) -> str | None:
        """Status only; completing/skipping cases never creates a manual allowance."""
        self._plan()
        return next(
            (
                item.case.question
                for item in self.plan.cases
                if item.model_key == model_key
                and item.mode == mode
                and not (self.directory / f"{item.case_id}.claim.json").exists()
            ),
            None,
        )

    @contextmanager
    def attempt(self, request: AskRequest, model_key: str) -> Iterator["ValidationAttempt"]:
        case = self.select(request, model_key)
        _write_new(
            self.directory / f"{case.case_id}.claim.json",
            {
                "case_id": case.case_id,
                "request_id": str(request.request_id),
                "review_sha256": self.review_sha256,
                "plan_sha256": self.plan_sha256,
                "claimed_at": self.now().isoformat(),
            },
        )
        attempt = ValidationAttempt(self, case, str(request.request_id))
        try:
            yield attempt
        except BaseException as exc:
            if not attempt.finished:
                try:
                    attempt.save(False, [type(exc).__name__], None)
                except OSError:
                    pass  # Original invocation/cleanup error always remains primary.
            raise
        else:
            if not attempt.finished:
                attempt.save(False, ["incomplete validation operation"], None)
                raise UiError("The validation operation did not produce complete evidence")


class ValidationAttempt:
    def __init__(self, campaign: ValidationCampaign, case: ValidationCase, request_id: str) -> None:
        self.campaign, self.case, self.request_id = campaign, case, request_id
        self.finished = False

    def finish(self, result: UiResult, settings: RuntimeSettings) -> bool:
        judged = judge_response(
            self.case.case,
            self.case.golden,
            result.response,
            settings,
            raw_response=result.response.model_dump(mode="json"),
        )
        reasons = list(judged.reasons)
        traces = [
            value.get("streaming_model_calls")
            for value in result.metadata
            if "streaming_model_calls" in value
        ]
        calls = traces[0] if len(traces) == 1 else None
        diagnostic = result.response.diagnostics
        if (
            not isinstance(calls, list)
            or not 1 <= diagnostic.model_calls <= 6
            or len(calls) != diagnostic.model_calls
            or any(
                not isinstance(call, dict)
                or call.get("status") != "returned"
                or call.get("usage_complete") is not True
                or call.get("number") != index
                or type(call.get("input_tokens")) is not int
                or type(call.get("output_tokens")) is not int
                for index, call in enumerate(calls, 1)
            )
        ):
            reasons.append("The complete counted model-call trace is missing or invalid")
        elif (
            sum(call["input_tokens"] for call in calls) != diagnostic.input_tokens
            or sum(call["output_tokens"] for call in calls) != diagnostic.output_tokens
        ):
            reasons.append("Model-call trace usage differs from response accounting")
        if result.mode != self.case.mode or result.presentation_status != "streamed":
            reasons.append("The reviewed mode/provider-word stream did not pass")
        records = result.response.diagnostics.metric_cache
        if self.case.cache_expectation:
            if self.case.mode == "live" and self._session(result) is None:
                reasons.append("AWS cache evidence requires a confirmed server-owned session")
            wanted = "hit" if self.case.cache_expectation == "hit" else "miss"
            if len(records) != 1 or records[0].get("status") != wanted:
                reasons.append("The metric cache status differs from the reviewed expectation")
            elif (
                self.case.cache_expectation == "expired"
                and records[0].get("miss_reason") != "expired"
            ):
                reasons.append("A new process/cold miss is not proof of TTL expiry")
            if len(records) == 1 and (
                records[0].get("metric_id") != self.case.case.expected_queries[0].metric_id
                or records[0].get("data_version") != settings.dataset_version
            ):
                reasons.append("The cache result has a different metric or source version")
            if (
                self.case.mode == "live"
                and self.case.cache_expectation == "hit"
                and any(
                    item.get("operation") == "query_metric"
                    for item in result.response.diagnostics.athena
                )
            ):
                reasons.append("The cached metric executed a new Athena query")
            if self.case.cache_anchor:
                anchor = self.campaign._receipt(self.case.cache_anchor)
                previous = anchor.get("cache")
                if (
                    not isinstance(previous, list)
                    or len(previous) != 1
                    or len(records) != 1
                    or not isinstance(previous[0], dict)
                    or not records[0].get("cache_instance_id")
                    or records[0].get("cache_instance_id") != previous[0].get("cache_instance_id")
                ):
                    reasons.append("Cache reuse/expiry must use the same actual process cache")
                if self.case.mode == "live" and (
                    anchor.get("runtime_session") is None
                    or self._session(result) is None
                    or anchor.get("runtime_session") != self._session(result)
                ):
                    reasons.append("AWS cache proof used a different reviewed Runtime session")
        self.save(not reasons, reasons, result)
        return not reasons

    @staticmethod
    def _session(result: UiResult) -> object:
        values = [item["runtime_session"] for item in result.metadata if "runtime_session" in item]
        # Age/reused vary; identity hashes are stable and server owned.
        if len(values) == 1 and isinstance(values[0], dict):
            if values[0].get("session_id_confirmed") is not True or any(
                not isinstance(values[0].get(key), str)
                or len(values[0][key]) != 64
                or any(character not in "0123456789abcdef" for character in values[0][key])
                for key in ("session_sha256", "binding_sha256")
            ):
                return None
            return {key: values[0].get(key) for key in ("session_sha256", "binding_sha256")}
        return None

    def save(self, passed: bool, reasons: list[str], result: UiResult | None) -> None:
        _write_new(
            self.campaign.directory / f"{self.case.case_id}.result.json",
            {
                "case_id": self.case.case_id,
                "request_id": self.request_id,
                "review_sha256": self.campaign.review_sha256,
                "plan_sha256": self.campaign.plan_sha256,
                "passed": passed,
                "reasons": reasons,
                "finished_at": self.campaign.now().isoformat(),
                "cache": list(result.response.diagnostics.metric_cache) if result else [],
                "runtime_session": self._session(result) if result else None,
                "result": result.model_dump(mode="json") if result else None,
            },
        )
        self.finished = True
