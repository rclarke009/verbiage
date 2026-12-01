-- Report type of an ingested document (engineering, roof, window_test).
-- report_type_source distinguishes automatic classification from a manual correction
-- so reindex does not overwrite a correction.

ALTER TABLE documents ADD COLUMN IF NOT EXISTS report_type TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS report_type_source TEXT;

CREATE INDEX IF NOT EXISTS idx_documents_report_type ON documents(report_type);
