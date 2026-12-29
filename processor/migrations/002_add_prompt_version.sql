-- Version 2: retain the prompt version used for each processed article.
-- Existing rows are backward-compatible with the original prompt version 1.
ALTER TABLE processed_articles
    ADD COLUMN IF NOT EXISTS prompt_version VARCHAR(100) NOT NULL DEFAULT '1';

UPDATE processed_articles
SET prompt_version = '1'
WHERE prompt_version IS NULL OR prompt_version = '';
