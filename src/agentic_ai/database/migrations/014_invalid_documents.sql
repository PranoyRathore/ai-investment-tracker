-- A document whose content is wrong (for example a transcript of another company returned
-- under this company's ticker) is marked invalid: the row and the raw file stay for auditing,
-- its passages are removed so no search, extraction or score can use it, and last_error says
-- why. Invalid documents are listed in configs/ingestion.yaml (invalid_documents).

ALTER TABLE documents DROP CONSTRAINT documents_status_check;
ALTER TABLE documents ADD CONSTRAINT documents_status_check
    CHECK (status IN ('pending', 'chunked', 'ready', 'failed', 'needs_attention', 'not_available', 'invalid'));
