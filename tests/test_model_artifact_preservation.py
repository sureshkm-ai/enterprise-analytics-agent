"""New model proposals retain old role access without granting it to new roles."""

import json
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Environment
from aws_cdk.assertions import Template
from pydantic import ValidationError

from infrastructure.agentcore.prepare_workbench_models import (
    BASELINE,
    SELECTION,
    ModelSelection,
    configuration,
    permission_additions,
)
from infrastructure.cdk.streaming_app import StreamingDeploymentConfig, StreamingRuntimeStack

ROOT = Path(__file__).resolve().parents[1]
NEW_SHA = "d" * 64


def proposal() -> tuple[StreamingDeploymentConfig, StreamingDeploymentConfig]:
    baseline = StreamingDeploymentConfig.model_validate_json((ROOT / BASELINE).read_bytes())
    selection = ModelSelection.model_validate_json((ROOT / SELECTION).read_bytes())
    return baseline, configuration(baseline, selection, NEW_SHA)


def test_four_existing_model_roles_keep_both_original_reads_and_new_six_are_minimal(
    tmp_path: Path,
) -> None:
    baseline, config = proposal()
    old = {model.key: model for model in baseline.models}
    app = App(outdir=str(tmp_path / "assembly"), analytics_reporting=False)
    stacks = [
        StreamingRuntimeStack(
            app,
            f"preserved-{model.key}",
            config=config,
            model=model,
            env=Environment(account=config.account, region=config.region),
            allow_unbound_artifact=True,
        )
        for model in config.models
    ]
    app.synth()
    retained_count = new_count = 0
    for model, stack in zip(config.models, stacks, strict=True):
        template = Template.from_stack(stack).to_json()
        statement = next(
            statement
            for resource in template["Resources"].values()
            if resource["Type"] == "AWS::IAM::Policy"
            for statement in resource["Properties"]["PolicyDocument"]["Statement"]
            if "s3:GetObject" in statement["Action"]
        )
        resources = statement["Resource"]
        resources = set(resources if isinstance(resources, list) else [resources])
        if model.key in old:
            retained_count += 1
            prior = old[model.key]
            expected_retained = (
                baseline.retained_artifact_keys
                if prior.retained_artifact_keys is None
                else prior.retained_artifact_keys
            )
            assert model.retained_artifact_keys == (baseline.artifact_key, *expected_retained)
            expected_keys = (config.artifact_key, baseline.artifact_key, *expected_retained)
        else:
            new_count += 1
            assert model.retained_artifact_keys == ()
            expected_keys = (config.artifact_key,)
        assert resources == {f"arn:aws:s3:::{config.code_bucket}/{key}" for key in expected_keys}
        assert statement["Action"] == ["s3:GetObject", "s3:GetObjectVersion"]
    assert (retained_count, new_count) == (4, 6)


def test_role_override_absence_preserves_historical_config_serialization() -> None:
    baseline, _ = proposal()
    for model in baseline.models:
        assert model.retained_artifact_keys is None
        assert "retained_artifact_keys" not in model.model_dump(mode="json")


@pytest.mark.parametrize(
    "keys",
    [
        ["releases/*/agent.zip"],
        ["releases/" + "A" * 64 + "/agent.zip"],
        ["releases/" + "a" * 64 + "/agent.zip"] * 2,
        ["releases/" + char * 64 + "/agent.zip" for char in ("a", "b", "c")],
        ["releases/" + NEW_SHA + "/agent.zip"],
        ["s3://other-bucket/releases/" + "a" * 64 + "/agent.zip"],
    ],
)
def test_per_model_code_preservation_rejects_unreviewed_or_redundant_keys(keys: list[str]) -> None:
    _, config = proposal()
    raw = config.model_dump(mode="json")
    raw["models"][0]["retained_artifact_keys"] = keys
    with pytest.raises(ValidationError):
        StreamingDeploymentConfig.model_validate(raw)


def test_permission_additions_are_three_bounded_exact_additive_policies() -> None:
    baseline, config = proposal()
    result = permission_additions(ROOT, baseline, config)
    policies: dict[str, Any] = result["cloudformation_execution_addition_policies"]
    assert set(policies) == {"roles", "agentcore", "code"}
    assert all(
        len((json.dumps(policy, indent=2) + "\n").encode()) <= 6144 for policy in policies.values()
    )
    grants = [grant for policy in policies.values() for grant in policy["Statement"]]
    assert len(grants) == 6
    assert all(grant["Effect"] == "Allow" and grant["Resource"] != "*" for grant in grants)
    code = policies["code"]["Statement"]
    assert len(code) == 1
    assert code[0]["Resource"] == f"arn:aws:s3:::{config.code_bucket}/{config.artifact_key}"
    assert code[0]["Action"] == ["s3:GetObject", "s3:GetObjectVersion"]
    old = {model.key for model in baseline.models}
    new_roles = {
        f"arn:aws:iam::{config.account}:role/{config.resource_prefix}-{model.key}"
        for model in config.models
        if model.key not in old
    }
    for statement in policies["roles"]["Statement"]:
        assert set(statement["Resource"]) == new_roles
    trust = result["query_role_trust_additions"]
    assert len(trust["Statement"]) == 1
    statement = trust["Statement"][0]
    assert statement["Principal"] == {"AWS": f"arn:aws:iam::{config.account}:root"}
    assert statement["Action"] == "sts:AssumeRole"
    assert set(statement["Condition"]["ArnEquals"]["aws:PrincipalArn"]) == new_roles
    assert all("*" not in arn for arn in statement["Condition"]["ArnEquals"]["aws:PrincipalArn"])
    excluded = {
        f"arn:aws:iam::{config.account}:role/ApprovedDeveloper",
        f"arn:aws:iam::{config.account}:role/enterprise-analytics-dev-agent-runtime",
        f"arn:aws:iam::{config.account}:role/{config.resource_prefix}-nova-lite",
        "arn:aws:iam::999900001111:role/enterprise-analytics-stream-kimi-k3",
    }
    assert not excluded.intersection(statement["Condition"]["ArnEquals"]["aws:PrincipalArn"])
    # The files describe required additive capabilities, never an assertion that
    # denied IAM inspection established missing access or permission to apply.
    assert "missing" not in result and "applied" not in result


def test_administrator_baseline_is_preserved_as_evidence_not_replaced_by_additions() -> None:
    baseline, config = proposal()
    trust: dict[str, Any] = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"AWS": f"arn:aws:iam::{config.account}:role/ExistingDeveloper"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    result = permission_additions(ROOT, baseline, config, query_role_trust_baseline=trust)
    assert result["query_role_trust_baseline"] == trust
    assert result["query_role_trust_additions"] != trust
    trust["Statement"].clear()
    assert result["query_role_trust_baseline"]["Statement"]


@pytest.mark.parametrize(
    "trust",
    [
        {},
        {"Version": "2012-10-17", "Statement": []},
        {"Version": "2012-10-17", "Statement": "not a policy"},
    ],
)
def test_missing_baseline_policy_cannot_be_recorded_as_preserved(trust: dict[str, Any]) -> None:
    baseline, config = proposal()
    with pytest.raises(ValueError, match="complete policy"):
        permission_additions(ROOT, baseline, config, query_role_trust_baseline=trust)
