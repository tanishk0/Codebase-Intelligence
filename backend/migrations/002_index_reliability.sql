-- Staged publication, claim fencing, and a shared NVIDIA request budget.
begin;

create or replace function public.publish_index_run(
    p_repo_id uuid, p_run_id uuid, p_expected_run_id uuid, p_metadata jsonb,
    p_job_id uuid default null, p_worker_id text default null, p_attempt int default null
) returns boolean language plpgsql security definer set search_path = public as $$
begin
    if p_job_id is not null then
        perform 1 from public.index_jobs
        where id = p_job_id and repo_id = p_repo_id and status = 'running'
          and worker_id = p_worker_id and attempt = p_attempt
          and lease_expires_at > clock_timestamp()
        for update;
        if not found then return false; end if;
    end if;
    -- Retrying an acknowledged-lost publication is harmless.
    perform 1 from public.repositories where id = p_repo_id for update;
    if exists (select 1 from public.repositories where id = p_repo_id and active_run_id = p_run_id) then
        return true;
    end if;
    update public.repositories set
        active_run_id = p_run_id,
        chunk_count = (p_metadata->>'chunk_count')::int,
        embed_model = p_metadata->>'embed_model',
        embedding_dim = (p_metadata->>'embedding_dim')::int,
        repo_summary = coalesce(p_metadata->>'repo_summary', ''),
        file_hashes = coalesce(p_metadata->'file_hashes', '{}'::jsonb),
        pipeline_version = coalesce(p_metadata->>'pipeline_version', ''),
        file_edges = coalesce(p_metadata->'file_edges', '{}'::jsonb),
        indexed_at = now()
    where id = p_repo_id and active_run_id is not distinct from p_expected_run_id;
    return found;
end;
$$;

create or replace function public.discard_index_run(p_repo_id uuid, p_run_id uuid)
returns void language plpgsql security definer set search_path = public as $$
begin
    -- Serialize cleanup with publication; never delete a published run.
    perform 1 from public.repositories where id = p_repo_id for update;
    delete from public.code_chunks
    where repo_id = p_repo_id and run_id = p_run_id
      and not exists (select 1 from public.repositories where id = p_repo_id and active_run_id = p_run_id);
end;
$$;

create table if not exists public.nvidia_request_limits (
    key text primary key,
    last_request timestamptz not null default '-infinity',
    last_background timestamptz not null default '-infinity'
);
alter table public.nvidia_request_limits enable row level security;
revoke all on public.nvidia_request_limits from public, anon, authenticated;
grant all on public.nvidia_request_limits to service_role;

create or replace function public.try_nvidia_request(
    p_key text, p_interval float, p_background_interval float, p_background boolean
) returns float language plpgsql security definer set search_path = public as $$
declare
    limits public.nvidia_request_limits;
    current_time_utc timestamptz;
    ready timestamptz;
begin
    insert into public.nvidia_request_limits (key) values (p_key) on conflict do nothing;
    select * into limits from public.nvidia_request_limits where key = p_key for update;
    current_time_utc := clock_timestamp();
    ready := limits.last_request + make_interval(secs => greatest(0, p_interval));
    if p_background then
        ready := greatest(ready, limits.last_background + make_interval(secs => greatest(0, p_background_interval)));
    end if;
    if ready > current_time_utc then
        return extract(epoch from ready - current_time_utc)::float;
    end if;
    update public.nvidia_request_limits set last_request = current_time_utc,
        last_background = case when p_background then current_time_utc else last_background end
    where key = p_key;
    return 0;
end;
$$;

revoke all on function public.publish_index_run(uuid, uuid, uuid, jsonb, uuid, text, int),
    public.discard_index_run(uuid, uuid), public.try_nvidia_request(text, float, float, boolean)
    from public, anon, authenticated;
grant execute on function public.publish_index_run(uuid, uuid, uuid, jsonb, uuid, text, int),
    public.discard_index_run(uuid, uuid), public.try_nvidia_request(text, float, float, boolean)
    to service_role;

commit;
