// =============================================================================
// GoSmart DICOM-FHIR Graph Server — Decoupled Full-Text Search Index Schema
// =============================================================================

// -----------------------------------------------------------------------------
// 1. SearchDocument Node Uniqueness Constraints
// -----------------------------------------------------------------------------
CREATE CONSTRAINT search_document_sys_id_unique IF NOT EXISTS FOR (d:SearchDocument) REQUIRE d.id IS UNIQUE;

// -----------------------------------------------------------------------------
// 2. SearchDocument Property Indexes
// -----------------------------------------------------------------------------
CREATE INDEX search_document_test_id_idx IF NOT EXISTS FOR (d:SearchDocument) ON (d.test_id);
CREATE INDEX search_document_target_field_tag_idx IF NOT EXISTS FOR (d:SearchDocument) ON (d.targetFieldTag);

// -----------------------------------------------------------------------------
// 3. Relationship Indexes (:HAS_TEXT & :NOT_HAS_TEXT)
// -----------------------------------------------------------------------------
CREATE INDEX has_text_id_idx IF NOT EXISTS FOR ()-[r:HAS_TEXT]-() ON (r.id);
CREATE INDEX not_has_text_id_idx IF NOT EXISTS FOR ()-[r:NOT_HAS_TEXT]-() ON (r.id);

// -----------------------------------------------------------------------------
// 4. Lucene Full-Text Index on indexed document text
// -----------------------------------------------------------------------------
CREATE FULLTEXT INDEX report_text_fulltext_idx IF NOT EXISTS
FOR (d:SearchDocument)
ON EACH [d.text]
OPTIONS {
  indexConfig: {
    `fulltext.analyzer`: 'standard-no-stop-words',
    `fulltext.eventually_consistent`: false
  }
};
