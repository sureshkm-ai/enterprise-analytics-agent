"""Independent administrator-report validation cannot trust summary booleans."""

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from infrastructure.agentcore import model_cache_admin as admin
from infrastructure.agentcore.model_cache_admin_validation import validate_report

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
SOURCE_SHA = "a" * 64


def evidence() -> tuple[bytes, dict[str, Any]]:
    baseline = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "PreserveExistingDeveloperAndRuntime",
                "Effect": "Allow",
                "Principal": {
                    "AWS": [
                        f"arn:aws:iam::{admin.ACCOUNT}:role/ExistingDeveloper",
                        f"arn:aws:iam::{admin.ACCOUNT}:role/enterprise-analytics-dev-agent-runtime",
                    ]
                },
                "Action": "sts:AssumeRole",
                "Condition": {"StringEquals": {"aws:RequestedRegion": admin.REGION}},
            }
        ],
    }
    additions = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "AllowAdditionalReviewedStreamingRuntimes",
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{admin.ACCOUNT}:root"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "ArnEquals": {
                        "aws:PrincipalArn": [
                            f"arn:aws:iam::{admin.ACCOUNT}:role/enterprise-analytics-stream-{name}"
                            for name in (
                                "claude-sonnet-4-6",
                                "claude-opus-4-6",
                                "gemma-3-12b",
                                "nemotron-3-super",
                                "qwen3-vl-235b",
                                "kimi-k3",
                            )
                        ]
                    }
                },
            }
        ],
    }
    policy: dict[str, Any] = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "iam:GetRole",
                "Resource": (
                    f"arn:aws:iam::{admin.ACCOUNT}:role/enterprise-analytics-stream-kimi-k3"
                ),
            }
        ],
    }
    proposal = {
        "cloudformation_execution_addition_policies": {"roles": policy},
        "query_role_trust_baseline": baseline,
        "query_role_trust_additions": additions,
    }
    content = json.dumps(proposal).encode()
    required = admin.required_simulation_cases(content)
    broader_policy = copy.deepcopy(policy)
    broader_policy["Statement"].append(
        {"Effect": "Allow", "Action": "iam:GetRolePolicy", "Resource": "*"}
    )
    roles: dict[str, Any] = {}
    for name in (admin.EXECUTION_ROLE, admin.QUERY_ROLE):
        roles[name] = {
            "role_arn": f"arn:aws:iam::{admin.ACCOUNT}:role/{name}",
            "trust_policy": copy.deepcopy(baseline),
            "attached_managed_policies": [
                {
                    "policy_arn": f"arn:aws:iam::{admin.ACCOUNT}:policy/ExistingBroaderAccess",
                    "default_version_id": "v7",
                    "document": broader_policy,
                    "document_sha256": hashlib.sha256(
                        json.dumps(broader_policy, sort_keys=True).encode()
                    ).hexdigest(),
                }
            ],
            "inline_policies": [
                {"policy_name": "PreservedInline", "document": copy.deepcopy(policy)}
            ],
            "permissions_boundary": None,
        }
    roles[admin.QUERY_ROLE]["trust_policy"]["Statement"].extend(additions["Statement"])
    batches: list[dict[str, Any]] = []
    for case in required:
        batches.append(
            {
                "policy_source_arn": roles[admin.EXECUTION_ROLE]["role_arn"],
                "action_names": [case["action"]],
                "resource_arns": [case["resource"]],
                "context_entries": copy.deepcopy(case["context_entries"]),
                "evaluation_results": [
                    {
                        "EvalActionName": case["action"],
                        "EvalResourceName": case["resource"],
                        "EvalDecision": "allowed",
                        "MissingContextValues": [],
                        "PermissionsBoundaryDecisionDetail": {"AllowedByPermissionsBoundary": True},
                        "OrganizationsDecisionDetail": {"AllowedByOrganizations": True},
                    }
                ],
            }
        )
    return content, {
        "schema_version": "model-cache-administrator-evidence-v1",
        "mode": "administrator-readonly",
        "observed_at": NOW.isoformat(),
        "account": admin.ACCOUNT,
        "region": admin.REGION,
        "proposal_sha256": hashlib.sha256(content).hexdigest(),
        "collector_source_sha256": SOURCE_SHA,
        "collection_passed": True,
        "effective_workload_access_verified": False,
        "caller_arn": f"arn:aws:iam::{admin.ACCOUNT}:user/Administrator",
        "roles": roles,
        "failures": [],
        "required_simulation_cases": required,
        "simulation_results": batches,
        # These summaries are deliberately ignored by the independent validator.
        "simulation_coverage_passed": True,
        "proposal_exact_document_attachments": {},
    }


def validate(content: bytes, report: dict[str, Any]) -> dict[str, Any]:
    return validate_report(content, report, collector_source_sha256=SOURCE_SHA, now=NOW)


def test_broader_attached_policies_are_accepted_without_duplicate_exact_grants() -> None:
    content, report = evidence()
    assert validate(content, report) == {
        "passed": True,
        "reasons": [],
        "effective_workload_access_verified": False,
    }


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("schema_version", "other-v1"),
        ("mode", "proposal-only"),
        ("account", "111111111111"),
        ("region", "us-east-1"),
        ("proposal_sha256", "b" * 64),
        ("collector_source_sha256", "b" * 64),
        ("collection_passed", False),
        ("failures", [{"operation": "iam:GetRole", "error": "AccessDenied"}]),
        ("effective_workload_access_verified", True),
        ("caller_arn", "arn:aws:iam::111111111111:user/Administrator"),
        ("observed_at", (NOW - timedelta(hours=24, seconds=1)).isoformat()),
        ("observed_at", (NOW + timedelta(minutes=6)).isoformat()),
        ("observed_at", "2026-12-30T12:00:00"),
    ],
)
def test_report_identity_provenance_freshness_and_failures_are_enforced(
    field: str, replacement: Any
) -> None:
    content, report = evidence()
    report[field] = replacement
    assert validate(content, report)["passed"] is False


@pytest.mark.parametrize("fault", ["content", "version", "attachment", "role", "boundary"])
def test_active_policy_and_role_identity_cannot_be_replaced(fault: str) -> None:
    content, report = evidence()
    role = report["roles"][admin.EXECUTION_ROLE]
    policy = role["attached_managed_policies"][0]
    if fault == "content":
        policy["document"]["Statement"].clear()
    elif fault == "version":
        policy.pop("default_version_id")
    elif fault == "attachment":
        policy["policy_arn"] = "arn:aws:iam::111111111111:policy/Unexpected"
    elif fault == "role":
        role["role_arn"] = report["roles"][admin.QUERY_ROLE]["role_arn"]
    else:
        role["permissions_boundary"] = {"policy_arn": "missing-version-and-document"}
    assert validate(content, report)["passed"] is False


@pytest.mark.parametrize(
    "fault", ["principal", "action", "resources", "context", "missing", "cases"]
)
def test_raw_simulation_bindings_and_complete_derived_coverage_are_required(fault: str) -> None:
    content, report = evidence()
    batch = report["simulation_results"][0]
    if fault == "principal":
        batch["policy_source_arn"] = report["roles"][admin.QUERY_ROLE]["role_arn"]
    elif fault == "action":
        batch["action_names"] = ["s3:ListBucket"]
    elif fault == "resources":
        batch["resource_arns"] = ["*"]
    elif fault == "context":
        batch["context_entries"][0]["ContextKeyValues"] = ["us-east-1"]
    elif fault == "missing":
        report["simulation_results"].pop()
    else:
        report["required_simulation_cases"].pop()
    assert validate(content, report)["passed"] is False


@pytest.mark.parametrize(
    "fault",
    ["denied", "context", "boundary", "organization", "duplicate", "missing", "wrong_action"],
)
def test_allowed_summary_never_replaces_concrete_decision_evidence(fault: str) -> None:
    content, report = evidence()
    batch = report["simulation_results"][0]
    row = batch["evaluation_results"][0]
    if fault == "denied":
        row["EvalDecision"] = "explicitDeny"
    elif fault == "context":
        row["MissingContextValues"] = ["aws:ResourceTag/Project"]
    elif fault == "boundary":
        row["PermissionsBoundaryDecisionDetail"]["AllowedByPermissionsBoundary"] = False
    elif fault == "organization":
        row["OrganizationsDecisionDetail"]["AllowedByOrganizations"] = False
    elif fault == "duplicate":
        report["simulation_results"].append(copy.deepcopy(batch))
    elif fault == "missing":
        batch["evaluation_results"] = []
    else:
        row["EvalActionName"] = "other:Action"
    assert validate(content, report)["passed"] is False


def test_generic_aggregate_arn_accepts_only_allowed_concrete_resource_results() -> None:
    content, report = evidence()
    row = report["simulation_results"][0]["evaluation_results"][0]
    resource = row["EvalResourceName"]
    row["EvalResourceName"] = "arn:aws:service:${Region}:${Account}:${Type}/${Id}"
    row["ResourceSpecificResults"] = [
        {"EvalResourceName": resource, "EvalResourceDecision": "allowed"}
    ]
    assert validate(content, report)["passed"] is True
    row["ResourceSpecificResults"][0]["EvalResourceDecision"] = "implicitDeny"
    assert validate(content, report)["passed"] is False


def test_boundary_must_be_proved_when_attached_even_if_summary_is_allowed() -> None:
    content, report = evidence()
    role = report["roles"][admin.EXECUTION_ROLE]
    role["permissions_boundary"] = copy.deepcopy(role["attached_managed_policies"][0])
    assert validate(content, report)["passed"] is True
    report["simulation_results"][0]["evaluation_results"][0].pop(
        "PermissionsBoundaryDecisionDetail"
    )
    assert validate(content, report)["passed"] is False


@pytest.mark.parametrize(
    "fault", ["remove_developer", "drop_condition", "future_root", "future_wildcard", "extra"]
)
def test_query_trust_preserves_complete_baseline_and_exact_conditional_future_roles(
    fault: str,
) -> None:
    content, report = evidence()
    statements = report["roles"][admin.QUERY_ROLE]["trust_policy"]["Statement"]
    if fault == "remove_developer":
        statements[0]["Principal"]["AWS"].pop(0)
    elif fault == "drop_condition":
        statements[0].pop("Condition")
    elif fault == "future_root":
        statements[1].pop("Condition")
    elif fault == "future_wildcard":
        statements[1]["Condition"]["ArnEquals"]["aws:PrincipalArn"] = "*"
    else:
        statements.append({"Effect": "Allow", "Principal": "*", "Action": "sts:AssumeRole"})
    assert validate(content, report)["passed"] is False


def test_trust_ignores_labels_order_and_equivalent_scalar_list_spelling() -> None:
    content, report = evidence()
    statements = report["roles"][admin.QUERY_ROLE]["trust_policy"]["Statement"]
    for row in statements:
        row["Sid"] = "AdministratorSuppliedLabel"
        row["Action"] = [row["Action"]]
    statements[0]["Principal"]["AWS"].reverse()
    statements[0]["Condition"]["StringEquals"]["aws:RequestedRegion"] = [admin.REGION]
    statements[1]["Principal"]["AWS"] = [statements[1]["Principal"]["AWS"]]
    statements.reverse()
    assert validate(content, report)["passed"] is True


def test_proposal_baseline_cannot_be_omitted_or_overridden() -> None:
    content, report = evidence()
    proposal = json.loads(content)
    baseline = copy.deepcopy(proposal["query_role_trust_baseline"])
    baseline["Statement"].clear()
    assert (
        validate_report(
            content, report, collector_source_sha256=SOURCE_SHA, baseline_trust=baseline, now=NOW
        )["passed"]
        is False
    )
    proposal.pop("query_role_trust_baseline")
    content = json.dumps(proposal).encode()
    report["proposal_sha256"] = hashlib.sha256(content).hexdigest()
    assert validate(content, report)["passed"] is False


def test_malformed_evidence_returns_failure_without_raising_or_aws_clients() -> None:
    for report in ({}, {"schema_version": "model-cache-administrator-evidence-v1"}):
        result = validate_report(b"{", report, collector_source_sha256=SOURCE_SHA, now=NOW)
        assert result["passed"] is False and result["reasons"]
