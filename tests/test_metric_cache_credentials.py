"""Real runtime factory/proxies/semantic execution, with SDK boundaries faked offline."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_agent import Model, query, tool, turn
from test_athena import SqlSubsetClient
from test_athena_cache_identity import VersionedS3
from test_publication import MemoryGlue
from test_runtime_hosting import runtime_settings as runtime_settings

from enterprise_analytics_agent.adapters.athena import AthenaConfig
from enterprise_analytics_agent.adapters.s3_publication import PublicationConfig
from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.hosting.application import RuntimeApplication
from enterprise_analytics_agent.hosting.cache import runtime_metric_cache
from enterprise_analytics_agent.hosting.config import RuntimeSettings
from enterprise_analytics_agent.hosting.workload import QueryRoleCredentials
from enterprise_analytics_agent.snapshots import prepare_snapshot


@pytest.mark.parametrize("mode", ["enabled", "unverified", "disabled"])
def test_real_query_credentials_runtime_and_athena_miss_then_hit(
    runtime_settings: RuntimeSettings,
    snapshot_dir: Path,
    snapshot_rows: dict[str, list[DataRow]],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    settings = runtime_settings.model_copy(update={"dataset_version": "fixture-v1"})
    monkeypatch.setenv("ANALYTICS_METRIC_CACHE", "{}")
    assert runtime_metric_cache() is None
    if mode != "disabled":
        monkeypatch.setenv("ANALYTICS_METRIC_CACHE", '{"enabled":true,"capacity":7}')
    config = AthenaConfig(
        profile="agentcore-workload",
        region=settings.region,
        database=settings.database,
        workgroup=settings.workgroup,
        output_location=f"s3://{settings.results_bucket}/queries/",
        expected_bucket_owner=settings.account,
    )
    client = SqlSubsetClient(snapshot_rows, config)
    model = Model(turn(tool(arguments=query())), turn(), turn(tool(arguments=query())), turn())
    sdk_calls: list[tuple[str, str, Any]] = []
    sessions: list[dict[str, Any]] = []
    assumptions: list[dict[str, object]] = []

    class Sts:
        def get_caller_identity(self) -> dict[str, str]:
            return {"Account": settings.account}

        def assume_role(self, **kwargs: object) -> dict[str, object]:
            assumptions.append(kwargs)
            return {
                "Credentials": {
                    "AccessKeyId": "offline-key",
                    "SecretAccessKey": "offline-secret",
                    "SessionToken": "offline-token",
                    "Expiration": datetime.now(UTC) + timedelta(seconds=900),
                }
            }

    with prepare_snapshot(snapshot_dir, "fixture-v1") as prepared:
        publication = PublicationConfig(
            bucket=settings.source_bucket,
            database=settings.database,
            expected_account_id=settings.account,
        )
        s3, glue = VersionedS3(prepared), MemoryGlue(prepared, publication)
        if mode == "unverified":
            s3.head_changes["VersionId"] = None

        class Session:
            def __init__(self, assumed: bool) -> None:
                self.assumed = assumed

            def client(self, service_name: str, **kwargs: Any) -> Any:
                sdk_calls.append(("query" if self.assumed else "workload", service_name, kwargs))
                if self.assumed:
                    return {"athena": client, "s3": s3, "glue": glue}[service_name]
                return {"sts": Sts(), "bedrock-runtime": model}[service_name]

        def session(**kwargs: Any) -> Session:
            sessions.append(kwargs)
            assert "profile_name" not in kwargs
            return Session(assumed="aws_access_key_id" in kwargs)

        monkeypatch.setattr("boto3.Session", session)
        app = RuntimeApplication(settings, log=lambda message: None)
        try:
            first = app.invoke({"question": "Show net_revenue for January 2025."})
            before = len(glue.calls)
            second = app.invoke({"question": "Show net_revenue for January 2025."})
            assert first.status == second.status == "answer"
            assert first.answer == second.answer
            assert first.model_dump(mode="json")["results"][0]["rows"][0]["value"] == "32.50"
            assert first.results == second.results
            assert first.diagnostics.model_calls == second.diagnostics.model_calls == 2
            assert len(model.calls) == 4
            starts = sum(operation == "start" for operation, _ in client.calls)
            if mode == "enabled":
                assert starts == 1
                assert first.diagnostics.metric_cache[0]["status"] == "miss"
                assert second.diagnostics.metric_cache[0]["status"] == "hit"
                assert len(glue.calls) == before * 2 == len(prepared.manifest.tables) * 2
                assert len(first.diagnostics.athena) == 1 and second.diagnostics.athena == ()
                assert (
                    second.diagnostics.metric_cache[0]["source_provenance"]
                    == first.diagnostics.athena
                )
            elif mode == "unverified":
                assert starts == 2
                assert [r.diagnostics.metric_cache[0]["status"] for r in (first, second)] == [
                    "bypass",
                    "bypass",
                ]
                assert len(glue.calls) == before * 2
            else:
                assert starts == 2 and not glue.calls
                assert first.diagnostics.metric_cache == second.diagnostics.metric_cache == ()
            assert len(assumptions) == 2  # One verified assumed-role manager per invocation.
            assert all(call["RoleArn"] == settings.query_role_arn for call in assumptions)
            assert {service for scope, service, _ in sdk_calls if scope == "query"} == {
                "s3",
                "athena",
                "glue",
            }
            for _, _, arguments in sdk_calls:
                sdk = arguments["config"]
                assert sdk.retries["total_max_attempts"] == 1
                assert sdk.connect_timeout <= 5 and sdk.read_timeout <= 30
        finally:
            client.close()
            monkeypatch.setenv("ANALYTICS_METRIC_CACHE", "{}")
            assert runtime_metric_cache() is None


def test_query_role_services_still_reject_unapproved_clients(
    runtime_settings: RuntimeSettings,
) -> None:
    class UnusedSession:
        def client(self, service_name: str, **kwargs: Any) -> Any:
            pytest.fail("Invalid services must fail before credential lookup")

    credentials = QueryRoleCredentials(runtime_settings, UnusedSession())
    for service in ("iam", "bedrock-runtime", "sts"):
        with pytest.raises(ValueError, match="Unsupported query-role service"):
            credentials.client(service)
        with pytest.raises(ValueError, match="support only"):
            credentials.call(service, "unused", {})
