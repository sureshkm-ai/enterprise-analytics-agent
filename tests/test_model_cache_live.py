"""Operator gates and real read/mutation SDK boundaries are faked, never invoked."""

import base64
import hashlib
import json
import threading
import time
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import boto3
import pytest
from botocore.exceptions import ClientError
from test_validation_campaign import case

from enterprise_analytics_agent.adapters.deployment_controller import DeploymentError
from enterprise_analytics_agent.adapters.operator_reads import OperatorReadError, ReadPool
from enterprise_analytics_agent.metric_cache import MetricCacheSettings
from enterprise_analytics_agent.ui.model_streams import (
    StreamingReleases,
    StreamingReview,
    StreamRelease,
)
from enterprise_analytics_agent.ui.models import AskRequest, UiError
from enterprise_analytics_agent.ui.server import Workbench
from enterprise_analytics_agent.ui.validation_campaign import ValidationCampaign, ValidationPlan
from infrastructure.agentcore import model_cache_live as module
from infrastructure.agentcore.model_cache_workflow import TargetChange

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> Any:
        pytest.fail("Offline operator tests must not construct real SDK clients")

    monkeypatch.setattr(boto3, "Session", forbidden)
    monkeypatch.setattr(boto3, "client", forbidden)


def save(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2))


def assembly(root: Path, relative: str, keys: list[str]) -> dict[str, str]:
    base = root / relative
    manifest: dict[str, Any] = {"version": "55.0.0", "artifacts": {}}
    canonical = {}
    for key in keys:
        stack = "enterprise-analytics-stream-" + key
        body = {
            "Parameters": {"ArtifactVersionId": {"Type": "String"}},
            "Resources": {},
            "Outputs": {"Model": {"Value": key}},
        }
        save(base / f"{stack}.template.json", body)
        digest = hashlib.sha256((base / f"{stack}.template.json").read_bytes()).hexdigest()
        canonical[key] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        manifest["artifacts"][stack] = {
            "type": "aws:cloudformation:stack",
            "environment": "aws://453711491609/us-west-2",
            "properties": {
                "templateFile": stack + ".template.json",
                "cloudFormationExecutionRoleArn": module.EXECUTION_ROLE,
                "stackTemplateAssetObjectUrl": f"s3://cdk-hnb659fds-assets-453711491609-us-west-2/{digest}.json",
            },
            "dependencies": [stack + ".assets"],
        }
        manifest["artifacts"][stack + ".assets"] = {
            "type": "cdk:asset-manifest",
            "properties": {"file": stack + ".assets.json"},
        }
        save(
            base / f"{stack}.assets.json",
            {
                "version": "55.0.0",
                "files": {
                    digest: {
                        "source": {"path": stack + ".template.json", "packaging": "file"},
                        "destinations": {
                            "target": {
                                "bucketName": "cdk-hnb659fds-assets-453711491609-us-west-2",
                                "objectKey": digest + ".json",
                                "region": "us-west-2",
                                "assumeRoleArn": (
                                    "arn:aws:iam::453711491609:role/"
                                    "cdk-hnb659fds-file-publishing-role-453711491609-us-west-2"
                                ),
                            }
                        },
                    }
                },
                "dockerImages": {},
            },
        )
    save(base / "manifest.json", manifest)
    return canonical


@pytest.fixture
def loaded(tmp_path: Path) -> module.Loaded:
    old = StreamingReview.model_validate_json(
        (REPO / "evaluations/bedrock-streaming/review.workbench.proposed.json").read_bytes()
    )
    hashes = assembly(tmp_path, "original", [target.model_key for target in old.targets])
    old = old.model_copy(
        update={
            "targets": tuple(
                target.model_copy(update={"template_sha256": hashes[target.model_key]})
                for target in old.targets
            )
        }
    )
    original = StreamingReleases(
        review_sha256=old.sha256,
        artifact_version_id="original-actual-version",
        models=tuple(
            StreamRelease(
                model_key=target.model_key,
                runtime_arn=f"arn:aws:bedrock-agentcore:us-west-2:453711491609:runtime/{target.runtime_name}-Runtime1",
                runtime_version="4",
                configuration_sha256=target.configuration_sha256,
                template_sha256=target.template_sha256,
            )
            for target in old.targets
        ),
    )
    content = b"independently-authored-reviewed-archive-bytes"
    checksum = hashlib.sha256(content).hexdigest()
    current = old.model_copy(
        update={
            "campaign_id": "bedrock-stream-cache-operator-test",
            "artifact_path": "candidate/agent.zip",
            "artifact_sha256": checksum,
            "artifact_key": f"releases/{checksum}/agent.zip",
            "artifact_bytes": len(content),
            "targets": tuple(
                target.model_copy(
                    update={
                        "metric_cache": MetricCacheSettings(
                            enabled=True, ttl_seconds=300, capacity=128
                        )
                    }
                )
                for target in old.targets
            ),
        }
    )
    artifact = tmp_path / current.artifact_path
    artifact.parent.mkdir()
    artifact.write_bytes(content)
    save(tmp_path / "review.json", current.model_dump(mode="json"))
    save(tmp_path / "original-review.json", old.model_dump(mode="json"))
    save(tmp_path / "original-releases.json", original.model_dump(mode="json"))
    save(tmp_path / "deployment.json", {})
    save(tmp_path / "validation.json", {})
    save(tmp_path / "permissions.json", {"Statement": []})
    save(tmp_path / "evaluations/ui-shared/interactive-02.proposed.json", {})
    save(tmp_path / "artifacts/ui-shared/interactive-02-preparation/release-record.json", {})
    for name in ("model_cache_live.py", "model_cache_workflow.py"):
        path = tmp_path / "infrastructure/agentcore" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((REPO / "infrastructure/agentcore" / name).read_bytes())
    for name in ("model_cache_admin.py", "model_cache_admin_validation.py"):
        path = tmp_path / "infrastructure/agentcore" / name
        path.write_text("# independently authored pinned operator fixture\n")
    save(
        tmp_path / "evaluations/bedrock-streaming/models.account-available.json",
        {"requested_models": [], "retained_models": []},
    )
    changes = tuple(
        TargetChange(
            target.model_key,
            "update",
            f"arn:aws:cloudformation:us-west-2:453711491609:stack/enterprise-analytics-stream-{target.model_key}/original-id",
        )
        if index < 4
        else TargetChange(target.model_key, "create")
        for index, target in enumerate(current.targets)
    )
    pins = {
        str(path.relative_to(tmp_path)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    plan = module.ModelCacheLivePlan(
        source_commit="0" * 40,
        review_path="review.json",
        deployment_config_path="deployment.json",
        candidate_assembly="candidate-assembly",
        validation_plan_path="validation.json",
        artifact_path=current.artifact_path,
        baseline_review_path="original-review.json",
        baseline_releases_path="original-releases.json",
        restoration_assemblies={
            change.model_key: "original" for change in changes if change.operation == "update"
        },
        changes=changes,
        pinned_files=pins,
        controller_lock_path="controller.lock",
        permission_proposal_path="permissions.json",
        administrator_evidence_path="administrator.json",
    )
    save(tmp_path / "plan.json", plan.model_dump(mode="json"))
    return module.Loaded(tmp_path, plan, current, old, original, None)


def test_restore_plan_does_not_depend_on_candidate_validation_config_or_archive(
    loaded: module.Loaded,
) -> None:
    for path in (
        loaded.plan.artifact_path,
        loaded.plan.validation_plan_path,
        loaded.plan.deployment_config_path,
        loaded.plan.permission_proposal_path,
    ):
        (loaded.root / path).unlink()
    restored = module.load_plan(loaded.root, loaded.root / "plan.json", restoring=True)
    assert restored.validation is None and restored.baseline_releases == loaded.baseline_releases


@pytest.mark.parametrize(
    "target",
    [
        "original-review.json",
        "original-releases.json",
        "infrastructure/agentcore/model_cache_workflow.py",
    ],
)
def test_cleanup_still_rejects_changed_original_or_operator_pins(
    loaded: module.Loaded, target: str
) -> None:
    (loaded.root / target).write_text("changed")
    with pytest.raises(ValueError, match="Reviewed operator file changed"):
        module.load_plan(loaded.root, loaded.root / "plan.json", restoring=True)


def test_full_assembly_inventory_and_destination_are_verified(loaded: module.Loaded) -> None:
    allowed = {"enterprise-analytics-stream-" + t.model_key for t in loaded.baseline_review.targets}
    module.verify_assembly(loaded.root, "original", loaded.plan.pinned_files, allowed)
    (loaded.root / "original/unpinned.json").write_text("{}")
    with pytest.raises(ValueError, match="unpinned"):
        module.verify_assembly(loaded.root, "original", loaded.plan.pinned_files, allowed)
    (loaded.root / "original/unpinned.json").unlink()
    manifest = json.loads((loaded.root / "original/manifest.json").read_bytes())
    item = next(
        value
        for value in manifest["artifacts"].values()
        if value["type"] == "aws:cloudformation:stack"
    )
    item["properties"]["stackTemplateAssetObjectUrl"] = "s3://wrong-account/stale.json"
    save(loaded.root / "original/manifest.json", manifest)
    pins = dict(loaded.plan.pinned_files)
    pins["original/manifest.json"] = hashlib.sha256(
        (loaded.root / "original/manifest.json").read_bytes()
    ).hexdigest()
    with pytest.raises(ValueError, match="asset URL"):
        module.verify_assembly(loaded.root, "original", pins, allowed)


def test_administrator_report_is_not_needed_for_offline_restoration_pin_check(
    loaded: module.Loaded,
) -> None:
    assert not (loaded.root / loaded.plan.administrator_evidence_path).exists()
    assert module.load_plan(loaded.root, loaded.root / "plan.json", restoring=True)


@pytest.mark.parametrize(
    "record,blocked",
    [
        ({"active": False}, False),
        ({"active": True}, True),
        ({"active": False, "requires_inspection": True}, True),
        ({"active": False, "process_started": True, "process_reaped": False}, True),
        ({"active": False, "process_started": True, "process_reaped": True}, False),
    ],
)
def test_retained_guard_requires_actual_process_cleanup_before_another_deployment(
    record: dict[str, Any],
    blocked: bool,
) -> None:
    assert module.unresolved_process_guard(record) is blocked


def test_wrong_identity_stops_preflight_before_other_aws_services(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    class Session:
        def client(self, service: str, **kwargs: Any) -> Any:
            calls.append(service)
            assert kwargs["config"].retries["total_max_attempts"] == 1
            assert service == "sts"
            return SimpleNamespace(
                get_caller_identity=lambda: {"Account": "000000000000", "Arn": "wrong"}
            )

    def session(**kwargs: Any) -> Session:
        assert kwargs == {"profile_name": "analytics-dev", "region_name": "us-west-2"}
        return Session()

    monkeypatch.setattr(boto3, "Session", session)
    boundary = module.LiveBoundaries(loaded, loaded.root / "operation")
    with pytest.raises(UiError, match="account/caller"):
        boundary.preflight()
    assert calls == ["sts"]


def test_missing_stack_wrapper_is_exact_and_does_not_turn_denials_into_absence(
    loaded: module.Loaded,
) -> None:
    selected = loaded.plan.changes[-1]
    name = "enterprise-analytics-stream-" + selected.model_key

    class Cfn:
        message = f"Stack with id {name} does not exist"
        code = "ValidationError"

        def describe_stacks(self, **kwargs: Any) -> Any:
            raise ClientError(
                {"Error": {"Code": self.code, "Message": self.message}}, "DescribeStacks"
            )

    cfn = Cfn()
    session = SimpleNamespace(client=lambda *args, **kwargs: cfn)
    boundary = module.LiveBoundaries(loaded, loaded.root / "operation")
    reads = ReadPool(session, loaded.root / "reads.jsonl").view(time.monotonic() + 10, "absence")
    assert boundary._stack(selected, reads) is None
    cfn.message = f"Stack with id {name}-backup does not exist"
    with pytest.raises(OperatorReadError):
        boundary._stack(selected, reads)
    cfn.code, cfn.message = "AccessDenied", "full service denial"
    with pytest.raises(OperatorReadError):
        boundary._stack(selected, reads)


@pytest.mark.parametrize("bad_head", [False, True])
def test_conditional_upload_records_actual_version_once_and_never_retries(
    loaded: module.Loaded, bad_head: bool
) -> None:
    calls = []

    class S3:
        def put_object(self, **kwargs: Any) -> dict[str, str]:
            calls.append(("put", kwargs))
            assert kwargs["IfNoneMatch"] == "*" and kwargs["ExpectedBucketOwner"] == "453711491609"
            assert hashlib.sha256(kwargs["Body"]).hexdigest() == loaded.review.artifact_sha256
            return {"VersionId": "actual-upload-version"}

        def head_object(self, **kwargs: Any) -> dict[str, object]:
            calls.append(("head", kwargs))
            return {
                "VersionId": "actual-upload-version",
                "ContentLength": loaded.review.artifact_bytes,
                "ChecksumSHA256": "bad"
                if bad_head
                else base64.b64encode(bytes.fromhex(loaded.review.artifact_sha256)).decode(),
            }

    def client(name: str, **kwargs: Any) -> S3:
        assert name == "s3" and kwargs["config"].retries["total_max_attempts"] == 1
        return S3()

    output = loaded.root / "upload-operation"
    output.mkdir()
    boundary = module.LiveBoundaries(loaded, output)
    boundary.session = SimpleNamespace(client=client)
    if bad_head:
        with pytest.raises(DeploymentError, match="checksum or size"):
            boundary.upload()
        assert not (output / "candidate-version.json").exists()
    else:
        assert boundary.upload() == "actual-upload-version"
        assert (
            json.loads((output / "candidate-version.json").read_text())["version_id"]
            == "actual-upload-version"
        )
    assert [operation for operation, _ in calls] == ["put", "head"]
    assert (output / "candidate-upload.response.json").is_file()


def test_failed_conditional_put_is_not_reissued(loaded: module.Loaded) -> None:
    calls = []

    def put(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise ClientError(
            {"Error": {"Code": "PreconditionFailed", "Message": "already exists"}}, "PutObject"
        )

    boundary = module.LiveBoundaries(loaded, loaded.root / "upload-operation")
    boundary.session = SimpleNamespace(
        client=lambda *args, **kwargs: SimpleNamespace(put_object=put)
    )
    with pytest.raises(ClientError):
        boundary.upload()
    assert len(calls) == 1


def test_delete_refuses_unproven_or_changed_new_stack_identity(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = next(change for change in loaded.plan.changes if change.operation == "create")
    boundary = module.LiveBoundaries(loaded, loaded.root / "restore-operation")
    boundary.session = SimpleNamespace(
        client=lambda *args, **kwargs: pytest.fail("No delete SDK call is allowed")
    )
    boundary.pool = ReadPool(boundary.session, loaded.root / "reads.jsonl")
    monkeypatch.setattr(boundary, "_stack", lambda *args: {"StackId": "unexpected-stack"})
    boundary.created_ids[selected.model_key] = "owned-other-stack"
    with pytest.raises(DeploymentError, match="ownership"):
        boundary.restore(selected)


def test_invalid_execution_approval_never_constructs_live_boundary(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "load_plan", lambda *args, **kwargs: loaded)
    approval = loaded.root / "approval.json"
    save(approval, {"approved": True, "review_sha256": "wrong"})

    def forbidden(*args: Any) -> Any:
        pytest.fail("Invalid approval must precede live-boundary construction")

    result = module.main(
        [
            "--plan",
            str(loaded.root / "plan.json"),
            "execute",
            "--execute-approved",
            "--approval",
            str(approval),
            "--output",
            str(loaded.root / "operation"),
        ],
        root=loaded.root,
        factory=forbidden,
    )
    assert result == 1 and not (loaded.root / "operation").exists()


def test_cache_case_needs_matching_actual_browser_evidence(loaded: module.Loaded) -> None:
    validation = ValidationPlan(cases=(case("cache-miss", expectation="miss"),))
    path = loaded.root / "validation-case.json"
    save(path, validation.model_dump(mode="json"))
    campaign = ValidationCampaign(
        loaded.root,
        campaign_id=loaded.review.campaign_id,
        review_sha256=loaded.review.sha256,
        plan_path=path,
        plan_sha256=validation.sha256,
        ordinary_limit=1,
    )
    campaign.directory.mkdir(parents=True)
    receipt = {
        "case_id": "cache-miss",
        "request_id": "actual-request",
        "review_sha256": loaded.review.sha256,
        "plan_sha256": validation.sha256,
        "passed": True,
    }
    save(campaign.directory / "cache-miss.result.json", receipt)
    save(campaign.directory / "cache-miss.claim.json", receipt)
    boundary = module.LiveBoundaries(
        module.Loaded(
            loaded.root,
            loaded.plan,
            loaded.review,
            loaded.baseline_review,
            loaded.baseline_releases,
            validation,
        ),
        loaded.root / "operation",
    )
    assert boundary._validation_outcome(campaign) is None
    save(
        boundary.output / "browser/cache-miss.browser.json",
        {
            **receipt,
            "request_id": "wrong-request",
            "model_selected": True,
            "provider_stream_readable": True,
            "composer_cleared": True,
        },
    )
    with pytest.raises(DeploymentError, match="scope/request"):
        boundary._validation_outcome(campaign)
    save(
        boundary.output / "browser/cache-miss.browser.json",
        {
            **receipt,
            "model_selected": True,
            "provider_stream_readable": True,
            "composer_cleared": False,
        },
    )
    with pytest.raises(DeploymentError, match="cache validation"):
        boundary._validation_outcome(campaign)


@pytest.mark.parametrize("finishes", [False, True])
def test_worker_drain_is_bounded_and_never_releases_a_worker_owned_lock(finishes: bool) -> None:
    now = 0.0
    releases = []

    class Lock:
        def locked(self) -> bool:
            return not finishes or now < 0.5

        def release(self) -> None:
            releases.append(True)

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    app: Any = SimpleNamespace(lock=Lock())
    assert (
        module.drain_backend(app, timeout_seconds=1, monotonic=lambda: now, sleep=sleep) is finishes
    )
    assert now == (0.5 if finishes else 1) and releases == []


def test_cleanup_dispatch_gate_rechecks_slow_already_accepted_http_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = object.__new__(module.ValidationWorkbench)
    app.stopping = threading.Event()
    request = AskRequest(request_id=uuid4(), question="Show net_revenue for January 2025.")
    calls = []
    expected: Any = object()

    def execute(*args: Any) -> Any:
        calls.append(args)
        return expected

    monkeypatch.setattr(Workbench, "_execute", execute)
    assert app._execute(request, None) is expected
    app.stop_dispatch()
    with pytest.raises(UiError, match="Validation has stopped"):
        app._execute(request, None)
    assert len(calls) == 1


def test_restore_only_without_a_target_intent_needs_no_upload_version_or_aws(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation = loaded.root / "retained-operation"
    operation.mkdir()
    save(
        loaded.root
        / "artifacts/bedrock-streaming/model-cache-claims"
        / (loaded.review.campaign_id + ".json"),
        {
            "review_sha256": loaded.review.sha256,
            "preparation_sha256": loaded.plan.sha256,
            "output": str(operation),
        },
    )
    monkeypatch.setattr(module, "verify_approval", lambda *args, **kwargs: None)
    boundary = module.LiveBoundaries(
        loaded,
        loaded.root / "restore-operation",
        {"preparation_sha256": loaded.plan.sha256},
    )
    assert boundary.restore_operation(operation) == {
        "status": "no-target-mutation-recorded",
        "preserve_claim": True,
    }
    assert not (operation / "candidate-version.json").exists()


def test_restore_rejects_changed_original_object_before_starting_a_deployment(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = next(item for item in loaded.plan.changes if item.operation == "update")
    requests = []

    class S3:
        def head_object(self, **kwargs: Any) -> dict[str, Any]:
            requests.append(kwargs)
            return {"VersionId": "wrong-version", "ContentLength": 1, "ChecksumSHA256": "wrong"}

    boundary = module.LiveBoundaries(loaded, loaded.root / "restore-operation")
    boundary.session = SimpleNamespace(client=lambda *args, **kwargs: S3())
    boundary.pool = ReadPool(boundary.session, loaded.root / "reads.jsonl")
    monkeypatch.setattr(boundary, "_stack", lambda *args: {"StackId": selected.baseline_stack_id})

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("A changed original object must stop before deployment")

    monkeypatch.setattr(module, "DeploymentController", forbidden)
    with pytest.raises(DeploymentError, match="original restoration object"):
        boundary.restore(selected)
    assert requests[0]["VersionId"] == loaded.baseline_releases.artifact_version_id
    assert requests[0]["ExpectedBucketOwner"] == "453711491609"


def test_post_restore_proof_records_new_actual_runtime_version_with_original_configuration(
    loaded: module.Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = loaded.baseline_review.targets[0]
    release = loaded.baseline_releases.models[0]

    class Cfn:
        def describe_stacks(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "Stacks": [
                    {
                        "StackName": "enterprise-analytics-stream-" + old.model_key,
                        "StackId": (
                            "arn:aws:cloudformation:us-west-2:453711491609:stack/"
                            f"enterprise-analytics-stream-{old.model_key}/original-id"
                        ),
                        "RoleARN": module.EXECUTION_ROLE,
                        "StackStatus": "UPDATE_COMPLETE",
                        "Outputs": [
                            {"OutputKey": "RuntimeArn", "OutputValue": release.runtime_arn}
                        ],
                    }
                ]
            }

    def client(service: str, **kwargs: Any) -> Any:
        assert kwargs["config"].retries["total_max_attempts"] == 1
        if service == "cloudformation":
            return Cfn()
        assert service == "bedrock-agentcore-control"
        return SimpleNamespace(
            get_agent_runtime=lambda **kwargs: {
                "agentRuntimeVersion": "6",
                "status": "READY",
            }
        )

    boundary = module.LiveBoundaries(loaded, loaded.root / "restore-operation")
    boundary.session = SimpleNamespace(client=client)
    boundary.pool = ReadPool(boundary.session, loaded.root / "reads.jsonl")
    observed = []

    def verify(reads: Any, review: Any, releases: Any, target: Any, actual: Any) -> dict[str, Any]:
        observed.append(actual)
        assert actual.runtime_version == "6" and target == old
        assert actual.configuration_sha256 == old.configuration_sha256
        assert releases.artifact_version_id == loaded.baseline_releases.artifact_version_id
        assert releases.review_sha256 == review.sha256
        return {"full_verification": True}

    monkeypatch.setattr(module, "verify_target", verify)
    proof = boundary._proof(
        old, loaded.baseline_releases.artifact_version_id, time.monotonic() + 10, original=True
    )
    assert proof["release"]["runtime_version"] == "6"
    assert proof["verification"]["full_verification"] and len(observed) == 1


@pytest.mark.parametrize("bad_routing", [False, True])
def test_fresh_profile_destinations_and_developer_access_are_checked_without_claiming_inference(
    bad_routing: bool,
) -> None:
    resources = {
        "arn:aws:bedrock:us-west-2:453711491609:inference-profile/us.provider.model",
        "arn:aws:bedrock:us-west-2::foundation-model/provider.model",
        "arn:aws:bedrock:us-east-1::foundation-model/provider.model",
    }
    model = SimpleNamespace(
        key="reviewed-model",
        settings=SimpleNamespace(model_id="us.provider.model"),
        model_resource_arns=tuple(resources),
    )
    calls = []

    class Bedrock:
        def get_inference_profile(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("profile", kwargs))
            return {
                "status": "ACTIVE",
                "inferenceProfileId": "us.provider.model",
                "models": [
                    {"modelArn": arn}
                    for arn in resources
                    if "foundation-model" in arn and (not bad_routing or ":us-east-1:" not in arn)
                ],
            }

        def get_foundation_model_availability(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("availability", kwargs))
            return {
                "modelId": "provider.model",
                "authorizationStatus": "AUTHORIZED",
                "agreementAvailability": {"status": "AVAILABLE"},
                "entitlementAvailability": "AVAILABLE",
                "regionAvailability": "AVAILABLE",
            }

    reads = SimpleNamespace(client=lambda name: Bedrock())
    if bad_routing:
        with pytest.raises(DeploymentError, match="routing differs"):
            module.verify_model_access(reads, (model,))
        assert len(calls) == 1
    else:
        result = module.verify_model_access(reads, (model,))
        assert result["reviewed-model"]["effective_workload_inference_verified"] is False
        assert calls[-1] == ("availability", {"modelId": "provider.model"})


def nova_inspection(
    returned_id: str = "amazon.nova-lite-v1", *, requested_id: str = "us.amazon.nova-lite-v1:0"
) -> tuple[Any, Any, list[tuple[str, dict[str, Any]]]]:
    """Authored equivalent of the retained actual AWS Nova availability reply."""
    destination = requested_id.removeprefix("us.")
    destinations = [
        f"arn:aws:bedrock:{region}::foundation-model/{destination}"
        for region in ("us-west-2", "us-east-1", "us-east-2")
    ]
    profile = {
        "inferenceProfileId": requested_id,
        "inferenceProfileArn": (
            f"arn:aws:bedrock:us-west-2:453711491609:inference-profile/{requested_id}"
        ),
        "status": "ACTIVE",
        "models": [{"modelArn": arn} for arn in destinations],
        "createdAt": datetime(2025, 1, 1, tzinfo=UTC),
    }
    availability = {
        "modelId": returned_id,
        "agreementAvailability": {"status": "AVAILABLE"},
        "authorizationStatus": "AUTHORIZED",
        "entitlementAvailability": "AVAILABLE",
        "regionAvailability": "AVAILABLE",
        "ResponseMetadata": {"RequestId": "actual-nova-inspection-request", "HTTPStatusCode": 200},
    }
    calls: list[tuple[str, dict[str, Any]]] = []

    class Bedrock:
        def get_inference_profile(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("profile", kwargs))
            return deepcopy(profile)

        def get_foundation_model_availability(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(("availability", kwargs))
            return deepcopy(availability)

    model = SimpleNamespace(
        key="nova-lite",
        settings=SimpleNamespace(model_id=requested_id),
        model_resource_arns=tuple([profile["inferenceProfileArn"], *destinations]),
    )
    return model, SimpleNamespace(client=lambda name: Bedrock()), calls


@pytest.mark.parametrize("returned_id", ["amazon.nova-lite-v1", "amazon.nova-lite-v1:0"])
def test_actual_nova_availability_alias_preserves_exact_versioned_inference_target(
    returned_id: str,
) -> None:
    model, reads, calls = nova_inspection(returned_id)
    observations = []
    result = module.verify_model_access(
        reads, (model,), diagnostic=lambda *values: observations.append(values)
    )
    assert model.settings.model_id == "us.amazon.nova-lite-v1:0"
    assert calls == [
        ("profile", {"inferenceProfileIdentifier": "us.amazon.nova-lite-v1:0"}),
        ("availability", {"modelId": "amazon.nova-lite-v1:0"}),
    ]
    assert len(result["nova-lite"]["profile"]["models"]) == 3
    assert all(
        item["modelArn"].endswith("/amazon.nova-lite-v1:0")
        for item in result["nova-lite"]["profile"]["models"]
    )
    assert result["nova-lite"]["developer_availability"]["modelId"] == returned_id
    assert [values[1] for values in observations] == [
        "get_inference_profile",
        "get_foundation_model_availability",
    ]
    assert result["nova-lite"]["effective_workload_inference_verified"] is False


@pytest.mark.parametrize(
    "requested_id,returned_id",
    [
        ("us.amazon.nova-lite-v1:0", "amazon.nova-lite-v1:1"),
        ("us.amazon.nova-lite-v1:0", "amazon.nova-lite-v2"),
        ("us.amazon.nova-lite-v1:0", "amazon.nova-pro-v1"),
        ("us.amazon.nova-lite-v1:1", "amazon.nova-lite-v1"),
        ("us.amazon.nova-lite-v1:1", "amazon.nova-lite-v1:0"),
        ("us.provider.model:0", "provider.model"),
    ],
)
def test_wrong_model_or_version_is_rejected_after_raw_availability_is_retained(
    loaded: module.Loaded,
    requested_id: str,
    returned_id: str,
) -> None:
    model, reads, calls = nova_inspection(returned_id, requested_id=requested_id)
    boundary = module.LiveBoundaries(loaded, loaded.root / "preflight")
    with pytest.raises(DeploymentError, match="availability is not verified"):
        module.verify_model_access(reads, (model,), diagnostic=boundary._record_model_observation)
    evidence = boundary.output / "model-observations"
    profile = json.loads((evidence / "nova-lite.get_inference_profile.json").read_bytes())
    availability = json.loads(
        (evidence / "nova-lite.get_foundation_model_availability.json").read_bytes()
    )
    assert profile["response"]["inferenceProfileId"] == requested_id
    assert availability["response"]["modelId"] == returned_id
    assert availability["aws_request_id"] == "actual-nova-inspection-request"
    assert [operation for operation, _ in calls] == ["profile", "availability"]


def test_invalid_profile_observation_is_recorded_before_routing_rejection(
    loaded: module.Loaded,
) -> None:
    model, reads, calls = nova_inspection()
    model.model_resource_arns = (*model.model_resource_arns[:-1], "wrong-versioned-destination")
    boundary = module.LiveBoundaries(loaded, loaded.root / "preflight")
    with pytest.raises(DeploymentError, match="routing differs"):
        module.verify_model_access(reads, (model,), diagnostic=boundary._record_model_observation)
    files = list((boundary.output / "model-observations").glob("*.json"))
    assert len(files) == 1 and "get_inference_profile" in files[0].name
    assert json.loads(files[0].read_bytes())["response"]["status"] == "ACTIVE"
    assert len(calls) == 1


def test_observation_writer_preserves_timestamps_and_redaction_and_is_bounded(
    loaded: module.Loaded,
) -> None:
    boundary = module.LiveBoundaries(loaded, loaded.root / "preflight")
    payload = {
        "modelId": "amazon.nova-lite-v1",
        "createdAt": datetime(2025, 1, 1, tzinfo=UTC),
        "credentials": "NEVER_LOG_CREDENTIALS",
        "ResponseMetadata": {
            "RequestId": "safe-request-id",
            "HTTPStatusCode": 200,
            "HTTPHeaders": {"authorization": "NEVER_LOG_AUTHORIZATION"},
        },
    }
    boundary._record_model_observation("nova-lite", "get_foundation_model_availability", payload)
    path = boundary.output / "model-observations/nova-lite.get_foundation_model_availability.json"
    result = json.loads(path.read_bytes())
    assert result["response"]["createdAt"] == "2025-01-01T00:00:00+00:00"
    assert result["aws_request_id"] == "safe-request-id" and result["aws_http_status"] == 200
    assert "NEVER_LOG" not in path.read_text()
    with pytest.raises(DeploymentError, match="bounded size"):
        boundary._record_model_observation(
            "nova-lite", "get_inference_profile", {"unexpected": "x" * (128 * 1024)}
        )
    assert not (
        boundary.output / "model-observations/nova-lite.get_inference_profile.json"
    ).exists()


@pytest.mark.parametrize(
    "requested_id,returned_id,allowed",
    [
        ("qwen.qwen3-235b-a22b-2507-v1:0", "qwen.qwen3-235b-a22b-2507-v1", True),
        ("qwen.qwen3-235b-a22b-2507-v1:0", "qwen.qwen3-235b-a22b-2507-v1:0", True),
        ("qwen.qwen3-235b-a22b-2507-v1:0", "qwen.qwen3-235b-a22b-2507-v1:1", False),
        ("qwen.qwen3-235b-a22b-2507-v1:0", "qwen.qwen3-235b-a22b-2507-v2", False),
        ("qwen.qwen3-235b-a22b-2507-v1:0", "amazon.nova-lite-v1", False),
        ("qwen.qwen3-235b-a22b-2507-v1:1", "qwen.qwen3-235b-a22b-2507-v1", False),
        ("qwen.qwen3-235b-a22b-2507-v1:1", "qwen.qwen3-235b-a22b-2507-v1:0", False),
    ],
)
def test_actual_native_qwen_availability_alias_never_changes_versioned_target(
    requested_id: str, returned_id: str, allowed: bool
) -> None:
    # Authored from the retained GetFoundationModelAvailability response. The
    # native model has no inference profile; exact invocation/role ARNs stay :0.
    reply = {
        "modelId": returned_id,
        "agreementAvailability": {"status": "AVAILABLE"},
        "authorizationStatus": "AUTHORIZED",
        "entitlementAvailability": "AVAILABLE",
        "regionAvailability": "AVAILABLE",
    }
    calls: list[dict[str, Any]] = []

    class Bedrock:
        def get_foundation_model_availability(self, **parameters: Any) -> dict[str, Any]:
            calls.append(parameters)
            return reply

    model = SimpleNamespace(
        key="qwen3-235b",
        settings=SimpleNamespace(model_id=requested_id),
        model_resource_arns=(f"arn:aws:bedrock:us-west-2::foundation-model/{requested_id}",),
    )
    reads = SimpleNamespace(client=lambda name: Bedrock())
    if allowed:
        result = module.verify_model_access(reads, (model,))
        assert result[model.key]["developer_availability"] == reply
        assert result[model.key]["effective_workload_inference_verified"] is False
    else:
        with pytest.raises(DeploymentError, match="availability"):
            module.verify_model_access(reads, (model,))
    assert calls == [{"modelId": requested_id}]
    assert model.settings.model_id == requested_id
    assert model.model_resource_arns[0].endswith("/" + requested_id)
