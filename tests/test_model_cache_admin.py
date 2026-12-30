"""Administrator report collection is bounded, read-only and explicitly attributed."""

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from infrastructure.agentcore import model_cache_admin as admin


def proposal() -> bytes:
    return json.dumps(
        {
            "cloudformation_execution_addition_policies": {
                "roles": {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "iam:GetRole",
                            "Resource": f"arn:aws:iam::{admin.ACCOUNT}:role/reviewed-future-role",
                        }
                    ],
                },
            },
            "query_role_trust_additions": {"Version": "2012-10-17", "Statement": []},
        }
    ).encode()


class Sts:
    def __init__(self, account: str = admin.ACCOUNT) -> None:
        self.account = account

    def get_caller_identity(self) -> dict[str, str]:
        return {"Account": self.account, "Arn": f"arn:aws:iam::{self.account}:user/Administrator"}


class Iam:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.documents = {
            f"arn:aws:iam::{admin.ACCOUNT}:policy/reviewed-policy": json.loads(proposal())[
                "cloudformation_execution_addition_policies"
            ]["roles"],
        }
        self.version_reads = 0
        self.race = False
        self.denied = False
        self.bad_pagination = False
        self.simulation_fault: str | None = None
        self.boundary_present = False

    def get_role(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("get_role", kwargs))
        result: dict[str, Any] = {
            "Role": {
                "Arn": f"arn:aws:iam::{admin.ACCOUNT}:role/{kwargs['RoleName']}",
                "AssumeRolePolicyDocument": {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Principal": {
                                "AWS": f"arn:aws:iam::{admin.ACCOUNT}:role/ExistingDeveloper"
                            },
                            "Action": "sts:AssumeRole",
                        }
                    ],
                },
            }
        }
        if self.boundary_present and kwargs["RoleName"] == admin.EXECUTION_ROLE:
            result["Role"]["PermissionsBoundary"] = {
                "PermissionsBoundaryArn": next(iter(self.documents))
            }
        return result

    def list_attached_role_policies(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("list_attached_role_policies", kwargs))
        if self.bad_pagination:
            return {"AttachedPolicies": [], "IsTruncated": True}
        if kwargs["RoleName"] != admin.EXECUTION_ROLE:
            return {"AttachedPolicies": [], "IsTruncated": False}
        if "Marker" not in kwargs:
            return {"AttachedPolicies": [], "IsTruncated": True, "Marker": "page-two"}
        return {
            "AttachedPolicies": [{"PolicyArn": next(iter(self.documents))}],
            "IsTruncated": False,
        }

    def list_role_policies(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("list_role_policies", kwargs))
        return {"PolicyNames": ["ExistingInline"], "IsTruncated": False}

    def get_role_policy(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("get_role_policy", kwargs))
        return {"PolicyDocument": {"Version": "2012-10-17", "Statement": []}}

    def get_policy(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("get_policy", kwargs))
        if self.denied:
            raise ClientError(
                {
                    "Error": {"Code": "AccessDenied", "Message": "Denied IAM inspection"},
                    "ResponseMetadata": {
                        "RequestId": "administrator-read-request",
                        "HTTPStatusCode": 403,
                        "HTTPHeaders": {},
                        "HostId": "",
                        "RetryAttempts": 0,
                    },
                },
                "GetPolicy",
            )
        self.version_reads += 1
        return {
            "Policy": {
                "Arn": kwargs["PolicyArn"],
                "DefaultVersionId": "v2" if self.race and self.version_reads > 1 else "v1",
            }
        }

    def get_policy_version(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(("get_policy_version", kwargs))
        return {
            "PolicyVersion": {
                "IsDefaultVersion": True,
                "Document": self.documents[str(kwargs["PolicyArn"])],
            }
        }

    def simulate_principal_policy(self, **kwargs: Any) -> dict[str, object]:
        self.calls.append(("simulate_principal_policy", kwargs))
        assert (
            kwargs["PolicySourceArn"] == f"arn:aws:iam::{admin.ACCOUNT}:role/{admin.EXECUTION_ROLE}"
        )
        assert all("*" not in resource for resource in kwargs["ResourceArns"])
        results = []
        for resource in kwargs["ResourceArns"]:
            row: dict[str, Any] = {
                "EvalActionName": kwargs["ActionNames"][0],
                "EvalResourceName": resource,
                "EvalDecision": "allowed",
                "MissingContextValues": [],
                "PermissionsBoundaryDecisionDetail": {"AllowedByPermissionsBoundary": True},
            }
            if self.simulation_fault in ("implicitDeny", "explicitDeny"):
                row["EvalDecision"] = self.simulation_fault
            elif self.simulation_fault == "missing_context":
                row["MissingContextValues"] = ["unknown:Context"]
            elif self.simulation_fault == "boundary_denial":
                row["PermissionsBoundaryDecisionDetail"]["AllowedByPermissionsBoundary"] = False
            elif self.simulation_fault == "boundary_absent":
                row.pop("PermissionsBoundaryDecisionDetail")
            elif self.simulation_fault == "organization_denial":
                row["OrganizationsDecisionDetail"] = {"AllowedByOrganizations": False}
            elif self.simulation_fault in ("resource_specific", "specific_boundary_denial"):
                row["EvalResourceName"] = "arn:aws:service:${Region}:${Account}:${Type}/${Id}"
                row["ResourceSpecificResults"] = [
                    {
                        "EvalResourceName": resource,
                        "EvalResourceDecision": "allowed",
                    }
                ]
                if self.simulation_fault == "specific_boundary_denial":
                    row["ResourceSpecificResults"][0]["PermissionsBoundaryDecisionDetail"] = {
                        "AllowedByPermissionsBoundary": False
                    }
            results.append(row)
        return {"EvaluationResults": [] if self.simulation_fault == "empty" else results}


def test_report_binds_proposal_current_versions_attachments_and_preserved_query_trust() -> None:
    iam = Iam()
    content = proposal()
    report = admin.collect_report(
        content, sts=Sts(), iam=iam, now=datetime(2026, 12, 30, tzinfo=UTC)
    )
    assert report["collection_passed"] is True and report["failures"] == []
    assert report["effective_workload_access_verified"] is False
    assert report["proposal_sha256"] == hashlib.sha256(content).hexdigest()
    assert report["mode"] == "administrator-readonly"
    assert report["simulation_coverage_passed"] is True
    roles = report["roles"]
    assert isinstance(roles, dict) and set(roles) == {admin.EXECUTION_ROLE, admin.QUERY_ROLE}
    attached = roles[admin.EXECUTION_ROLE]["attached_managed_policies"]
    assert attached[0]["default_version_id"] == "v1"
    assert roles[admin.QUERY_ROLE]["trust_policy"]["Statement"][0]["Principal"]["AWS"].endswith(
        "ExistingDeveloper"
    )
    exact = report["proposal_exact_document_attachments"]
    assert isinstance(exact, dict) and exact["roles"]["matching_attached_policy_arns"] == list(
        iam.documents
    )
    assert not any(
        name.startswith(("put_", "update_", "create_", "delete_")) for name, _ in iam.calls
    )
    pages = [kwargs for name, kwargs in iam.calls if name == "list_attached_role_policies"]
    assert pages[1]["Marker"] == "page-two"


def test_larger_existing_policy_is_not_misreported_as_missing_access() -> None:
    iam = Iam()
    iam.documents[next(iter(iam.documents))]["Statement"].append(
        {
            "Effect": "Allow",
            "Action": "iam:GetRolePolicy",
            "Resource": "*",
        }
    )
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert (
        report["collection_passed"] is True
        and report["effective_workload_access_verified"] is False
    )
    exact = report["proposal_exact_document_attachments"]
    assert isinstance(exact, dict) and exact["roles"]["matching_attached_policy_arns"] == []
    assert "do not establish missing access" in str(report["coverage_note"])
    assert report["simulation_coverage_passed"] is True


@pytest.mark.parametrize(
    "fault",
    [
        "implicitDeny",
        "explicitDeny",
        "missing_context",
        "boundary_denial",
        "specific_boundary_denial",
        "organization_denial",
        "empty",
    ],
)
def test_uncertain_or_denied_simulation_blocks_coverage_without_inventing_a_grant(
    fault: str,
) -> None:
    iam = Iam()
    iam.simulation_fault = fault
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is True
    assert report["simulation_coverage_passed"] is False
    assert report["effective_workload_access_verified"] is False
    assert "missing_permissions" not in report


def test_concrete_resource_subresults_are_used_instead_of_generic_arn_template() -> None:
    iam = Iam()
    iam.simulation_fault = "resource_specific"
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is True and report["simulation_coverage_passed"] is True


def test_known_boundary_requires_an_affirmative_simulation_decision() -> None:
    iam = Iam()
    iam.boundary_present = True
    iam.simulation_fault = "boundary_absent"
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is True and report["simulation_coverage_passed"] is False


def test_required_simulations_include_default_directory_and_reviewed_context() -> None:
    cases = admin.required_simulation_cases(proposal())
    pairs = {(case["action"], case["resource"]) for case in cases}
    assert (
        "bedrock-agentcore:TagResource",
        f"arn:aws:bedrock-agentcore:{admin.REGION}:{admin.ACCOUNT}:workload-identity-directory/default",
    ) in pairs
    assert any(action == "bedrock-agentcore:CreateAgentRuntime" for action, _ in pairs)
    assert any(action == "bedrock-agentcore:CreateAgentRuntimeEndpoint" for action, _ in pairs)
    assert all("*" not in resource for _, resource in pairs)
    context = {
        entry["ContextKeyName"]: entry["ContextKeyValues"] for entry in cases[0]["context_entries"]
    }
    assert context == {
        "aws:RequestedRegion": [admin.REGION],
        "aws:PrincipalAccount": [admin.ACCOUNT],
        "aws:RequestTag/Project": ["enterprise-analytics-stream"],
        "aws:ResourceTag/Project": ["enterprise-analytics-stream"],
        "iam:PassedToService": ["bedrock-agentcore.amazonaws.com"],
    }


def test_simulation_pagination_retains_all_resource_results() -> None:
    class PagedIam(Iam):
        def simulate_principal_policy(self, **kwargs: Any) -> dict[str, object]:
            page = super().simulate_principal_policy(**kwargs)
            if "Marker" not in kwargs:
                return {"EvaluationResults": [], "IsTruncated": True, "Marker": "second-page"}
            assert kwargs["Marker"] == "second-page"
            return page

    iam = PagedIam()
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is True and report["simulation_coverage_passed"] is True
    assert any(
        "Marker" in arguments
        for operation, arguments in iam.calls
        if operation == "simulate_principal_policy"
    )


def test_simulation_repeated_marker_is_bounded_and_fails_collection() -> None:
    class BadPaginationIam(Iam):
        def simulate_principal_policy(self, **kwargs: Any) -> dict[str, object]:
            self.calls.append(("simulate_principal_policy", kwargs))
            return {"EvaluationResults": [], "IsTruncated": True, "Marker": "repeated"}

    iam = BadPaginationIam()
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is False
    assert sum(name == "simulate_principal_policy" for name, _ in iam.calls) == 2


def test_simulator_inspection_denial_is_not_retried_or_labeled_a_missing_grant() -> None:
    class DeniedIam(Iam):
        def simulate_principal_policy(self, **kwargs: Any) -> dict[str, object]:
            self.calls.append(("simulate_principal_policy", kwargs))
            raise ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "Read-only simulator denied"}},
                "SimulatePrincipalPolicy",
            )

    iam = DeniedIam()
    report = admin.collect_report(proposal(), sts=Sts(), iam=iam)
    assert report["collection_passed"] is False
    failures = report["failures"]
    assert isinstance(failures, list) and failures[0]["operation"] == "iam:SimulatePrincipalPolicy"
    assert sum(name == "simulate_principal_policy" for name, _ in iam.calls) == 1
    assert "missing_permissions" not in report


@pytest.mark.parametrize("fault", ["wrong_account", "denied", "default_race", "bad_pagination"])
def test_unverified_inspection_is_a_failed_collection_not_an_inferred_grant_gap(fault: str) -> None:
    iam = Iam()
    iam.denied, iam.race, iam.bad_pagination = (
        fault == "denied",
        fault == "default_race",
        fault == "bad_pagination",
    )
    report = admin.collect_report(
        proposal(), sts=Sts("999900001111" if fault == "wrong_account" else admin.ACCOUNT), iam=iam
    )
    assert (
        report["collection_passed"] is False
        and report["effective_workload_access_verified"] is False
    )
    failures = report["failures"]
    assert isinstance(failures, list) and len(failures) == 1
    if fault == "wrong_account":
        assert not iam.calls
    elif fault == "denied":
        assert failures[0]["operation"] == "iam:GetPolicy"
        assert failures[0]["aws_code"] == "AccessDenied"
        assert failures[0]["aws_message"] == "Denied IAM inspection"
        assert failures[0]["aws_request_id"] == "administrator-read-request"
        assert sum(name == "get_policy" for name, _ in iam.calls) == 1


def test_cli_explicit_administrator_gate_precedes_any_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["admin-report", "--proposal", "proposal.json", "--output", "report.json"]
    )
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: pytest.fail("No implicit AWS session"))
    with pytest.raises(SystemExit) as exc:
        admin.main()
    assert exc.value.code == 2


def test_cli_serializes_before_exclusive_file_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proposed = tmp_path / "proposal.json"
    proposed.write_bytes(proposal())
    output = tmp_path / "report.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "admin-report",
            "--administrator-read-only",
            "--proposal",
            str(proposed),
            "--output",
            str(output),
        ],
    )

    class Session:
        def client(self, name: str, **kwargs: Any) -> object:
            config = kwargs["config"]
            assert config.retries["total_max_attempts"] == 1
            assert config.connect_timeout == 5 and config.read_timeout == 10
            return object()

    monkeypatch.setattr(boto3, "Session", lambda **kwargs: Session())
    monkeypatch.setattr(
        admin, "collect_report", lambda *args, **kwargs: {"unsupported": datetime.now(UTC)}
    )
    with pytest.raises(TypeError):
        admin.main()
    assert not output.exists()
