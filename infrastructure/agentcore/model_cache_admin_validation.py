"""Validate pinned administrator evidence without creating an AWS client.

An allowed CloudFormation-role simulation establishes only its recorded IAM
evaluation. It does not establish effective access from future workload roles.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from infrastructure.agentcore.model_cache_admin import (
    ACCOUNT,
    EXECUTION_ROLE,
    QUERY_ROLE,
    REGION,
    required_simulation_cases,
)


def _encoded(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _document(value: Any, name: str) -> dict[str, Any]:
    _require(isinstance(value, dict), f"{name}: policy document is absent")
    _require(value.get("Version") == "2012-10-17", f"{name}: policy version differs")
    _require(isinstance(value.get("Statement"), list), f"{name}: statements are malformed")
    _require(
        all(isinstance(statement, dict) for statement in value["Statement"]),
        f"{name}: a statement is malformed",
    )
    return cast(dict[str, Any], value)


def _managed_policy(value: Any, name: str) -> str:
    _require(isinstance(value, dict), f"{name}: active policy evidence is absent")
    arn = value.get("policy_arn")
    _require(
        isinstance(arn, str)
        and bool(re.fullmatch(r"arn:aws:iam::(?:453711491609|aws):policy/.+", arn)),
        f"{name}: policy attachment identity differs",
    )
    _require(
        isinstance(value.get("default_version_id"), str)
        and bool(re.fullmatch(r"v[1-9][0-9]*", value["default_version_id"])),
        f"{name}: current default policy version is absent",
    )
    document = _document(value.get("document"), name)
    _require(
        value.get("document_sha256") == hashlib.sha256(_encoded(document).encode()).hexdigest(),
        f"{name}: active default policy content hash differs",
    )
    return str(arn)


def _ordered(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _ordered(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted((_ordered(item) for item in value), key=_encoded)
    return value


def _values(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _statement(value: dict[str, Any]) -> dict[str, Any]:
    """Ignore labels/order and IAM's equivalent scalar/singleton-list spelling."""
    statement = {key: item for key, item in value.items() if key != "Sid"}
    for key in ("Action", "NotAction", "Resource", "NotResource"):
        if key in statement:
            statement[key] = _values(statement[key])
    for key in ("Principal", "NotPrincipal"):
        if isinstance(statement.get(key), dict):
            statement[key] = {
                principal: _values(values) for principal, values in statement[key].items()
            }
    if isinstance(statement.get("Condition"), dict):
        statement["Condition"] = {
            operator: {key: _values(values) for key, values in conditions.items()}
            for operator, conditions in statement["Condition"].items()
        }
    return dict(_ordered(statement))


def _trust(proposal: dict[str, Any], active: Any, baseline_override: dict[str, Any] | None) -> None:
    baseline = _document(proposal.get("query_role_trust_baseline"), "query trust baseline")
    _require(bool(baseline["Statement"]), "query trust baseline has no preserved statements")
    if baseline_override is not None:
        supplied = _document(baseline_override, "separately pinned query trust baseline")
        _require(
            _ordered([_statement(row) for row in supplied["Statement"]])
            == _ordered([_statement(row) for row in baseline["Statement"]]),
            "query trust baseline differs from the pinned proposal",
        )
    additions = _document(proposal.get("query_role_trust_additions"), "query trust additions")
    for row in additions["Statement"]:
        _require(
            row.get("Effect") == "Allow"
            and _values(row.get("Action")) == ["sts:AssumeRole"]
            and isinstance(row.get("Principal"), dict)
            and set(row["Principal"]) == {"AWS"}
            and _values(row["Principal"]["AWS"]) == [f"arn:aws:iam::{ACCOUNT}:root"]
            and set(row.get("Condition", {})) == {"ArnEquals"}
            and set(row["Condition"]["ArnEquals"]) == {"aws:PrincipalArn"},
            "proposed query trust addition must retain its exact conditional role scope",
        )
        principals = _values(row["Condition"]["ArnEquals"]["aws:PrincipalArn"])
        _require(
            bool(principals)
            and len(principals) == len(set(principals))
            and all(
                isinstance(arn, str)
                and bool(
                    re.fullmatch(
                        rf"arn:aws:iam::{ACCOUNT}:role/enterprise-analytics-stream-[a-z0-9-]+",
                        arn,
                    )
                )
                for arn in principals
            ),
            "proposed query trust includes a wildcard or invalid future principal",
        )
    current = _document(active, "active query trust")
    expected = baseline["Statement"] + additions["Statement"]
    _require(
        _ordered([_statement(row) for row in current["Statement"]])
        == _ordered([_statement(row) for row in expected]),
        "active query trust differs from preserved baseline plus reviewed additions",
    )


def _decision(value: dict[str, Any], *, boundary_required: bool) -> bool:
    if value.get("MissingContextValues", []) != []:
        return False
    boundary = value.get("PermissionsBoundaryDecisionDetail")
    if boundary is not None and (
        not isinstance(boundary, dict) or boundary.get("AllowedByPermissionsBoundary") is not True
    ):
        return False
    organization = value.get("OrganizationsDecisionDetail")
    if organization is not None and (
        not isinstance(organization, dict) or organization.get("AllowedByOrganizations") is not True
    ):
        return False
    return not boundary_required or boundary is not None


def _simulation(required: list[dict[str, Any]], batches: Any, *, boundary_required: bool) -> None:
    _require(isinstance(batches, list) and bool(batches), "raw simulation batches are absent")
    expected = {row["case_id"]: row for row in required}
    covered: set[str] = set()
    source = f"arn:aws:iam::{ACCOUNT}:role/{EXECUTION_ROLE}"
    for batch in batches:
        _require(isinstance(batch, dict), "simulation batch is malformed")
        _require(batch.get("policy_source_arn") == source, "simulation principal differs")
        actions = batch.get("action_names")
        resources = batch.get("resource_arns")
        _require(
            isinstance(actions, list)
            and len(actions) == 1
            and isinstance(resources, list)
            and bool(resources)
            and len(resources) == len(set(resources)),
            "simulation action/resource binding is malformed",
        )
        cases = [row for row in required if row["action"] == actions[0]]
        _require(bool(cases), "simulation action is outside the reviewed scope")
        _require(
            _ordered(batch.get("context_entries")) == _ordered(cases[0]["context_entries"]),
            "simulation context differs from the required context",
        )
        _require(
            set(resources).issubset({row["resource"] for row in cases}),
            "simulation resource is outside the reviewed scope",
        )
        results = batch.get("evaluation_results")
        _require(isinstance(results, list) and bool(results), "raw simulation results are absent")
        for case in cases:
            if case["resource"] not in resources:
                continue
            _require(case["case_id"] not in covered, "simulation case is duplicated")
            matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for result in results:
                _require(isinstance(result, dict), "simulation result is malformed")
                if result.get("EvalActionName") != case["action"]:
                    continue
                specifics = result.get("ResourceSpecificResults", [])
                _require(isinstance(specifics, list), "resource-specific results are malformed")
                if specifics:
                    for specific in specifics:
                        _require(
                            isinstance(specific, dict), "resource-specific result is malformed"
                        )
                        if specific.get("EvalResourceName") == case["resource"]:
                            matches.append((result, specific))
                elif result.get("EvalResourceName") == case["resource"]:
                    matches.append((result, result))
            _require(
                len(matches) == 1, f"simulation case {case['case_id']} lacks one concrete result"
            )
            outer, concrete = matches[0]
            _require(
                concrete.get("EvalResourceDecision", concrete.get("EvalDecision")) == "allowed"
                and _decision(outer, boundary_required=False)
                and _decision(concrete, boundary_required=False)
                and (
                    not boundary_required
                    or _decision(outer, boundary_required=True)
                    or _decision(concrete, boundary_required=True)
                ),
                f"simulation case {case['case_id']} lacks an allowed context/boundary decision",
            )
            covered.add(case["case_id"])
    _require(covered == set(expected), "required simulation case coverage is incomplete")


def validate_report(
    proposal_content: bytes,
    report: dict[str, Any],
    *,
    collector_source_sha256: str,
    baseline_trust: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fail closed on missing/tampered evidence; never infer workload access."""
    reasons: list[str] = []
    try:
        proposal = json.loads(proposal_content)
        _require(isinstance(proposal, dict), "proposal is malformed")
        _require(isinstance(report, dict), "administrator report is malformed")
        _require(
            report.get("schema_version") == "model-cache-administrator-evidence-v1"
            and report.get("mode") == "administrator-readonly",
            "administrator report schema/mode differs",
        )
        _require(
            report.get("account") == ACCOUNT and report.get("region") == REGION,
            "administrator report account/region differs",
        )
        _require(
            report.get("proposal_sha256") == hashlib.sha256(proposal_content).hexdigest(),
            "administrator report proposal hash differs",
        )
        _require(
            bool(re.fullmatch(r"[a-f0-9]{64}", collector_source_sha256))
            and report.get("collector_source_sha256") == collector_source_sha256,
            "administrator collector source hash differs",
        )
        _require(
            report.get("collection_passed") is True and report.get("failures") == [],
            "administrator collection did not complete without failures",
        )
        _require(
            report.get("effective_workload_access_verified") is False,
            "administrator report incorrectly asserts effective workload verification",
        )
        observed = datetime.fromisoformat(report["observed_at"])
        _require(
            observed.utcoffset() is not None, "administrator observation timestamp lacks timezone"
        )
        current = now or datetime.now(UTC)
        _require(current.utcoffset() is not None, "validation clock lacks timezone")
        _require(
            -timedelta(minutes=5) <= current - observed <= timedelta(hours=24),
            "administrator observation is stale or unexpectedly in the future",
        )
        caller = report.get("caller_arn")
        _require(
            isinstance(caller, str)
            and len(caller.split(":")) > 5
            and caller.split(":")[4] == ACCOUNT,
            "administrator caller account differs",
        )
        roles = report.get("roles")
        _require(
            isinstance(roles, dict) and set(roles) == {EXECUTION_ROLE, QUERY_ROLE},
            "administrator role inventory differs",
        )
        roles = cast(dict[str, Any], roles)
        for name, role in roles.items():
            _require(
                isinstance(role, dict)
                and role.get("role_arn") == f"arn:aws:iam::{ACCOUNT}:role/{name}",
                f"{name}: role identity differs",
            )
            _document(role.get("trust_policy"), name)
            attached = role.get("attached_managed_policies")
            inline = role.get("inline_policies")
            _require(
                isinstance(attached, list) and isinstance(inline, list),
                f"{name}: policy inventory absent",
            )
            arns = [_managed_policy(policy, name) for policy in attached]
            _require(len(arns) == len(set(arns)), f"{name}: duplicate attachment")
            names: set[str] = set()
            for policy in inline:
                _require(
                    isinstance(policy, dict)
                    and isinstance(policy.get("policy_name"), str)
                    and bool(policy["policy_name"])
                    and policy["policy_name"] not in names,
                    f"{name}: inline policy identity absent or duplicated",
                )
                names.add(policy["policy_name"])
                document = _document(policy.get("document"), name)
                if "document_sha256" in policy:
                    _require(
                        policy["document_sha256"]
                        == hashlib.sha256(_encoded(document).encode()).hexdigest(),
                        f"{name}: inline policy content hash differs",
                    )
            if role.get("permissions_boundary") is not None:
                _managed_policy(role["permissions_boundary"], f"{name} boundary")
        _trust(proposal, roles[QUERY_ROLE]["trust_policy"], baseline_trust)
        required = required_simulation_cases(proposal_content)
        _require(
            _ordered(report.get("required_simulation_cases")) == _ordered(required),
            "reported simulation cases differ from the pinned proposal",
        )
        _simulation(
            required,
            report.get("simulation_results"),
            boundary_required=roles[EXECUTION_ROLE].get("permissions_boundary") is not None,
        )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        reasons.append(str(error))
    return {"passed": not reasons, "reasons": reasons, "effective_workload_access_verified": False}
