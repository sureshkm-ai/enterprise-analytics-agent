"""Publication identity checks use handwritten data and in-memory SDK fakes only."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import write_snapshot
from test_publication import MemoryGlue, MemoryS3, error

from enterprise_analytics_agent.adapters.athena_cache_identity import verified_snapshot_identity
from enterprise_analytics_agent.adapters.s3_publication import PublicationConfig
from enterprise_analytics_agent.data import DataRow
from enterprise_analytics_agent.snapshots import PreparedSnapshot, manifest_key, prepare_snapshot


class VersionedS3(MemoryS3):
    def __init__(self, prepared: PreparedSnapshot) -> None:
        super().__init__()
        self.head_changes: dict[str, object] = {}
        self.version = "actual-object-version-1"
        self.fail_operation: str | None = None
        for table, inventory in prepared.manifest.tables.items():
            self.objects[inventory.key] = (prepared.directory / f"{table}.parquet").read_bytes()
        self.objects[manifest_key(prepared.manifest.dataset_version)] = (
            prepared.manifest.model_dump_json().encode()
        )

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_operation == "head":
            raise error("AccessDenied")
        return {**super().head_object(**kwargs), "VersionId": self.version, **self.head_changes}

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_operation == "list":
            raise error("AccessDenied")
        response = super().list_objects_v2(**kwargs)
        response["IsTruncated"] = False
        return response

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_operation == "get":
            raise error("AccessDenied")
        return super().get_object(**kwargs)


@pytest.fixture
def prepared(tmp_path: Path, snapshot_rows: dict[str, list[DataRow]]) -> Iterator[PreparedSnapshot]:
    with prepare_snapshot(
        write_snapshot(tmp_path / "source", snapshot_rows), "cache-fixture-v1"
    ) as p:
        yield p


def configuration() -> PublicationConfig:
    return PublicationConfig(
        bucket="analytics-cache-fixture",
        database="analytics_test",
        expected_account_id="123456789012",
    )


def test_current_canonical_objects_and_glue_are_verified_before_identity(
    prepared: PreparedSnapshot,
) -> None:
    config = configuration()
    s3, glue = VersionedS3(prepared), MemoryGlue(prepared, config)
    first = verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
    assert first is not None
    assert first.backend == "athena"
    assert first.source == "s3://analytics-cache-fixture"
    assert first.data_version == "cache-fixture-v1"
    assert len(first.fingerprint) == 64
    assert len(glue.calls) == len(prepared.manifest.tables)
    for operation, arguments in s3.calls:
        assert arguments["ExpectedBucketOwner"] == "123456789012"
        if operation == "head":
            assert arguments["ChecksumMode"] == "ENABLED"
    second = verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
    assert second == first
    # Every call, including a potential cache hit, freshly checks the publication.
    assert len(glue.calls) == 2 * len(prepared.manifest.tables)
    s3.version = "actual-replacement-version-2"
    replaced = verified_snapshot_identity(
        manifest=prepared.manifest, s3=s3, glue=glue, config=config
    )
    assert replaced is not None and replaced != first


@pytest.mark.parametrize(
    "changes",
    [
        {"ChecksumSHA256": None},
        {"ChecksumSHA256": "wrong-checksum"},
        {"ChecksumType": "COMPOSITE"},
        {"ContentLength": 0},
        {"VersionId": None},
        {"VersionId": ""},
        {"VersionId": "null"},
    ],
)
def test_missing_or_inconsistent_source_proof_bypasses_cache(
    prepared: PreparedSnapshot, changes: dict[str, object]
) -> None:
    config = configuration()
    s3, glue = VersionedS3(prepared), MemoryGlue(prepared, config)
    s3.head_changes = changes
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )


@pytest.mark.parametrize("operation", ["get", "list", "head"])
def test_denied_reads_bypass_without_adding_retries(
    prepared: PreparedSnapshot, operation: str
) -> None:
    config = configuration()
    s3, glue = VersionedS3(prepared), MemoryGlue(prepared, config)
    s3.fail_operation = operation
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )
    # The fake raises at the first denied read. No retry loop exists in the verifier.
    assert sum(kind == "get" for kind, _ in s3.calls) <= 1


def test_different_ready_manifest_cannot_reuse_prior_identity(prepared: PreparedSnapshot) -> None:
    config = configuration()
    s3, glue = VersionedS3(prepared), MemoryGlue(prepared, config)
    payload = prepared.manifest.model_dump(mode="json")
    payload["seed"] = 987
    s3.objects[manifest_key(prepared.manifest.dataset_version)] = json.dumps(payload).encode()
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )
    assert not glue.calls


@pytest.mark.parametrize("drift", ["location", "columns", "extra_object", "missing_object"])
def test_glue_or_source_inventory_drift_bypasses(prepared: PreparedSnapshot, drift: str) -> None:
    config = configuration()
    s3, glue = VersionedS3(prepared), MemoryGlue(prepared, config)
    first_key = next(iter(prepared.manifest.tables.values())).key
    first_table = next(iter(glue.tables.values()))
    descriptor = first_table["Table"]["StorageDescriptor"]
    if drift == "location":
        descriptor["Location"] = "s3://wrong-bucket/other-prefix/"
    elif drift == "columns":
        descriptor["Columns"][0]["Type"] = "bigint"
    elif drift == "extra_object":
        s3.objects[first_key.rsplit("/", 1)[0] + "/extra.parquet"] = b"unreviewed"
    else:
        del s3.objects[first_key]
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )


def test_truncated_inventory_does_not_establish_identity(prepared: PreparedSnapshot) -> None:
    class TruncatedS3(VersionedS3):
        def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
            return {**super().list_objects_v2(**kwargs), "IsTruncated": True}

    config = configuration()
    s3, glue = TruncatedS3(prepared), MemoryGlue(prepared, config)
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )


def test_denied_glue_inspection_bypasses(prepared: PreparedSnapshot) -> None:
    class DeniedGlue(MemoryGlue):
        def get_table(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            raise error("AccessDeniedException")

    config = configuration()
    s3, glue = VersionedS3(prepared), DeniedGlue(prepared, config)
    assert (
        verified_snapshot_identity(manifest=prepared.manifest, s3=s3, glue=glue, config=config)
        is None
    )
    assert len(glue.calls) == 1
