// =============================================================================
// GoSmart DICOM-FHIR Graph Server — Storage Migration Schema Constraints
// =============================================================================

CREATE CONSTRAINT storage_migration_job_sys_id_unique IF NOT EXISTS FOR (j:StorageMigrationJob) REQUIRE j.id IS UNIQUE;
CREATE CONSTRAINT storage_migration_failure_sys_id_unique IF NOT EXISTS FOR (f:StorageMigrationFailure) REQUIRE f.id IS UNIQUE;

CREATE INDEX storage_migration_job_status_idx IF NOT EXISTS FOR (j:StorageMigrationJob) ON (j.status);
CREATE INDEX storage_migration_failure_job_idx IF NOT EXISTS FOR (f:StorageMigrationFailure) ON (f.job_id, f.resolved);
