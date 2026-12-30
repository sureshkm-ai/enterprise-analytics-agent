"""Administrator-only, read-only policy/attachment evidence for a frozen proposal.

Run in the administrator's CloudShell, not through the development profile. This
module performs no work on import and has no IAM mutation, Runtime/model invocation
or Athena query method. Policy simulations do not prove future workload access.

IAM role-ARN conditions:
https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html
https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_principal.html
https://docs.aws.amazon.com/boto3/latest/reference/services/iam/client/simulate_principal_policy.html
"""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from botocore.exceptions import BotoCoreError, ClientError

ACCOUNT = "453711491609"
REGION = "us-west-2"
EXECUTION_ROLE = f"cdk-hnb659fds-cfn-exec-role-{ACCOUNT}-{REGION}"
QUERY_ROLE = "enterprise-analytics-dev-query-executor"
_RETAINED_MODELS = ("nova-lite", "deepseek-v3-2", "qwen3-235b", "mistral-large-3")


def _simulation_context() -> list[dict[str, object]]:
    return [
        {"ContextKeyName": name, "ContextKeyValues": [value], "ContextKeyType": "string"}
        for name, value in (
            ("aws:RequestedRegion", REGION),
            ("aws:PrincipalAccount", ACCOUNT),
            ("aws:RequestTag/Project", "enterprise-analytics-stream"),
            ("aws:ResourceTag/Project", "enterprise-analytics-stream"),
            ("iam:PassedToService", "bedrock-agentcore.amazonaws.com"),
        )
    ]


def required_simulation_cases(proposal_content: bytes) -> list[dict[str, Any]]:
    """Derive exact precreation CFN capability checks, never a wildcard grant."""
    proposal = json.loads(proposal_content)
    pairs: set[tuple[str, str]] = set()
    for policy in proposal["cloudformation_execution_addition_policies"].values():
        for statement in policy["Statement"]:
            actions = statement["Action"]
            resources = statement["Resource"]
            for action in actions if isinstance(actions, list) else [actions]:
                for resource in resources if isinstance(resources, list) else [resources]:
                    if resource.endswith("*") and resource != "*":
                        resource = resource[:-1] + "reviewed-proof"
                    if "*" in resource or "?" in resource:
                        raise ValueError("Simulation requires concrete reviewed resource ARNs")
                    pairs.add((action, resource))
    roles = {
        f"arn:aws:iam::{ACCOUNT}:role/enterprise-analytics-stream-{key}" for key in _RETAINED_MODELS
    }
    for statement in proposal["query_role_trust_additions"]["Statement"]:
        principals = statement["Condition"]["ArnEquals"]["aws:PrincipalArn"]
        roles.update(principals if isinstance(principals, list) else [principals])
    prefix = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:"
    directory = prefix + "workload-identity-directory/default"
    pairs.add(("bedrock-agentcore:TagResource", directory))
    pairs.add(("bedrock-agentcore:CreateWorkloadIdentity", directory))
    for role in roles:
        name = role.rsplit("/", 1)[1]
        expected = f"arn:aws:iam::{ACCOUNT}:role/enterprise-analytics-stream-"
        if not role.startswith(expected) or any(value in role for value in ("*", "?")):
            raise ValueError("Only exact reviewed runtime role identities may be simulated")
        model = name.removeprefix("enterprise-analytics-stream-")
        runtime_name = "enterprise_analytics_stream_" + model.replace("-", "_")
        runtime = prefix + f"runtime/{runtime_name}-reviewed-proof"
        endpoint = runtime + "/runtime-endpoint/DEFAULT"
        identity = directory + f"/workload-identity/{runtime_name}-reviewed-proof"
        for action, resources in (
            ("CreateAgentRuntime", (runtime,)),
            ("CreateAgentRuntimeEndpoint", (runtime, endpoint)),
            ("TagResource", (runtime, endpoint, identity)),
            ("GetAgentRuntime", (runtime,)),
            ("UpdateAgentRuntime", (runtime,)),
            ("DeleteAgentRuntime", (runtime,)),
            ("GetAgentRuntimeEndpoint", (endpoint,)),
            ("UpdateAgentRuntimeEndpoint", (endpoint,)),
            ("DeleteAgentRuntimeEndpoint", (endpoint,)),
            ("PutResourcePolicy", (runtime, endpoint)),
            ("GetResourcePolicy", (runtime, endpoint)),
            ("DeleteResourcePolicy", (runtime, endpoint)),
            ("CreateWorkloadIdentity", (identity,)),
            ("GetWorkloadIdentity", (identity,)),
            ("DeleteWorkloadIdentity", (identity,)),
        ):
            pairs.update(("bedrock-agentcore:" + action, resource) for resource in resources)
    return [
        {
            "case_id": hashlib.sha256(f"{action}\n{resource}".encode()).hexdigest()[:20],
            "action": action,
            "resource": resource,
            "context_entries": _simulation_context(),
        }
        for action, resource in sorted(pairs)
    ]


def _simulate(iam: Any, cases: list[dict[str, Any]]) -> list[dict[str, object]]:
    by_action: dict[str, list[str]] = {}
    for case in cases:
        by_action.setdefault(case["action"], []).append(case["resource"])
    batches: list[dict[str, object]] = []
    for action, resources in by_action.items():
        arguments: dict[str, Any] = {
            "PolicySourceArn": f"arn:aws:iam::{ACCOUNT}:role/{EXECUTION_ROLE}",
            "ActionNames": [action],
            "ResourceArns": resources,
            "ContextEntries": _simulation_context(),
            "MaxItems": 1000,
        }
        results: list[Any] = []
        seen: set[str] = set()
        for _ in range(100):
            page = iam.simulate_principal_policy(**arguments)
            if not isinstance(page.get("EvaluationResults"), list):
                raise ValueError("IAM simulation returned an invalid result inventory")
            results.extend(page["EvaluationResults"])
            if page.get("IsTruncated", False) is False:
                break
            marker = page.get("Marker")
            if not isinstance(marker, str) or not marker or marker in seen:
                raise ValueError("IAM simulation returned invalid pagination")
            seen.add(marker)
            arguments["Marker"] = marker
        else:
            raise ValueError("IAM simulation exceeded its bounded page budget")
        batches.append(
            {
                "policy_source_arn": arguments["PolicySourceArn"],
                "action_names": arguments["ActionNames"],
                "resource_arns": resources,
                "context_entries": arguments["ContextEntries"],
                "evaluation_results": results,
            }
        )
    return batches


def _case_allowed(
    case: dict[str, Any], batches: list[dict[str, object]], *, boundary_required: bool = False
) -> bool:
    candidates: list[bool] = []
    for batch in batches:
        for result in cast(list[dict[str, Any]], batch["evaluation_results"]):
            if result.get("EvalActionName") != case["action"]:
                continue
            resources = result.get("ResourceSpecificResults", [])
            specific = [r for r in resources if r.get("EvalResourceName") == case["resource"]]
            if not specific and result.get("EvalResourceName") != case["resource"]:
                continue
            if (
                result.get("MissingContextValues")
                or result.get("PermissionsBoundaryDecisionDetail", {}).get(
                    "AllowedByPermissionsBoundary"
                )
                is False
            ):
                return False
            if result.get("OrganizationsDecisionDetail", {}).get("AllowedByOrganizations") is False:
                return False
            if specific:
                candidates.extend(
                    r.get("EvalResourceDecision") == "allowed"
                    and not r.get("MissingContextValues")
                    and r.get("PermissionsBoundaryDecisionDetail", {}).get(
                        "AllowedByPermissionsBoundary"
                    )
                    is not False
                    and (
                        not boundary_required
                        or r.get("PermissionsBoundaryDecisionDetail", {}).get(
                            "AllowedByPermissionsBoundary"
                        )
                        is True
                        or result.get("PermissionsBoundaryDecisionDetail", {}).get(
                            "AllowedByPermissionsBoundary"
                        )
                        is True
                    )
                    and r.get("OrganizationsDecisionDetail", {}).get("AllowedByOrganizations")
                    is not False
                    for r in specific
                )
            elif result.get("EvalResourceName") == case["resource"]:
                candidates.append(
                    result.get("EvalDecision") == "allowed"
                    and (
                        not boundary_required
                        or result.get("PermissionsBoundaryDecisionDetail", {}).get(
                            "AllowedByPermissionsBoundary"
                        )
                        is True
                    )
                )
    return bool(candidates) and all(candidates)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _pages(client: Any, operation: str, field: str, role: str) -> list[Any]:
    values: list[Any] = []
    marker: str | None = None
    seen: set[str] = set()
    for _ in range(100):
        result = getattr(client, operation)(
            RoleName=role, MaxItems=100, **({"Marker": marker} if marker is not None else {})
        )
        items = result.get(field)
        if not isinstance(items, list):
            raise ValueError(f"{operation} returned an invalid {field} inventory")
        values.extend(items)
        if result.get("IsTruncated", False) is False:
            return values
        marker = result.get("Marker")
        if not isinstance(marker, str) or not marker or marker in seen:
            raise ValueError(f"{operation} returned an invalid pagination marker")
        seen.add(marker)
    raise ValueError(f"{operation} exceeded its bounded page budget")


def _managed_policy(iam: Any, arn: str) -> dict[str, object]:
    policy = iam.get_policy(PolicyArn=arn)["Policy"]
    version = policy["DefaultVersionId"]
    result = iam.get_policy_version(PolicyArn=arn, VersionId=version)["PolicyVersion"]
    if (
        policy.get("Arn") != arn
        or not isinstance(version, str)
        or result.get("IsDefaultVersion") is not True
        or iam.get_policy(PolicyArn=arn)["Policy"]["DefaultVersionId"] != version
        or not isinstance(result.get("Document"), dict)
    ):
        raise ValueError("The managed policy's active default version could not be established")
    document = result["Document"]
    return {
        "policy_arn": arn,
        "default_version_id": version,
        "document": document,
        "document_sha256": _digest(document),
    }


def _role(iam: Any, name: str) -> dict[str, object]:
    role = iam.get_role(RoleName=name)["Role"]
    arn = f"arn:aws:iam::{ACCOUNT}:role/{name}"
    if role.get("Arn") != arn or not isinstance(role.get("AssumeRolePolicyDocument"), dict):
        raise ValueError("The selected IAM role identity or trust document differs")
    attached = _pages(iam, "list_attached_role_policies", "AttachedPolicies", name)
    inline = _pages(iam, "list_role_policies", "PolicyNames", name)
    policies = [_managed_policy(iam, item["PolicyArn"]) for item in attached]
    boundary = role.get("PermissionsBoundary")
    return {
        "role_arn": arn,
        "trust_policy": role["AssumeRolePolicyDocument"],
        "attached_managed_policies": policies,
        "inline_policies": [
            {
                "policy_name": policy,
                "document": iam.get_role_policy(RoleName=name, PolicyName=policy)["PolicyDocument"],
            }
            for policy in inline
        ],
        "permissions_boundary": (
            _managed_policy(iam, boundary["PermissionsBoundaryArn"])
            if boundary is not None
            else None
        ),
    }


def collect_report(
    proposal_content: bytes,
    *,
    sts: Any,
    iam: Any,
    now: datetime | None = None,
) -> dict[str, object]:
    """Collect explicit administrator evidence; missing reads fail collection.

    A successful collection is not a simulation, workload inference test, grant
    application or deployment approval. An absent exact document match is not a
    finding of missing permission: another attached policy may cover it.
    """
    proposal = json.loads(proposal_content)
    required = proposal["cloudformation_execution_addition_policies"]
    report: dict[str, Any] = {
        "schema_version": "model-cache-administrator-evidence-v1",
        "mode": "administrator-readonly",
        "observed_at": (now or datetime.now(UTC)).isoformat(),
        "account": ACCOUNT,
        "region": REGION,
        "proposal_sha256": hashlib.sha256(proposal_content).hexdigest(),
        "collector_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "collection_passed": False,
        "effective_workload_access_verified": False,
        "coverage_note": (
            "Policy content, attachments and CFN-role simulation with recorded context only. "
            "Missing exact-document matches do not establish missing access. "
            "Future workload access requires live validation."
        ),
        "roles": {},
        "failures": [],
    }
    operation = "sts:GetCallerIdentity"
    try:
        identity = sts.get_caller_identity()
        caller = identity.get("Arn")
        if (
            identity.get("Account") != ACCOUNT
            or not isinstance(caller, str)
            or len(caller.split(":")) < 6
            or caller.split(":")[4] != ACCOUNT
        ):
            raise ValueError("Administrator identity resolves to a different account")
        report["caller_arn"] = caller
        for name in (EXECUTION_ROLE, QUERY_ROLE):
            operation = f"iam:CollectRolePolicies:{name}"
            report["roles"][name] = _role(iam, name)
        execution = report["roles"][EXECUTION_ROLE]
        report["proposal_exact_document_attachments"] = {
            name: {
                "proposed_document_sha256": _digest(document),
                "matching_attached_policy_arns": [
                    policy["policy_arn"]
                    for policy in execution["attached_managed_policies"]
                    if policy["document_sha256"] == _digest(document)
                ],
            }
            for name, document in required.items()
        }
        report["proposed_query_trust_additions"] = proposal["query_role_trust_additions"]
        operation = "iam:SimulatePrincipalPolicy"
        cases = required_simulation_cases(proposal_content)
        report["required_simulation_cases"] = cases
        simulations = _simulate(iam, cases)
        report["simulation_results"] = simulations
        report["simulation_coverage"] = [
            {
                "case_id": case["case_id"],
                "allowed": _case_allowed(
                    case,
                    simulations,
                    boundary_required=execution["permissions_boundary"] is not None,
                ),
            }
            for case in cases
        ]
        report["simulation_coverage_passed"] = all(
            result["allowed"] for result in report["simulation_coverage"]
        )
        report["collection_passed"] = True
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError) as exc:
        failure: dict[str, object] = {"operation": operation, "error_type": type(exc).__name__}
        if isinstance(exc, ClientError):
            failure["collection_scope"] = operation
            service = "sts" if operation == "sts:GetCallerIdentity" else "iam"
            failure["operation"] = f"{service}:{exc.operation_name}"
            failure["aws_code"] = str(exc.response.get("Error", {}).get("Code", "Unknown"))
            failure["aws_message"] = str(exc.response.get("Error", {}).get("Message", ""))
            failure["aws_request_id"] = str(
                exc.response.get("ResponseMetadata", {}).get("RequestId", "")
            )
        else:
            failure["message"] = str(exc)
        report["failures"].append(failure)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--administrator-read-only", action="store_true", required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error("Use a new output file; preserve earlier administrator evidence")
    content = args.proposal.read_bytes()
    import boto3
    from botocore.config import Config

    config = Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 1})
    session = boto3.Session(region_name=REGION)  # Administrator CloudShell credentials; no profile.
    report = collect_report(
        content,
        sts=session.client("sts", config=config),
        iam=session.client("iam", config=config),
    )
    serialized = json.dumps(report, indent=2) + "\n"
    with args.output.open("x") as stream:
        stream.write(serialized)
    print(
        json.dumps(
            {
                "output": str(args.output),
                "sha256": hashlib.sha256(serialized.encode()).hexdigest(),
                "collection_passed": report["collection_passed"],
                "simulation_coverage_passed": report.get("simulation_coverage_passed", False),
                "effective_workload_access_verified": False,
            }
        )
    )
    return 0 if report["collection_passed"] and report.get("simulation_coverage_passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
