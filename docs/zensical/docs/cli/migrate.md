# `migrate` Subcommands

Bidirectional storage migration commands (`local` ↔ `GCS` / `S3` / `Azure`),
defined in
[`src/gosmart_graphite/cli/migrate.py`](https://github.com/gosmart-health/gosmart-graphite/blob/main/src/gosmart_graphite/cli/migrate.py).

## Typical Workflow

1. **Dry-run plan** with `migrate plan` to inspect candidate counts, total bytes,
   missing sources, and collisions.
2. **Execute migration** with `migrate start` (defaults to `--verify-mode zero_egress`
   and keeps source files).
3. **Inspect / recover** using `migrate status`, `migrate list`,
   `migrate failures`, `migrate pause`, `migrate resume`, `migrate retry-failed`,
   or `migrate cancel`.
4. **Verify consistency** with `migrate reconcile`.
5. **Optionally clean up or revert** with `migrate purge-source --confirm` or
   `migrate rollback --confirm`.

```bash
# 1. Dry-run plan
uv run gosmart-graphite migrate plan \
    --src file:///data/dicom_storage \
    --dst gs://my-bucket/dicom_storage

# 2. Execute migration (keeps source files by default)
uv run gosmart-graphite migrate start \
    --src file:///data/dicom_storage \
    --dst gs://my-bucket/dicom_storage \
    --workers 4 \
    --verify-mode zero_egress

# 3. Verify Neo4j records match source and destination
uv run gosmart-graphite migrate reconcile \
    --src file:///data/dicom_storage \
    --dst gs://my-bucket/dicom_storage

# 4. After verification, optionally delete migrated source objects
uv run gosmart-graphite migrate purge-source <job_id> --confirm
```

!!! warning "Supported URIs & Local Root Allowlist"
    Storage URIs use the `MediaService` schemes (`file://`, `gs://`, `s3://`,
    `az://`, or Windows UNC). Local roots are validated against
    `GOSMART_GS_STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS` (when empty, defaults to
    `GOSMART_GS_STORAGE_ROOT_URI` plus active `DICOMConfiguration` local roots).

## Summary Matrix

| Subcommand | Required | Key Optional Flags |
|:-----------|:---------|:-------------------|
| [`plan`](#migrate-plan) | `--src`, `--dst` | `--group-id`, `--study-uid`, `--test-id`, `--include-tests` |
| [`start`](#migrate-start) | `--src`, `--dst` | `--workers`, `--verify-mode`, `--keep-representations`, `--delete-source`, `--group-id`, `--study-uid`, `--test-id`, `--include-tests` |
| [`status`](#migrate-status) | `JOB_ID` | — |
| [`list`](#migrate-list) | — | `--limit`, `--include-tests` |
| [`failures`](#migrate-failures) | `JOB_ID` | `--include-resolved` |
| [`resume`](#migrate-resume) | `JOB_ID` | `--workers`, `--include-tests` |
| [`pause`](#migrate-pause) | `JOB_ID` | — |
| [`cancel`](#migrate-cancel) | `JOB_ID` | — |
| [`retry-failed`](#migrate-retry-failed) | `JOB_ID` | `--workers` |
| [`reconcile`](#migrate-reconcile) | `--src`, `--dst` | `--include-tests`, `--test-id` |
| [`purge-source`](#migrate-purge-source) | `JOB_ID`, `--confirm` | — |
| [`rollback`](#migrate-rollback) | `JOB_ID`, `--confirm` | — |

---

## `migrate plan`

Dry-run plan showing candidate counts, bytes, missing sources, and destination
collisions without copying any files or mutating Neo4j.

```bash
uv run gosmart-graphite migrate plan --src SRC_URI --dst DST_URI [OPTIONS]
```

| Option | Type | Required | Default | Description |
|:-------|:-----|:---------|:--------|:------------|
| `--src` | `str` | **Yes** | — | Source storage root URI |
| `--dst` | `str` | **Yes** | — | Destination storage root URI |
| `--group-id` | `str` | No | `None` | Filter by Group ID |
| `--study-uid` | `str` | No | `None` | Filter by Study Instance UID |
| `--test-id` | `str` | No | `None` | Filter by `test_id` |
| `--include-tests` | `bool` | No | `false` | Include ephemeral test instances |

---

## `migrate start`

Create and execute a storage migration job via `StorageMigrationActor`, blocking
until completion. Exits with code `1` if any items fail (`failed_count > 0`).

```bash
uv run gosmart-graphite migrate start --src SRC_URI --dst DST_URI [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--src` | — | `str` | **Yes** | — | Source storage root URI |
| `--dst` | — | `str` | **Yes** | — | Destination storage root URI |
| `--workers` | `-w` | `int` | No | `None` (uses env default) | Worker thread count |
| `--verify-mode` | — | `str` | No | `zero_egress` | Verification mode: `zero_egress` or `sha256_readback` |
| `--keep-representations` | — | `bool` | No | `false` | Keep cached `:HAS_REPRESENTATION` edges instead of invalidating them |
| `--delete-source` | — | `bool` | No | `false` | Delete source files after verified copy and graph commit |
| `--group-id` | — | `str` | No | `None` | Filter by Group ID |
| `--study-uid` | — | `str` | No | `None` | Filter by Study Instance UID |
| `--test-id` | — | `str` | No | `None` | Optional `test_id` scope |
| `--include-tests` | — | `bool` | No | `false` | Include ephemeral test instances |

!!! tip "Verification Modes"
    - `zero_egress` (default): avoids downloading objects back from cloud
      storage during verification.
    - `sha256_readback`: reads back destination objects to verify SHA-256
      integrity (higher egress cost on cloud destinations).

---

## `migrate status`

Show status and counters for a storage migration job.

```bash
uv run gosmart-graphite migrate status JOB_ID
```

| Parameter | Type | Required | Description |
|:----------|:-----|:---------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | Storage migration job ID |

---

## `migrate list`

List recent storage migration jobs in a table.

```bash
uv run gosmart-graphite migrate list [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--limit` | `-l` | `int` | No | `20` | Maximum number of jobs to list |
| `--include-tests` | — | `bool` | No | `false` | Include test migration jobs |

---

## `migrate failures`

List failed items recorded for a migration job.

```bash
uv run gosmart-graphite migrate failures JOB_ID [OPTIONS]
```

| Parameter | Type | Required | Default | Description |
|:----------|:-----|:---------|:--------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | — | Storage migration job ID |
| `--include-resolved` | `bool` | No | `false` | Include previously resolved failures |

---

## `migrate resume`

Resume a paused or interrupted migration job from its last cursor.

```bash
uv run gosmart-graphite migrate resume JOB_ID [OPTIONS]
```

| Parameter | Short | Type | Required | Default | Description |
|:----------|:------|:-----|:---------|:--------|:------------|
| `JOB_ID` | — | `str` (arg) | **Yes** | — | Storage migration job ID to resume |
| `--workers` | `-w` | `int` | No | `None` | Worker thread count |
| `--include-tests` | — | `bool` | No | `false` | Include test instances |

---

## `migrate pause`

Request a pause on a running migration job (sets job status to `PAUSING`).

```bash
uv run gosmart-graphite migrate pause JOB_ID
```

| Parameter | Type | Required | Description |
|:----------|:-----|:---------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | Storage migration job ID to pause |

---

## `migrate cancel`

Cancel a migration job (sets job status to `CANCELLED`).

```bash
uv run gosmart-graphite migrate cancel JOB_ID
```

| Parameter | Type | Required | Description |
|:----------|:-----|:---------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | Storage migration job ID to cancel |

---

## `migrate retry-failed`

Retry unresolved failures recorded for a migration job.

```bash
uv run gosmart-graphite migrate retry-failed JOB_ID [OPTIONS]
```

| Parameter | Short | Type | Required | Default | Description |
|:----------|:------|:-----|:---------|:--------|:------------|
| `JOB_ID` | — | `str` (arg) | **Yes** | — | Storage migration job ID |
| `--workers` | `-w` | `int` | No | `None` | Worker thread count |

---

## `migrate reconcile`

Reconcile Neo4j `:Instance` records against both source and destination storage.

```bash
uv run gosmart-graphite migrate reconcile --src SRC_URI --dst DST_URI [OPTIONS]
```

| Option | Type | Required | Default | Description |
|:-------|:-----|:---------|:--------|:------------|
| `--src` | `str` | **Yes** | — | Source storage root URI |
| `--dst` | `str` | **Yes** | — | Destination storage root URI |
| `--include-tests` | `bool` | No | `false` | Include test instances |
| `--test-id` | `str` | No | `None` | Filter by `test_id` |

---

## `migrate purge-source`

Delete source objects for instances confirmed migrated to the destination.

```bash
uv run gosmart-graphite migrate purge-source JOB_ID --confirm
```

| Parameter | Type | Required | Default | Description |
|:----------|:-----|:---------|:--------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | — | Completed migration job ID |
| `--confirm` | `bool` | **Yes** (safety gate) | `false` | Must be passed to execute deletion; aborts with exit code `1` if omitted |

!!! caution "Irreversible Deletion"
    Always run `migrate reconcile` and verify destination objects before passing
    `--confirm` to `migrate purge-source`.

---

## `migrate rollback`

Restore `:Instance` and `:HAS_INSTANCE` storage URIs from `previous_storage_uri`
where the source object still exists.

```bash
uv run gosmart-graphite migrate rollback JOB_ID --confirm
```

| Parameter | Type | Required | Default | Description |
|:----------|:-----|:---------|:--------|:------------|
| `JOB_ID` | `str` (arg) | **Yes** | — | Migration job ID to roll back |
| `--confirm` | `bool` | **Yes** (safety gate) | `false` | Must be passed to execute rollback; aborts with exit code `1` if omitted |

---

## Related Environment Variables

Defaults for migration behavior can be configured via `.env` (see
[Environment Variables — Storage](../configuration/environment-variables.md#storage)):

- `GOSMART_GS_STORAGE_MIGRATION_MAX_WORKERS` (default: `4`)
- `GOSMART_GS_STORAGE_MIGRATION_CHUNK_BYTES` (default: `8388608` / 8 MiB)
- `GOSMART_GS_STORAGE_MIGRATION_VERIFY_MODE` (default: `zero_egress`)
- `GOSMART_GS_STORAGE_MIGRATION_MAX_RETRIES` (default: `3`)
- `GOSMART_GS_STORAGE_MIGRATION_RETRY_BACKOFF_SEC` (default: `2.0`)
- `GOSMART_GS_STORAGE_MIGRATION_MAX_BANDWIDTH_MBPS` (default: `0.0` / unlimited)
- `GOSMART_GS_STORAGE_MIGRATION_DELETE_SOURCE_DEFAULT` (default: `false`)
- `GOSMART_GS_STORAGE_MIGRATION_BATCH_SIZE` (default: `100`)
- `GOSMART_GS_STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS` (default: `""`)
