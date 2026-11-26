-- Copy and paste this entire file into your Supabase Dashboard -> SQL Editor and click "Run".
-- Safe to re-run: every statement is idempotent.

-- 1. Enable required extensions
create extension if not exists vector;

-- 2. Repositories table (tracks indexed GitHub repositories + repo-level summary)
create table if not exists public.repositories (
    id uuid primary key default gen_random_uuid(),
    repo_url text not null,
    branch text not null default 'main',
    chunk_count integer not null default 0,
    active_run_id uuid,
    embed_model text,
    embedding_dim integer,
    repo_summary text not null default '',
    file_hashes jsonb not null default '{}'::jsonb,
    indexed_at timestamptz not null default now()
);

alter table public.repositories add column if not exists active_run_id uuid;
alter table public.repositories add column if not exists embed_model text;
alter table public.repositories add column if not exists embedding_dim integer;
alter table public.repositories add column if not exists repo_summary text not null default '';
alter table public.repositories add column if not exists file_hashes jsonb not null default '{}'::jsonb;
alter table public.repositories add column if not exists owner_id uuid;

-- 3. Code chunks table (AST chunks, file summaries, symbol metadata, dependency graph, FTS tsvector, and 1024-dim vector)
create table if not exists public.code_chunks (
    id bigserial primary key,
    repo_id uuid not null references public.repositories(id) on delete cascade,
    run_id uuid not null,
    file_path text not null,
    content text not null,
    start_line integer not null,
    end_line integer not null,
    node_type text not null,
    parent_class text not null default '',
    symbol_name text not null default '',
    imports text[] not null default '{}',
    imported_by text[] not null default '{}',
    calls text[] not null default '{}',
    called_by text[] not null default '{}',
    inherits_from text[] not null default '{}',
    search_text text not null default '',
    fts tsvector generated always as (to_tsvector('english', search_text)) stored,
    embedding vector(1024) not null,
    created_at timestamptz not null default now()
);

alter table public.code_chunks add column if not exists run_id uuid;
alter table public.code_chunks add column if not exists symbol_name text not null default '';
alter table public.code_chunks add column if not exists imports text[] not null default '{}';
alter table public.code_chunks add column if not exists imported_by text[] not null default '{}';
alter table public.code_chunks add column if not exists calls text[] not null default '{}';
alter table public.code_chunks add column if not exists called_by text[] not null default '{}';
alter table public.code_chunks add column if not exists inherits_from text[] not null default '{}';
alter table public.code_chunks add column if not exists search_text text not null default '';
alter table public.code_chunks add column if not exists search_terms text[] not null default '{}';
alter table public.code_chunks add column if not exists fts tsvector
    generated always as (to_tsvector('english', search_text)) stored;

update public.code_chunks
set search_terms = array_remove(regexp_split_to_array(lower(search_text), '[^a-z0-9_]+'), '')
where cardinality(search_terms) = 0 and search_text <> '';

-- 4. Indexes for fast filtering, symbol lookup, full-text search (GIN), & HNSW cosine vector search
create index if not exists idx_code_chunks_repo_id on public.code_chunks(repo_id);
create index if not exists idx_code_chunks_repo_run on public.code_chunks(repo_id, run_id);
create index if not exists idx_code_chunks_symbol on public.code_chunks(repo_id, symbol_name);
create index if not exists idx_code_chunks_file_path on public.code_chunks(repo_id, file_path);
create index if not exists idx_code_chunks_fts on public.code_chunks using gin (fts);
create index if not exists idx_code_chunks_search_terms on public.code_chunks using gin (search_terms);

create index if not exists idx_code_chunks_embedding_hnsw
    on public.code_chunks
    using hnsw (embedding vector_cosine_ops);

-- 5. Multi-turn conversations and messages tables (stores cited chunk IDs for follow-up carry-over)
create table if not exists public.conversations (
    id uuid primary key default gen_random_uuid(),
    repo_id uuid references public.repositories(id) on delete cascade,
    title text not null default '',
    rolling_summary text not null default '',
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.messages (
    id bigserial primary key,
    conversation_id uuid not null references public.conversations(id) on delete cascade,
    role text not null check (role in ('user', 'assistant')),
    content text not null,
    standalone_query text not null default '',
    cited_chunk_ids bigint[] not null default '{}',
    created_at timestamptz not null default now()
);

create index if not exists idx_messages_conversation_id on public.messages(conversation_id, created_at);
create index if not exists idx_conversations_repo_updated on public.conversations(repo_id, updated_at desc);
alter table public.conversations add column if not exists owner_id uuid;

-- 6. Unified Hybrid Search RPC: Reciprocal Rank Fusion (RRF) combining pgvector semantic search
--    + Postgres full-text keyword search
drop function if exists public.hybrid_search_code_chunks(vector, text, uuid, int, int);

create or replace function public.hybrid_search_code_chunks(
    query_embedding vector(1024),
    query_text text,
    match_repo_id uuid default null,
    match_count int default 30,
    rrf_k int default 60
)
returns table (
    id bigint,
    repo_id uuid,
    file_path text,
    content text,
    start_line int,
    end_line int,
    node_type text,
    parent_class text,
    symbol_name text,
    imports text[],
    imported_by text[],
    calls text[],
    called_by text[],
    inherits_from text[],
    similarity float,
    fts_rank float,
    rrf_score float
)
language sql stable
set search_path = public, extensions
as $$
    with active_chunks as (
        select cc.*
        from public.code_chunks cc
        join public.repositories r
          on r.id = cc.repo_id
         and r.active_run_id = cc.run_id
        where (match_repo_id is null or cc.repo_id = match_repo_id)
    ),
    ts_q as (
        select
            case
                when plainto_tsquery('english', coalesce(query_text, ''))::text = '' then null::tsquery
                else replace(plainto_tsquery('english', query_text)::text, ' & ', ' | ')::tsquery
            end as q
    ),
    semantic as (
        select
            ac.id,
            1 - (ac.embedding <=> query_embedding) as sim,
            row_number() over (order by ac.embedding <=> query_embedding) as vec_rank
        from active_chunks ac
        order by ac.embedding <=> query_embedding
        limit match_count * 2
    ),
    keyword as (
        select
            ac.id,
            ts_rank_cd(ac.fts, ts_q.q) as kw_score,
            row_number() over (
                order by ts_rank_cd(ac.fts, ts_q.q) desc
            ) as fts_pos
        from active_chunks ac
        cross join ts_q
        where ts_q.q is not null
          and ac.fts @@ ts_q.q
        order by kw_score desc
        limit match_count * 2
    ),
    fused as (
        select
            coalesce(s.id, k.id) as id,
            coalesce(s.sim, 0.0) as similarity,
            coalesce(k.kw_score, 0.0) as fts_rank,
            coalesce(1.0 / (rrf_k + s.vec_rank), 0.0)
              + coalesce(1.0 / (rrf_k + k.fts_pos), 0.0) as rrf_score
        from semantic s
        full outer join keyword k on s.id = k.id
    )
    select
        ac.id,
        ac.repo_id,
        ac.file_path,
        ac.content,
        ac.start_line,
        ac.end_line,
        ac.node_type,
        ac.parent_class,
        ac.symbol_name,
        ac.imports,
        ac.imported_by,
        ac.calls,
        ac.called_by,
        ac.inherits_from,
        f.similarity,
        f.fts_rank,
        f.rrf_score
    from fused f
    join active_chunks ac on ac.id = f.id
    order by f.rrf_score desc, f.similarity desc
    limit match_count;
$$;

grant execute on function public.hybrid_search_code_chunks(vector, text, uuid, int, int)
    to service_role;

-- 7. True BM25 hybrid retrieval. Vector and BM25 candidates are fetched independently
-- by the API and fused there with reciprocal-rank fusion.
create or replace function public.semantic_search_code_chunks(
    query_embedding vector(1024),
    match_repo_id uuid default null,
    match_count int default 30
)
returns table (
    id bigint, repo_id uuid, file_path text, content text, start_line int, end_line int,
    node_type text, parent_class text, symbol_name text, imports text[], imported_by text[],
    calls text[], called_by text[], inherits_from text[], similarity float
)
language sql stable
set search_path = public, extensions
as $$
    select cc.id, cc.repo_id, cc.file_path, cc.content, cc.start_line, cc.end_line,
           cc.node_type, cc.parent_class, cc.symbol_name, cc.imports, cc.imported_by,
           cc.calls, cc.called_by, cc.inherits_from,
           (1 - (cc.embedding <=> query_embedding))::float as similarity
    from public.code_chunks cc
    join public.repositories r on r.id = cc.repo_id and r.active_run_id = cc.run_id
    where match_repo_id is null or cc.repo_id = match_repo_id
    order by cc.embedding <=> query_embedding
    limit match_count;
$$;

create or replace function public.bm25_search_code_chunks(
    query_text text,
    match_repo_id uuid default null,
    match_count int default 30
)
returns table (
    id bigint, repo_id uuid, file_path text, content text, start_line int, end_line int,
    node_type text, parent_class text, symbol_name text, imports text[], imported_by text[],
    calls text[], called_by text[], inherits_from text[], bm25_score float
)
language sql stable
set search_path = public, extensions
as $$
    with query_terms as (
        select distinct terms.term
        from unnest(array_remove(regexp_split_to_array(lower(coalesce(query_text, '')), '[^a-z0-9_]+'), '')) as terms(term)
        where length(terms.term) >= 2
    ),
    active_chunks as materialized (
        select cc.*, cardinality(cc.search_terms) as doc_length
        from public.code_chunks cc
        join public.repositories r on r.id = cc.repo_id and r.active_run_id = cc.run_id
        where match_repo_id is null or cc.repo_id = match_repo_id
    ),
    corpus as (
        select count(*)::float as document_count, greatest(avg(doc_length), 1)::float as average_length
        from active_chunks
    ),
    document_frequency as (
        select qt.term, count(ac.id)::float as df
        from query_terms qt
        left join active_chunks ac on qt.term = any(ac.search_terms)
        group by qt.term
    ),
    scored as (
        select ac.id,
               sum(
                   ln(1 + (corpus.document_count - df.df + 0.5) / (df.df + 0.5))
                   * ((tf.term_frequency * 2.5) / (tf.term_frequency + 1.5 * (1 - 0.75 + 0.75 * ac.doc_length / corpus.average_length)))
               )::float as score
        from active_chunks ac
        cross join corpus
        join document_frequency df on df.term = any(ac.search_terms)
        cross join lateral (
            select count(*)::float as term_frequency
            from unnest(ac.search_terms) as terms(term)
            where terms.term = df.term
        ) tf
        group by ac.id
    )
    select ac.id, ac.repo_id, ac.file_path, ac.content, ac.start_line, ac.end_line,
           ac.node_type, ac.parent_class, ac.symbol_name, ac.imports, ac.imported_by,
           ac.calls, ac.called_by, ac.inherits_from, scored.score as bm25_score
    from scored
    join active_chunks ac on ac.id = scored.id
    order by scored.score desc
    limit match_count;
$$;

grant execute on function public.semantic_search_code_chunks(vector, uuid, int),
    public.bm25_search_code_chunks(text, uuid, int)
    to service_role;

-- 7. Background index jobs: durable, pollable, lease-claimed work queue.
create table if not exists public.index_jobs (
    id uuid primary key default gen_random_uuid(),
    repo_id uuid not null references public.repositories(id) on delete cascade,
    kind text not null default 'incremental' check (kind in ('full', 'incremental')),
    status text not null default 'queued' check (status in ('queued', 'running', 'succeeded', 'failed')),
    repo_url text not null default '',
    branch text not null default 'main',
    llm_summaries boolean not null default false,
    base_run_id uuid,
    target_run_id uuid,
    stats jsonb not null default '{}'::jsonb,
    error text not null default '',
    attempt integer not null default 0,
    worker_id text not null default '',
    requested_at timestamptz not null default now(),
    started_at timestamptz,
    finished_at timestamptz,
    heartbeat_at timestamptz,
    lease_expires_at timestamptz
);

-- At most one active job per repository: makes "queue a sync" idempotent.
create unique index if not exists idx_index_jobs_active_per_repo
    on public.index_jobs (repo_id)
    where status in ('queued', 'running');

create index if not exists idx_index_jobs_status_requested
    on public.index_jobs (status, requested_at);

create index if not exists idx_index_jobs_repo_requested
    on public.index_jobs (repo_id, requested_at desc);

-- Pipeline fingerprint + per-file dependency-edge signatures so a change in one file
-- can invalidate another file's imported_by/called_by metadata.
alter table public.repositories add column if not exists pipeline_version text not null default '';
alter table public.repositories add column if not exists file_edges jsonb not null default '{}'::jsonb;

-- 8. Claim the oldest queued job atomically. `for update skip locked` makes this safe
--    across multiple processes/replicas without an external queue.
create or replace function public.claim_next_index_job(
    p_worker_id text,
    p_lease_seconds int default 900
)
returns setof public.index_jobs
language sql
security definer
set search_path = public
as $$
    update public.index_jobs as job
    set status = 'running',
        worker_id = p_worker_id,
        attempt = job.attempt + 1,
        started_at = now(),
        heartbeat_at = now(),
        lease_expires_at = now() + make_interval(secs => p_lease_seconds)
    where job.id = (
        select pending.id
        from public.index_jobs as pending
        where pending.status = 'queued'
        order by pending.requested_at
        limit 1
        for update skip locked
    )
    returning job.*;
$$;

-- 9. Copy unchanged files' chunks (embeddings included) into a staging run, entirely in
--    Postgres. This is what makes an incremental index atomic: no row of the live run is
--    touched, and the swap happens with a single active_run_id update.
create or replace function public.copy_chunks_to_run(
    p_repo_id uuid,
    p_source_run uuid,
    p_target_run uuid,
    p_file_paths text[]
)
returns integer
language plpgsql
security definer
set search_path = public
as $$
declare
    copied integer := 0;
begin
    insert into public.code_chunks (
        repo_id, run_id, file_path, content, start_line, end_line, node_type,
        parent_class, symbol_name, imports, imported_by, calls, called_by,
        inherits_from, search_text, search_terms, embedding
    )
    select
        p_repo_id, p_target_run, file_path, content, start_line, end_line, node_type,
        parent_class, symbol_name, imports, imported_by, calls, called_by,
        inherits_from, search_text, search_terms, embedding
    from public.code_chunks
    where repo_id = p_repo_id
      and run_id = p_source_run
      and (p_file_paths is null or file_path = any(p_file_paths));

    get diagnostics copied = row_count;
    return copied;
end;
$$;

grant execute on function public.claim_next_index_job(text, int),
    public.copy_chunks_to_run(uuid, uuid, uuid, text[])
    to service_role;

-- 10. Atomically replace the chunks of a group of files inside the active run.
--     DELETE + INSERT run in one transaction, so a reader sees either the old version of a
--     file or the new one, never a file with zero chunks. Incremental sync calls this once
--     per small group of changed files, which keeps the request payload and RAM bounded.
create or replace function public.replace_file_chunks(
    p_repo_id uuid,
    p_run_id uuid,
    p_file_paths text[],
    p_rows jsonb
)
returns integer
language plpgsql
security definer
set search_path = public, extensions
as $$
declare
    inserted integer := 0;
begin
    delete from public.code_chunks
    where repo_id = p_repo_id
      and run_id = p_run_id
      and file_path = any(p_file_paths);

    insert into public.code_chunks (
        repo_id, run_id, file_path, content, start_line, end_line, node_type,
        parent_class, symbol_name, imports, imported_by, calls, called_by,
        inherits_from, search_text, search_terms, embedding
    )
    select
        p_repo_id,
        p_run_id,
        r->>'file_path',
        r->>'content',
        (r->>'start_line')::int,
        (r->>'end_line')::int,
        r->>'node_type',
        coalesce(r->>'parent_class', ''),
        coalesce(r->>'symbol_name', ''),
        coalesce(array(select jsonb_array_elements_text(r->'imports')), '{}'),
        coalesce(array(select jsonb_array_elements_text(r->'imported_by')), '{}'),
        coalesce(array(select jsonb_array_elements_text(r->'calls')), '{}'),
        coalesce(array(select jsonb_array_elements_text(r->'called_by')), '{}'),
        coalesce(array(select jsonb_array_elements_text(r->'inherits_from')), '{}'),
        coalesce(r->>'search_text', ''),
        coalesce(array(select jsonb_array_elements_text(r->'search_terms')), '{}'),
        (r->>'embedding')::vector
    from jsonb_array_elements(coalesce(p_rows, '[]'::jsonb)) as r;

    get diagnostics inserted = row_count;
    return inserted;
end;
$$;

grant execute on function public.replace_file_chunks(uuid, uuid, text[], jsonb)
    to service_role;

-- 11. Workspace ownership and backend-only data access (also available as a migration).
-- Apply to an existing installation before starting the updated backend.
-- Existing ownerless repositories remain private to backend maintenance tools.
begin;

alter table public.repositories add column if not exists owner_id uuid;
alter table public.repositories drop constraint if exists repositories_repo_url_key;
create unique index if not exists idx_repositories_owner_url
    on public.repositories (owner_id, repo_url) nulls not distinct;

-- Browser clients use Supabase Auth only. Application data goes through the API,
-- which verifies the JWT and repository ownership using a backend service key.
alter table public.repositories enable row level security;
alter table public.code_chunks enable row level security;
alter table public.conversations enable row level security;
alter table public.messages enable row level security;
alter table public.index_jobs enable row level security;

revoke all on table public.repositories, public.code_chunks,
    public.conversations, public.messages, public.index_jobs
    from public, anon, authenticated;
grant all on table public.repositories, public.code_chunks,
    public.conversations, public.messages, public.index_jobs to service_role;
grant usage, select on sequence public.code_chunks_id_seq, public.messages_id_seq to service_role;

-- SECURITY DEFINER functions otherwise bypass RLS. Revoke PostgreSQL's default
-- PUBLIC execute privilege as well as the previous explicit browser grants.
revoke all on function
    public.hybrid_search_code_chunks(vector, text, uuid, int, int),
    public.semantic_search_code_chunks(vector, uuid, int),
    public.bm25_search_code_chunks(text, uuid, int),
    public.claim_next_index_job(text, int),
    public.copy_chunks_to_run(uuid, uuid, uuid, text[]),
    public.replace_file_chunks(uuid, uuid, text[], jsonb)
    from public, anon, authenticated;
grant execute on function
    public.hybrid_search_code_chunks(vector, text, uuid, int, int),
    public.semantic_search_code_chunks(vector, uuid, int),
    public.bm25_search_code_chunks(text, uuid, int),
    public.claim_next_index_job(text, int),
    public.copy_chunks_to_run(uuid, uuid, uuid, text[]),
    public.replace_file_chunks(uuid, uuid, text[], jsonb)
    to service_role;

commit;

-- 12. Index reliability and shared request limits.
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

-- 13. Failed ingestion cleanup.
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
