"""Deployment inspection adds bounded reads, never mutation/inference retries."""

import json
from pathlib import Path
from typing import Any

import pytest
from test_operator_reads import MODEL_CACHE_READS, Session, timeout

from enterprise_analytics_agent.adapters.operator_reads import ReadPool

INSPECTION_CASES = [
    (
        "bedrock",
        "get_inference_profile",
        {"inferenceProfileIdentifier": "us.amazon.nova-lite-v1:0"},
    ),
    ("bedrock", "get_foundation_model_availability", {"modelId": "google.gemma-3-12b-it"}),
    ("bedrock-agentcore-control", "list_agent_runtimes", {"maxResults": 100}),
    ("athena", "get_work_group", {"WorkGroup": "reviewed-workgroup"}),
    ("s3", "get_object", {"Bucket": "reviewed-source", "Key": "manifests/retail-v1.json"}),
    ("cloudformation", "describe_stack_events", {"StackName": "reviewed-stack"}),
    ("cloudformation", "list_stack_resources", {"StackName": "reviewed-stack"}),
]


def test_all_new_read_boundaries_have_actual_retry_cases() -> None:
    assert {(service, operation) for service, operation, _ in INSPECTION_CASES} == MODEL_CACHE_READS


@pytest.mark.parametrize(
    "service,operation,arguments",
    INSPECTION_CASES,
)
def test_new_inspection_reads_keep_bounded_retry_and_diagnostic_controls(
    tmp_path: Path, service: str, operation: str, arguments: dict[str, Any]
) -> None:
    sdk = Session([timeout()])
    journal = tmp_path / "reads.jsonl"
    pool = ReadPool(sdk, journal, monotonic=lambda: 0, sleep=lambda seconds: None)
    getattr(pool.view(120, "model-cache-inspection").client(service), operation)(**arguments)
    assert sdk.calls == 2
    events = [json.loads(line) for line in journal.read_text().splitlines()]
    failures = [event for event in events if event["event"] == "failed"]
    assert len(failures) == 1 and failures[0]["will_retry"] is True
    assert failures[0]["service"] == service and failures[0]["operation"] == operation
    assert "NEVER_LOG_THIS" not in journal.read_text()


@pytest.mark.parametrize(
    "service,operation",
    [
        ("bedrock", "invoke_model"),
        ("bedrock-runtime", "converse"),
        ("bedrock-agentcore", "invoke_agent_runtime"),
        ("bedrock-agentcore-control", "create_agent_runtime"),
        ("cloudformation", "delete_stack"),
        ("athena", "start_query_execution"),
        ("iam", "get_role"),
    ],
)
def test_new_read_allowlist_does_not_enable_billable_calls_or_iam_inspection(
    service: str, operation: str
) -> None:
    sdk = Session([])
    with pytest.raises(ValueError):
        getattr(
            ReadPool(sdk, monotonic=lambda: 0).view(120, "model-cache-inspection").client(service),
            operation,
        )()
    assert sdk.calls == 0
