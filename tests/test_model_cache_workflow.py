"""Mixed model deployment and exact create reconciliation without SDK clients."""

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from test_deployment_controller import Clock, Process

from enterprise_analytics_agent.adapters.deployment_controller import (
    DeploymentError,
    DeploymentLimits,
    DeploymentTimeout,
)
from enterprise_analytics_agent.ui.model_streams import StreamingReview
from enterprise_analytics_agent.ui.models import UiError
from infrastructure.agentcore.model_cache_workflow import (
    CreationDeploymentController,
    ModelCacheWorkflow,
    TargetChange,
    _write_new,
)

STACK = "enterprise-analytics-stream-new-test"
ROLE = "arn:aws:iam::453711491609:role/cdk-hnb659fds-cfn-exec-role-453711491609-us-west-2"
STAMP = datetime(2026, 12, 30, tzinfo=UTC)
TEMPLATE: dict[str, Any] = {
    "Parameters": {"ArtifactVersionId": {"Type": "String"}},
    "Resources": {"Runtime": {"Type": "AWS::BedrockAgentCore::Runtime"}},
}


@pytest.fixture(autouse=True)
def no_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> Any:
        pytest.fail("offline controller/workflow verification must not create SDK clients")

    monkeypatch.setattr(boto3, "Session", forbidden)
    monkeypatch.setattr(boto3, "client", forbidden)


def created(**changes: Any) -> dict[str, Any]:
    return {
        "StackName": STACK,
        "StackId": f"arn:aws:cloudformation:us-west-2:453711491609:stack/{STACK}/new-id",
        "StackStatus": "CREATE_COMPLETE",
        "RoleARN": ROLE,
        "CreationTime": STAMP,
        "Parameters": [{"ParameterKey": "ArtifactVersionId", "ParameterValue": "actual-version"}],
        "template": deepcopy(TEMPLATE),
        **changes,
    }


@dataclass
class CloudFormation:
    states: list[dict[str, Any] | None]
    calls: int = 0
    current: dict[str, Any] = field(default_factory=dict)
    failure: Exception | None = None

    def describe_stacks(self, *, StackName: str) -> dict[str, Any]:
        assert StackName == STACK
        if self.failure:
            raise self.failure
        state = self.states[min(self.calls, len(self.states) - 1)]
        self.calls += 1
        if state is None:
            raise ClientError(
                {
                    "Error": {
                        "Code": "ValidationError",
                        "Message": f"Stack with id {STACK} does not exist",
                    }
                },
                "DescribeStacks",
            )
        self.current = state
        return {"Stacks": [{key: value for key, value in state.items() if key != "template"}]}

    def get_template(self, *, StackName: str, TemplateStage: str) -> dict[str, Any]:
        assert StackName == STACK and TemplateStage == "Original"
        return {"TemplateBody": deepcopy(self.current["template"])}


@dataclass
class Creation:
    root: Path
    cfn: CloudFormation
    clock: Clock = field(default_factory=Clock)
    child: Process = field(init=False)
    commands: list[list[str]] = field(default_factory=list)
    proof_error: BaseException | None = None
    proofs: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.child = Process(self.clock)
        (self.root / "assembly").mkdir()
        (self.root / "assembly" / f"{STACK}.template.json").write_text(json.dumps(TEMPLATE))

    def launch(self, command: list[str], **kwargs: Any) -> Process:
        assert kwargs["start_new_session"] and command[4] == STACK
        assert command[command.index("--profile") + 1] == "analytics-dev"
        assert command[command.index("--region") + 1] == "us-west-2"
        assert command[command.index("--parameters") + 1] == "ArtifactVersionId=actual-version"
        kwargs["stdout"].write("retained stdout\n")
        kwargs["stderr"].write("retained stderr\n")
        self.commands.append(command)
        return self.child

    def verify(self, deadline: float) -> dict[str, Any]:
        self.proofs.append(deadline)
        if self.proof_error:
            raise self.proof_error
        # This authored proof represents the real callback's exact code/config,
        # Runtime+DEFAULT versions, inbound policies, query trust and retention.
        return {"full_checkpoint": True, "cache": {"enabled": True, "ttl_seconds": 300}}

    def controller(self) -> CreationDeploymentController:
        return CreationDeploymentController(
            self.root / "operation",
            self.cfn,
            lock_path=self.root / "controller.lock",
            stack_name=STACK,
            template_name=f"{STACK}.template.json",
            expected_execution_role=ROLE,
            process_factory=self.launch,
            signal_group=self.child.signal,
            group_exists=lambda pid: self.child.returncode is None,
            monotonic=self.clock.now,
            sleep=self.clock.sleep,
            limits=DeploymentLimits(
                deployment_seconds=12,
                settle_seconds=9,
                verification_seconds=6,
                cleanup_seconds=2,
                poll_seconds=3,
            ),
        )

    def run(self, *, pin: str | None = None) -> dict[str, Any]:
        return self.controller().deploy(
            str(self.root / "assembly"),
            "actual-version",
            "create",
            self.verify,
            template_sha256=pin,
        )


def test_new_stack_stalled_cdk_requires_absence_exact_cfn_and_two_full_proofs(
    tmp_path: Path,
) -> None:
    harness = Creation(tmp_path, CloudFormation([None, created()]))
    proof = harness.run()
    assert proof["full_checkpoint"] is True and len(harness.proofs) == 2
    assert len(harness.commands) == 1
    assert harness.child.returncode is not None
    evidence = json.loads((tmp_path / "operation/create.controller.json").read_text())
    assert evidence["initially_absent"] and evidence["accepted"]
    assert evidence["completion"] == "fresh_verified_aws_creation"
    assert evidence["strict_checkpoint_verified"] and evidence["process_reaped"]
    assert evidence["created_stack_id"].endswith("/new-id")
    assert (tmp_path / "operation/create.stdout.log").read_text() == "retained stdout\n"


def test_existing_stack_cannot_be_reclassified_as_creation(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([created()]))
    with pytest.raises(DeploymentError, match="already exists"):
        harness.run()
    assert not harness.commands and not harness.proofs


def test_creation_inspection_denial_is_not_absence(tmp_path: Path) -> None:
    failure = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "full denial evidence"}}, "DescribeStacks"
    )
    harness = Creation(tmp_path, CloudFormation([None], failure=failure))
    with pytest.raises(ClientError) as caught:
        harness.run()
    assert caught.value is failure and not harness.commands
    evidence = json.loads((tmp_path / "operation/create.controller.json").read_text())
    assert evidence["accepted"] is False
    assert "full denial evidence" in json.dumps(evidence)


@pytest.mark.parametrize(
    "changes",
    [{"StackStatus": "ROLLBACK_COMPLETE"}, {"RoleARN": "wrong-role"}],
)
def test_new_stack_failure_or_wrong_execution_role_never_passes(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    harness = Creation(tmp_path, CloudFormation([None, created(**changes)]))
    with pytest.raises(DeploymentError):
        harness.run()
    assert not harness.proofs and harness.child.returncode is not None


@pytest.mark.parametrize("wrong", ["template", "parameters", "runtime"])
def test_creation_ready_alone_does_not_replace_complete_matching_proof(
    tmp_path: Path, wrong: str
) -> None:
    state = created()
    if wrong == "template":
        state["template"] = {"Resources": {}}
    elif wrong == "parameters":
        state["Parameters"][0]["ParameterValue"] = "wrong-version"
    harness = Creation(tmp_path, CloudFormation([None, state]))
    if wrong == "runtime":
        harness.proof_error = ValueError("exact Runtime environment differs")
    with pytest.raises(DeploymentTimeout):
        harness.run()
    assert harness.child.returncode is not None
    assert not json.loads((tmp_path / "operation/create.controller.json").read_text())["accepted"]


def test_never_created_stack_is_bounded_and_owned_process_is_reaped(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([None]))
    with pytest.raises(DeploymentTimeout):
        harness.run()
    assert harness.clock.value <= 12 and harness.child.returncode is not None


def test_creation_template_pin_precedes_any_aws_or_process_work(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([None]))
    with pytest.raises(DeploymentError, match="SHA-256"):
        harness.run(pin="0" * 64)
    assert harness.cfn.calls == 0 and not harness.commands
    actual = hashlib.sha256(
        (tmp_path / "assembly" / f"{STACK}.template.json").read_bytes()
    ).hexdigest()
    assert actual != "0" * 64


def test_creation_interruption_preserves_original_error_and_process_guard(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([None, created()]))
    harness.proof_error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        harness.run()
    assert harness.child.returncode is not None
    assert json.loads((tmp_path / "controller.lock").read_text())["active"] is False
    assert not json.loads((tmp_path / "operation/create.controller.json").read_text())["accepted"]


def test_new_stack_replacement_during_cleanup_is_rejected(tmp_path: Path) -> None:
    harness = Creation(
        tmp_path,
        CloudFormation(
            [None, created(), created(), created(StackId=created()["StackId"] + "-replaced")]
        ),
    )
    with pytest.raises(DeploymentError, match="changed during child cleanup"):
        harness.run()
    assert len(harness.proofs) == 1 and harness.child.returncode is not None


def test_retained_active_process_guard_prevents_another_creation(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([None]))
    (tmp_path / "controller.lock").write_text(json.dumps({"active": True, "process_group": 1234}))
    with pytest.raises(DeploymentError, match="unresolved"):
        harness.run()
    assert not harness.commands and harness.cfn.calls == 0


def test_unreaped_owned_child_keeps_active_guard_and_blocks_replay(tmp_path: Path) -> None:
    harness = Creation(tmp_path, CloudFormation([None]))
    harness.child.resist_term = harness.child.resist_kill = True
    controller = harness.controller()
    with pytest.raises(DeploymentTimeout):
        harness.run()
    assert json.loads((tmp_path / "controller.lock").read_text())["active"] is True
    with pytest.raises(DeploymentError, match="unresolved"):
        controller.deploy(str(tmp_path / "assembly"), "actual-version", "second", harness.verify)
    assert len(harness.commands) == 1


def test_private_denial_evidence_retains_request_id_but_redacts_credentials(tmp_path: Path) -> None:
    failure = ClientError(
        {
            "Error": {
                "Code": "AccessDenied",
                "Message": "Access denied; Authorization=secret; end",
            },
            "ResponseMetadata": {
                "RequestId": "retained-request-id",
                "HTTPStatusCode": 403,
                "HTTPHeaders": {},
                "HostId": "offline-host",
                "RetryAttempts": 0,
            },
        },
        "DescribeStacks",
    )
    harness = Creation(tmp_path, CloudFormation([None], failure=failure))
    with pytest.raises(ClientError):
        harness.run()
    evidence = (tmp_path / "operation/create.controller.json").read_text()
    assert "retained-request-id" in evidence and "Access denied" in evidence
    assert "secret" not in evidence


@dataclass
class Boundary:
    output: Path
    fail: str | None = None
    calls: list[str] = field(default_factory=list)
    restored: list[TargetChange] = field(default_factory=list)

    @contextmanager
    def lease(self) -> Iterator[None]:
        self.calls.append("lease-enter")
        try:
            yield
        finally:
            self.calls.append("lease-exit")

    def preflight(self) -> dict[str, Any]:
        self.calls.append("preflight")
        return {"fresh_verified": True}

    def upload(self) -> str:
        self.calls.append("upload")
        return "actual-returned-version"

    def deploy(self, change: TargetChange, version: str) -> dict[str, Any]:
        self.calls.append("deploy:" + change.model_key)
        intent = json.loads((self.output / f"deploy-{change.model_key}.intent.json").read_text())
        assert intent["artifact_version_id"] == version == "actual-returned-version"
        assert intent["operation"] == change.operation
        if self.fail == "deploy:" + change.model_key:
            raise ValueError("complete primary deployment failure")
        return {"model_key": change.model_key, "exact_proof": True}

    def validate_releases(self, proofs: list[dict[str, Any]]) -> None:
        self.calls.append("verify-releases")
        assert len(proofs) == 2

    def evaluate(self, proofs: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append("evaluate")
        if self.fail in {"evaluate", "restoration", "one-restoration", "smoke", "unsafe"}:
            raise ValueError("complete primary evaluation failure")
        if self.fail == "interrupt":
            raise KeyboardInterrupt()
        return {"status": "partially_accepted" if self.fail == "model" else "accepted"}

    def safe_to_restore(self, attempted: list[TargetChange]) -> bool:
        self.calls.append("safe-to-restore")
        return self.fail != "unsafe"

    def restore(self, change: TargetChange) -> dict[str, Any]:
        self.calls.append("restore:" + change.model_key)
        if self.fail == "restoration":
            raise ValueError("separate restoration failure")
        if self.fail == "one-restoration" and change.operation == "create":
            raise ValueError("The new stack identity is not proven; preserve it")
        self.restored.append(change)
        return {
            "model": change.model_key,
            "action": "delete-created" if change.operation == "create" else "restore-baseline",
        }

    def cleanup_smoke(self) -> dict[str, Any]:
        self.calls.append("protected-smoke")
        if self.fail == "smoke":
            raise ValueError("separate protected smoke failure")
        return {"passed": True, "protected_cleanup_used": 1}

    def collect_failure(self, attempted: list[TargetChange]) -> None:
        self.calls.append("diagnostics")


def workflow(tmp_path: Path, failure: str | None = None) -> tuple[ModelCacheWorkflow, Boundary]:
    repo = Path(__file__).resolve().parents[1]
    review = StreamingReview.model_validate_json(
        (repo / "evaluations/bedrock-streaming/review.workbench.proposed.json").read_bytes()
    ).model_copy(update={"expires_at": STAMP + timedelta(days=3)})
    review = review.model_copy(update={"targets": review.targets[:2]})
    a, b = (target.model_key for target in review.targets)
    baseline = (
        f"arn:aws:cloudformation:us-west-2:453711491609:stack/enterprise-analytics-stream-{a}/"
        "exact-baseline-id"
    )
    changes = (TargetChange(a, "update", baseline), TargetChange(b, "create"))
    output = tmp_path / "new-operation"
    boundary = Boundary(output, failure)
    approval = {
        "approved": True,
        "review_sha256": review.sha256,
        "maximum_attempts": review.maximum_attempts,
        "expires_at": review.expires_at.isoformat(),
        "preparation_sha256": "a" * 64,
    }
    return ModelCacheWorkflow(
        review,
        "a" * 64,
        changes,
        output,
        tmp_path / "campaign.claim.json",
        approval,
        boundary,
        now=lambda: STAMP,
    ), boundary


def test_mixed_workflow_creates_and_updates_once_and_retains_actual_version(tmp_path: Path) -> None:
    runner, boundary = workflow(tmp_path)
    assert runner.run()["status"] == "accepted"
    assert boundary.calls.count("upload") == 1
    assert boundary.calls[-1] == "evaluate"
    assert not boundary.restored and "protected-smoke" not in boundary.calls
    assert (tmp_path / "campaign.claim.json").is_file()
    assert (runner.output / "releases.actual.json").is_file()


@pytest.mark.parametrize("failure", ["evaluate", "interrupt"])
def test_systemic_failure_and_interruption_restore_reverse_actions_and_smoke(
    tmp_path: Path, failure: str
) -> None:
    runner, boundary = workflow(tmp_path, failure)
    with pytest.raises(KeyboardInterrupt if failure == "interrupt" else ValueError):
        runner.run()
    assert boundary.restored == list(reversed(runner.changes))
    assert boundary.calls.index("diagnostics") < boundary.calls.index(
        "restore:" + runner.changes[-1].model_key
    )
    assert boundary.calls.count("protected-smoke") == 1
    assert (tmp_path / "campaign.claim.json").is_file()
    assert json.loads((runner.output / "outcome.json").read_text())["status"] == "failed-restored"


def test_model_specific_failure_is_isolated_without_global_rollback(tmp_path: Path) -> None:
    runner, boundary = workflow(tmp_path, "model")
    assert runner.run()["status"] == "partially_accepted"
    assert not boundary.restored


@pytest.mark.parametrize("failure", ["restoration", "smoke", "unsafe"])
def test_primary_error_survives_failed_or_unresolved_restoration(
    tmp_path: Path, failure: str
) -> None:
    runner, boundary = workflow(tmp_path, failure)
    with pytest.raises(ValueError, match="primary evaluation"):
        runner.run()
    assert (runner.output / "primary-error.json").is_file()
    assert (runner.output / "restoration-error.json").is_file()
    assert (
        json.loads((runner.output / "outcome.json").read_text())["status"]
        == "failed-restoration-required"
    )
    if failure == "unsafe":
        assert not boundary.restored and "protected-smoke" not in boundary.calls


def test_failed_creation_intent_is_also_in_mandatory_restoration_scope(tmp_path: Path) -> None:
    runner, boundary = workflow(tmp_path)
    boundary.fail = "deploy:" + runner.changes[-1].model_key
    with pytest.raises(ValueError, match="deployment failure"):
        runner.run()
    assert boundary.restored == list(reversed(runner.changes))
    assert boundary.calls.count("protected-smoke") == 1


def test_unowned_new_target_refusal_does_not_prevent_other_original_target_restoration(
    tmp_path: Path,
) -> None:
    runner, boundary = workflow(tmp_path, "one-restoration")
    with pytest.raises(ValueError, match="primary evaluation"):
        runner.run()
    assert boundary.restored == [runner.changes[0]]
    assert "protected-smoke" not in boundary.calls
    failures = json.loads((runner.output / "restoration-target-errors.json").read_text())
    assert [item["model_key"] for item in failures] == [runner.changes[1].model_key]
    assert failures[0]["error"]["causes"][0]["error_type"] == "ValueError"
    assert any(
        frame["function"] == "restore" for frame in failures[0]["error"]["causes"][0]["frames"]
    )
    assert (
        json.loads((runner.output / "outcome.json").read_text())["status"]
        == "failed-restoration-required"
    )


def test_duplicate_campaign_claim_blocks_upload_and_never_overwrites_old_claim(
    tmp_path: Path,
) -> None:
    runner, boundary = workflow(tmp_path)
    runner.claim.write_text("historical claim bytes")
    with pytest.raises(FileExistsError):
        runner.run()
    assert runner.claim.read_text() == "historical claim bytes"
    assert "upload" not in boundary.calls and not boundary.restored


def test_changed_approval_or_inventory_fails_before_any_boundary(tmp_path: Path) -> None:
    runner, boundary = workflow(tmp_path)
    assert isinstance(runner.approval, dict)
    runner.approval["review_sha256"] = "wrong"
    with pytest.raises(UiError):
        runner.run()
    assert not boundary.calls
    with pytest.raises(ValueError, match="every reviewed target"):
        ModelCacheWorkflow(
            runner.review,
            "a" * 64,
            runner.changes[:1],
            runner.output,
            runner.claim,
            runner.approval,
            boundary,
        )


def test_evidence_serialization_does_not_leave_empty_final_file(tmp_path: Path) -> None:
    path = tmp_path / "context.json"
    with pytest.raises(TypeError):
        _write_new(path, {"unsupported": object()})
    assert not path.exists()


def test_starting_near_expiry_cannot_spend_cleanup_time_or_mutate(tmp_path: Path) -> None:
    runner, boundary = workflow(tmp_path)
    runner.now = lambda: runner.review.expires_at - timedelta(hours=9)
    with pytest.raises(ValueError, match="mandatory cleanup"):
        runner.run()
    assert not boundary.calls and not runner.claim.exists()
