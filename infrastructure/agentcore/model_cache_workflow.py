"""Mixed creation/update supervision for a separately reviewed model/cache release.

No SDK clients or mutations occur on import. The historical completion controller
is deliberately not used: new fixed-model stacks must first be proven absent.
Existing stacks continue through DeploymentController's exact update reconciliation.
"""

import json
import os
import re
import signal
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

from botocore.exceptions import ClientError

from enterprise_analytics_agent.adapters.deployment_controller import (
    DeploymentController,
    DeploymentError,
    DeploymentTimeout,
)
from enterprise_analytics_agent.adapters.streaming_diagnostics import report_aws_failure
from enterprise_analytics_agent.retail_evaluation.operator_errors import (
    error_record as trace_error_record,
)
from enterprise_analytics_agent.ui.model_streams import StreamingReview, verify_approval


def error_record(exc: BaseException, phase: str) -> dict[str, object]:
    """Retain operation traces and complete allowlisted/redacted AWS denial fields."""
    result = trace_error_record(exc, phase)
    aws: list[dict[str, object]] = []
    report_aws_failure(exc, operation=None, number=0, diagnostic=aws.append)
    if aws:
        result["aws_errors"] = aws
    return result


def missing_stack_response(error: BaseException, name: str) -> bool:
    """ReadPool wraps SDK failures; inspect only a bounded explicit-cause chain."""
    current: BaseException | None = error
    seen: set[int] = set()
    for _ in range(8):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        if isinstance(current, ClientError):
            details = current.response.get("Error", {})
            message = str(details.get("Message", ""))
            return (
                details.get("Code") == "ValidationError"
                and re.fullmatch(
                    rf"Stack with id {re.escape(name)} does not exist", message.strip()
                )
                is not None
            )
        current = current.__cause__
    return False


class CreationDeploymentController(DeploymentController):
    """Require fresh absence, then reconcile a bounded owned CDK create process.

    Inherited deploy() validates the template byte pin and complete parameter
    inventory before acquiring the shared durable process guard. Only an actual
    CloudFormation missing-stack response establishes absence; denial or unavailable
    inspection cannot authorize creation. Both post-create proofs are injected and
    must verify complete Runtime/DEFAULT artifact, environment, policies and state.
    """

    def _absent(self, deadline: float) -> bool:
        self._check_deadline(deadline)
        try:
            self._reader(deadline).describe_stacks(StackName=self.stack_name)
        except Exception as exc:
            if missing_stack_response(exc, self.stack_name):
                return True
            raise
        return False

    def _deploy_locked[T](
        self,
        assembly: str,
        artifact_version: str,
        name: str,
        template: dict[str, Any],
        template_sha256: str,
        parameters: dict[str, str],
        verify: Callable[[float], T],
    ) -> T:
        self.directory.mkdir(parents=True, exist_ok=True)
        evidence: dict[str, Any] = {
            "schema_version": "model-cache-creation-controller-v1",
            "name": name,
            "stack_name": self.stack_name,
            "template_name": self.template_name,
            "template_sha256": template_sha256,
            "parameters": parameters,
            "started_at": datetime.now(UTC).isoformat(),
            "limits": vars(self.limits),
            "initially_absent": False,
            "accepted": False,
            "strict_checkpoint_verified": False,
            "process_started": False,
            "process_reaped": False,
            "cleanup_signals": [],
            "observations": [],
        }
        if any(
            (self.directory / f"{name}.{suffix}").exists()
            for suffix in ("controller.json", "stdout.log", "stderr.log", "outputs.json")
        ):
            raise DeploymentError("creation evidence exists; preserve the earlier attempt")
        process = None
        started = self.monotonic()
        stack_id: str | None = None
        try:
            if not self._absent(self.monotonic() + self.limits.verification_seconds):
                raise DeploymentError("reviewed new stack already exists; stop before creation")
            evidence["initially_absent"] = True
            with (
                (self.directory / f"{name}.stdout.log").open("x") as out,
                (self.directory / f"{name}.stderr.log").open("x") as err,
            ):
                self._journal(active=True)
                process = self.process_factory(
                    [
                        "infrastructure/cdk/tooling/node_modules/.bin/cdk",
                        "deploy",
                        "--app",
                        assembly,
                        self.stack_name,
                        "--parameters",
                        "ArtifactVersionId=" + artifact_version,
                        "--profile",
                        "analytics-dev",
                        "--region",
                        "us-west-2",
                        "--require-approval",
                        "never",
                        "--no-telemetry",
                        "--no-notices",
                        "--outputs-file",
                        str(self.directory / f"{name}.outputs.json"),
                    ],
                    stdout=out,
                    stderr=err,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._journal(active=True, process_group=process.pid)
                evidence.update(process_started=True, owned_process_group=process.pid)
                deadline = self.monotonic() + self.limits.deployment_seconds
                exit_deadline = deadline
                while self.monotonic() < min(deadline, exit_deadline):
                    returncode = process.poll()
                    if returncode is not None and returncode != 0:
                        raise DeploymentError(f"CDK creation failed with return code {returncode}")
                    if returncode == 0:
                        exit_deadline = min(
                            exit_deadline, self.monotonic() + self.limits.verification_seconds
                        )
                    read_deadline = min(deadline, exit_deadline)
                    if self._absent(read_deadline):
                        self.sleep(min(self.limits.poll_seconds, read_deadline - self.monotonic()))
                        continue
                    try:
                        stack = self._stack(read_deadline)
                        observed_id = stack["StackId"]
                        if stack_id is None:
                            stack_id = observed_id
                            evidence["created_stack_id"] = stack_id
                        if observed_id != stack_id:
                            raise DeploymentError("new stack identity changed during creation")
                        status = stack["StackStatus"]
                        evidence["observations"].append(
                            {"status": status, "updated_at": self._updated(stack).isoformat()}
                        )
                        if not status.endswith("_IN_PROGRESS") and status != "CREATE_COMPLETE":
                            raise DeploymentError(f"AWS creation failed or rolled back: {status}")
                        if status == "CREATE_COMPLETE" and self._matches(
                            stack, template, parameters, read_deadline
                        ):
                            proof_deadline = min(
                                deadline, self.monotonic() + self.limits.verification_seconds
                            )
                            before = self._updated(stack)
                            self._verify(verify, proof_deadline, evidence)
                            self._cleanup(process, evidence)
                            process = None
                            result = evidence["cdk_returncode"]
                            expected_signal_exit = (
                                result == -signal.SIGTERM
                                and "SIGTERM" in evidence["cleanup_signals"]
                            ) or (
                                result == -signal.SIGKILL
                                and "SIGKILL" in evidence["cleanup_signals"]
                            )
                            if result != 0 and not expected_signal_exit:
                                raise DeploymentError("CDK failed during creation proof")
                            final = self._stack(proof_deadline)
                            if (
                                final["StackId"] != stack_id
                                or self._updated(final) != before
                                or not self._matches(final, template, parameters, proof_deadline)
                            ):
                                raise DeploymentError("new stack changed during child cleanup")
                            checkpoint = self._verify(verify, proof_deadline, evidence)
                            evidence.update(accepted=True, completion="fresh_verified_aws_creation")
                            return checkpoint
                    except DeploymentError:
                        raise
                    except Exception as exc:
                        evidence["last_verification_error"] = error_record(exc, name)
                        if process is None:
                            raise DeploymentError("post-create verification unavailable") from exc
                        code = getattr(exc, "diagnostic", {}).get("aws_error_code") or (
                            getattr(exc, "response", {}).get("Error", {}).get("Code")
                        )
                        if code and ("AccessDenied" in code or "Unauthorized" in code):
                            raise DeploymentError("creation verification denied") from exc
                    remaining = min(deadline, exit_deadline) - self.monotonic()
                    if remaining > 0:
                        self.sleep(min(self.limits.poll_seconds, remaining))
                raise DeploymentTimeout("CDK/AWS creation unresolved within its budget")
        except BaseException as exc:
            evidence.update(error_type=type(exc).__name__, error=error_record(exc, name))
            raise
        finally:
            if process is not None and not self.poisoned:
                try:
                    self._cleanup(process, evidence)
                except BaseException as exc:
                    self.poisoned = True
                    evidence["cleanup_error"] = error_record(exc, name + "-cleanup")
                    if evidence["accepted"]:
                        evidence["accepted"] = False
                        raise
            evidence["elapsed_seconds"] = round(self.monotonic() - started, 6)
            evidence["finished_at"] = datetime.now(UTC).isoformat()
            with (self.directory / f"{name}.controller.json").open("x") as stream:
                stream.write(json.dumps(evidence, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())


@dataclass(frozen=True)
class TargetChange:
    """One fresh, reviewed operation; restoration never guesses a missing baseline."""

    model_key: str
    operation: Literal["create", "update"]
    baseline_stack_id: str | None = None

    def __post_init__(self) -> None:
        if self.operation not in {"create", "update"}:
            raise ValueError("only reviewed creation or update actions are supported")
        prefix = (
            "arn:aws:cloudformation:us-west-2:453711491609:stack/"
            f"enterprise-analytics-stream-{self.model_key}/"
        )
        if self.operation == "update" and (
            not self.baseline_stack_id or not self.baseline_stack_id.startswith(prefix)
        ):
            raise ValueError("updates require the exact scoped retained baseline StackId")
        if self.operation == "create" and self.baseline_stack_id is not None:
            raise ValueError("creations require a proven absent baseline")


class MixedBoundaries(Protocol):
    def lease(self) -> AbstractContextManager[None]: ...
    def preflight(self) -> dict[str, Any]: ...
    def upload(self) -> str: ...
    def deploy(self, change: TargetChange, version: str) -> dict[str, Any]: ...
    def validate_releases(self, proofs: list[dict[str, Any]]) -> None: ...
    def evaluate(self, proofs: list[dict[str, Any]]) -> dict[str, Any]: ...
    def safe_to_restore(self, attempted: list[TargetChange]) -> bool: ...
    def restore(self, change: TargetChange) -> dict[str, Any]: ...
    def cleanup_smoke(self) -> dict[str, Any]: ...
    def collect_failure(self, attempted: list[TargetChange]) -> None: ...


def _write_new(path: Path, value: object) -> None:
    def encode(item: object) -> str:
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError(f"Unsupported evidence type: {type(item).__name__}")

    # Serialize before opening the final path; never leave an empty evidence file.
    text = json.dumps(value, indent=2, default=encode) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


class ModelCacheWorkflow:
    """Durable mixed deployment intents and mandatory restoration on systemic failure.

    Model-specific failures belong in evaluate()'s per-model report, which may
    return partial acceptance without throwing. Systemic errors/interruption stop
    ordinary dispatch and restore every attempted target in reverse order. The
    boundary must restore updates to their captured baseline and delete creations
    only after confirming the exact operation-created StackId. No retry, budget
    reset or historical completion workflow is introduced here.
    """

    def __init__(
        self,
        review: StreamingReview,
        preparation_sha256: str,
        changes: tuple[TargetChange, ...],
        output: Path,
        claim: Path,
        approval: object,
        boundaries: MixedBoundaries,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if {change.model_key for change in changes} != {
            target.model_key for target in review.targets
        } or len(changes) != len(review.targets):
            raise ValueError("fresh action inventory must match every reviewed target once")
        self.review, self.preparation_sha256 = review, preparation_sha256
        self.changes, self.output, self.claim = changes, output, claim
        self.approval, self.boundaries, self.now = approval, boundaries, now

    def _evidence(self, name: str, value: object) -> None:
        try:
            _write_new(self.output / name, value)
        except Exception:
            # Diagnostic I/O must not replace primary failure or prevent cleanup.
            pass

    def run(self) -> dict[str, Any]:
        verify_approval(self.review, self.approval, now=self.now())
        if (
            not isinstance(self.approval, dict)
            or self.approval.get("preparation_sha256") != self.preparation_sha256
        ):
            raise ValueError("approval must bind the exact mixed deployment preparation")
        # Ten bounded deploys, possible reverse restoration, model checks, source
        # reads and both TTL windows must fit without extending the reviewed expiry.
        if self.now() + timedelta(hours=10) >= self.review.expires_at:
            raise ValueError("insufficient reviewed time for validation and mandatory cleanup")
        self.output.mkdir(parents=True, exist_ok=False)
        attempted: list[TargetChange] = []
        restored: list[dict[str, Any]] = []
        try:
            with self.boundaries.lease():
                _write_new(self.output / "preflight.json", self.boundaries.preflight())
                _write_new(
                    self.claim,
                    {
                        "review_sha256": self.review.sha256,
                        "preparation_sha256": self.preparation_sha256,
                        "at": self.now(),
                        "output": str(self.output),
                    },
                )
                version = self.boundaries.upload()
                proofs = []
                for change in self.changes:
                    _write_new(
                        self.output / f"deploy-{change.model_key}.intent.json",
                        {
                            "model_key": change.model_key,
                            "operation": change.operation,
                            "baseline_stack_id": change.baseline_stack_id,
                            "artifact_version_id": version,
                            "at": self.now(),
                        },
                    )
                    attempted.append(change)
                    proofs.append(self.boundaries.deploy(change, version))
                self.boundaries.validate_releases(proofs)
                _write_new(self.output / "releases.actual.json", proofs)
            accepted = self.boundaries.evaluate(proofs)
            if accepted.get("status") not in {"accepted", "partially_accepted"}:
                raise DeploymentError("evaluation did not provide an accepted validation outcome")
            _write_new(self.output / "outcome.json", accepted)
            return accepted
        except BaseException as primary:
            self._evidence("primary-error.json", error_record(primary, "model-cache-workflow"))
            # Capture failed stack events before restoration can replace a
            # template or delete an operation-created stack. Diagnostics remain
            # bounded and cannot replace the original failure or prevent cleanup.
            try:
                self.boundaries.collect_failure(attempted)
            except BaseException as diagnostic:
                self._evidence(
                    "diagnostic-error.json", error_record(diagnostic, "model-cache-diagnostics")
                )
            complete = not attempted
            if attempted:
                try:
                    with self.boundaries.lease():
                        if not self.boundaries.safe_to_restore(attempted):
                            raise DeploymentError("restoration blocked by unresolved deployment")
                        target_errors = []
                        for change in reversed(attempted):
                            try:
                                restored.append(self.boundaries.restore(change))
                            except BaseException as target_error:
                                target_errors.append(
                                    {
                                        "model_key": change.model_key,
                                        "error": error_record(target_error, "restore-target"),
                                    }
                                )
                        if target_errors:
                            self._evidence("restoration-target-errors.json", target_errors)
                            raise DeploymentError(
                                "At least one target remains unrestored; inspect retained errors"
                            )
                    smoke = self.boundaries.cleanup_smoke()
                    _write_new(self.output / "protected-cleanup.json", smoke)
                    complete = True
                except BaseException as secondary:
                    self._evidence(
                        "restoration-error.json",
                        error_record(secondary, "model-cache-restoration"),
                    )
            self._evidence(
                "outcome.json",
                {
                    "status": "failed-restored" if complete else "failed-restoration-required",
                    "attempted": [change.model_key for change in attempted],
                    "restored": restored,
                    "preserve_claim": True,
                },
            )
            raise
