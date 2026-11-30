-- Per-category "without enrichment" messages, keyed by message-category id
-- (see constants.MESSAGE_CATEGORIES). Shape: { "<category_id>": {"subject": "...", "message": "..."} }.
-- Safe to re-run.

alter table public.prospect_settings
  add column if not exists category_messages jsonb not null default '{}'::jsonb;
