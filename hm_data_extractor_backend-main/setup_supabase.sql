-- Run this in your Supabase SQL Editor (Dashboard > SQL Editor > New Query)
-- Creates the table for storing extracted business data.
-- Embedded in Lead Finder: user_id is a plain text tag (Lead Finder uses its own `users`
-- table, not Supabase Auth), so no FK to auth.users. The API uses the service role key,
-- which bypasses RLS. Safe to re-run.

CREATE TABLE IF NOT EXISTS extracted_data (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at      timestamptz DEFAULT now(),
    user_id         text,
    batch_id        text NOT NULL,
    source_url      text,
    mode            text,
    name            text,
    website         text,
    contact_page    text,
    emails          text,
    phone           text,
    address         text,
    state           text,
    license_number  text,
    facebook        text,
    instagram       text,
    twitter         text,
    linkedin        text,
    youtube         text,
    page_url        text,
    website_source  text
);

-- Re-run safe: add user_id if an older table exists without it
ALTER TABLE extracted_data ADD COLUMN IF NOT EXISTS user_id text;

CREATE INDEX IF NOT EXISTS idx_extracted_data_batch ON extracted_data (batch_id);
CREATE INDEX IF NOT EXISTS idx_extracted_data_created ON extracted_data (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_extracted_data_user ON extracted_data (user_id, created_at DESC);

ALTER TABLE extracted_data ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Allow all with service key" ON extracted_data;
CREATE POLICY "Allow all with service key"
    ON extracted_data
    FOR ALL
    USING (true)
    WITH CHECK (true);

NOTIFY pgrst, 'reload schema';
