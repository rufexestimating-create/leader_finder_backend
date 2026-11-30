-- With enrichment: the subject the AI wrote for this company (empty = use the template's subject)
alter table public.prospect_contacts
  add column if not exists ai_subject text not null default '';
