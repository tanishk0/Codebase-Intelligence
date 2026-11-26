-- Remove failed empty repositories while retaining their job errors and ownership.
begin;

alter table public.index_jobs add column if not exists owner_id uuid;
update public.index_jobs j set owner_id = r.owner_id
from public.repositories r where j.repo_id = r.id and j.owner_id is null;
alter table public.index_jobs alter column repo_id drop not null;

create or replace function public.discard_empty_repository(
    p_job_id uuid, p_worker_id text, p_attempt int
) returns boolean language plpgsql security definer set search_path = public as $$
declare
    failed_repo uuid;
begin
    select repo_id into failed_repo from public.index_jobs
    where id = p_job_id and status = 'failed' and worker_id = p_worker_id and attempt = p_attempt;
    if not found or failed_repo is null then return false; end if;
    -- Serialize against publication so a successfully indexed repository is preserved.
    perform 1 from public.repositories where id = failed_repo for update;
    perform 1 from public.index_jobs
    where id = p_job_id and repo_id = failed_repo and status = 'failed'
      and worker_id = p_worker_id and attempt = p_attempt for update;
    if not found then return false; end if;
    if not exists (select 1 from public.repositories r where r.id = failed_repo
                   and r.active_run_id is null and r.chunk_count = 0)
       or exists (select 1 from public.index_jobs j where j.repo_id = failed_repo
                  and j.status in ('queued', 'running')) then return false; end if;
    -- Detach this failure before the repository's normal cascading deletion.
    update public.index_jobs set repo_id = null where id = p_job_id;
    delete from public.repositories where id = failed_repo;
    return found;
end;
$$;
revoke all on function public.discard_empty_repository(uuid, text, int) from public, anon, authenticated;
grant execute on function public.discard_empty_repository(uuid, text, int) to service_role;

commit;
