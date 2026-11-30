-- Per-agent email results: what Elastic Email says happened to each sent email
-- (delivered / opened / clicked / bounced). Run once in Supabase: SQL Editor > New query > paste > Run.

alter table public.prospect_contacts
  add column if not exists mail_status text;
