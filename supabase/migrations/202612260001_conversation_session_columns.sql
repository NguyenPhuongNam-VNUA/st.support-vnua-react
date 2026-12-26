begin;

-- Columns core-ai and the feedback API already rely on. They exist on the live
-- database but were never captured in a migration, so a fresh project lacked them.
alter table public.conversations
  add column if not exists session_id text,
  add column if not exists client_ip text;

alter table public.messages
  add column if not exists client_ip text;

commit;
