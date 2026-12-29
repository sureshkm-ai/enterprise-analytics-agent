"""Fresh read-only identity proof for an optional Athena metric cache.

A ready manifest alone does not prove which bytes the current Glue tables read.
This verifier checks their exact schemas/locations, sole source objects, full
checksums and immutable S3 versions before allowing reuse. It creates no clients
and performs no query or mutation. Unavailable proof disables caching for that
request; it never fabricates a dataset identity.
"""

import base64
import json
from hashlib import sha256

from botocore.exceptions import BotoCoreError, ClientError

from enterprise_analytics_agent.adapters.s3_publication import (
    GlueClient,
    PublicationConfig,
    PublicationError,
    S3Client,
    _verify_glue,
    get_ready_manifest,
)
from enterprise_analytics_agent.metric_cache import MetricDataIdentity
from enterprise_analytics_agent.snapshots import SnapshotManifest


def verified_snapshot_identity(
    *,
    manifest: SnapshotManifest,
    s3: S3Client,
    glue: GlueClient,
    config: PublicationConfig,
) -> MetricDataIdentity | None:
    """Verify every lookup, including hits, using the trusted query-role clients.

    Source versions are immutable identifiers, not an assertion that the latest
    object can never change. A replacement version changes this fingerprint even
    if its bytes are identical. Missing checksums/versioning, source drift and
    unavailable reads cause a bypass. No retries are added here.
    """
    try:
        current = get_ready_manifest(
            s3=s3,
            bucket=config.bucket,
            dataset_version=manifest.dataset_version,
            expected_account_id=config.expected_account_id,
        )
        if current != manifest:
            return None
        _verify_glue(current, glue=glue, config=config)
        versions: dict[str, str] = {}
        for table, inventory in sorted(current.tables.items()):
            prefix = inventory.key.rsplit("/", 1)[0] + "/"
            listing = s3.list_objects_v2(
                Bucket=config.bucket,
                Prefix=prefix,
                MaxKeys=2,
                ExpectedBucketOwner=config.expected_account_id,
            )
            contents = listing.get("Contents")
            if (
                listing.get("IsTruncated") is not False
                or not isinstance(contents, list)
                or len(contents) != 1
                or not isinstance(contents[0], dict)
                or contents[0].get("Key") != inventory.key
            ):
                return None
            head = s3.head_object(
                Bucket=config.bucket,
                Key=inventory.key,
                ChecksumMode="ENABLED",
                ExpectedBucketOwner=config.expected_account_id,
            )
            checksum = base64.b64encode(bytes.fromhex(inventory.sha256)).decode("ascii")
            version = head.get("VersionId")
            if (
                head.get("ContentLength") != inventory.size_bytes
                or head.get("ChecksumSHA256") != checksum
                or head.get("ChecksumType", "FULL_OBJECT") != "FULL_OBJECT"
                or not isinstance(version, str)
                or not version.strip()
                or version == "null"
            ):
                return None
            versions[table] = version
        fingerprint = sha256(
            json.dumps(
                {
                    "manifest": current.model_dump(mode="json"),
                    "publication": config.model_dump(mode="json"),
                    "object_versions": versions,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        return MetricDataIdentity(
            backend="athena",
            source=f"s3://{config.bucket}",
            data_version=current.dataset_version,
            fingerprint=fingerprint,
        )
    except (BotoCoreError, ClientError, PublicationError):
        return None
