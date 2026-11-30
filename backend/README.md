# Arcline backend

FastAPI API for repository ingestion, incremental indexing, hybrid retrieval, and conversational code Q&A. See the root [README](../README.md) for credentials, database migration, Google OAuth, and frontend setup.

## Run

From this directory:

```powershell
uv sync --locked
uv run python main.py
```

The backend listens on `127.0.0.1:8000`. Vite development runs separately on port 5173. A built `frontend/dist` is served by FastAPI at `/` and `/workspace`.

## Modules

- `config.py`: Pydantic settings from root `.env` and optional `backend/.env` overrides.
- `main.py`: API routes, verified Google/Supabase authentication, repository ownership checks, streaming chat, and background worker lifecycle.
- `ingestion/git_clone.py`: HTTPS GitHub validation and temporary shallow clones with default-branch detection.
- `ingestion/loader.py`: bounded text loading, deterministic file hashes, path/symlink checks, and environment/private-key file exclusions.
- `ingestion/chunker.py`: AST chunks for Python/JS/TS/JSX/TSX, symbol metadata, class headers, identifier splitting, and fallback text chunks.
- `ingestion/dependency.py`: import, inheritance, and call relationships, including aliases and barrel resolution.
- `ingestion/summarizer.py`: file/repository outlines and optional LLM-enriched summaries.
- `ingestion/embedder.py`: configurable Voyage/NVIDIA/Hugging Face embeddings with provider-specific request fields, request limits, and retries.
- `ingestion/vector_store.py`: Supabase storage, owner-specific repository identity, full-run activation, staged incremental builds, BM25/semantic search fusion, and conversation persistence.
- `ingestion/jobs.py`: durable indexing jobs with atomic claims, fenced updates, transient-error retries, and expired-job recovery.
- `retrieval/query_router.py`: follow-up rewriting, file/symbol hints, and retrieval skipping for greetings/meta questions. Code questions share one hybrid retrieval path.
- `retrieval/reranker.py`: NVIDIA cross-encoder ranking and context merging/budgeting.
- `retrieval/retriever.py`: hybrid search, prior-chunk carry-over, reranking, and context expansion with headers and up to four one-hop callers.
- `retrieval/chat_engine.py`: grounded cited answers, streaming, recent-turn memory, rolling summaries, and persistence.
- `supabase_schema.sql`: complete idempotent schema for fresh installs.
- `migrations/001_workspace_ownership.sql`: ownership and backend-only database access for existing installs.
- `migrations/002_index_reliability.sql`: atomic staged publication, active-run-safe cleanup, and a shared NVIDIA request budget. Apply after migration 001 before starting this backend; the complete schema includes all migrations.

- `migrations/003_failed_ingestion_cleanup.sql`: retain failed job errors and ownership while deleting never-indexed repositories after terminal failures. Apply after migration 002.

## Models and limits

Defaults in `config.py` use `voyage-code-4` with 1024-dimensional embeddings, `nvidia/llama-nemotron-rerank-vl-1b-v2` for reranking, and `nvidia/nemotron-3-ultra-550b-a55b` for answers. `NVIDIA_FAST_MODEL` is a separately configurable setting for rewrites and summaries; it currently defaults to the same model as answers. Set `EMBEDDING_PROVIDER=voyage` or `nvidia` in `.env`. Voyage uses `VOYAGE_API_KEY` and `VOYAGE_EMBED_MODEL`; NVIDIA uses `NVIDIA_API_KEY` and `NVIDIA_EMBED_MODEL` (default `nvidia/nemotron-3.5-embed-8b`). NVIDIA embeddings share the request budget with chat/reranking. Keep `NVIDIA_API_KEY` for chat/reranking with either embedding provider. Restart after configuration changes. Override these settings in `.env` as needed. `VOYAGE_REQUESTS_PER_MINUTE` defaults to 3; raise it to your dashboard quota. Changing embedding models requires a full reindex, which the pipeline fingerprint enforces on the next sync. Searches reject incompatible indexes. Provider errors do not cause automatic switching. No new database migration is required. The rate limiter controls RPM; Voyage TPM limits remain a separate constraint.

Retrieval examines up to 40 hybrid candidates and reranks them. `RETRIEVAL_MIN_RELEVANCE` rejects weak matches before context assembly; supporting headers and dependency candidates are reranked against the same question instead of being appended automatically. NVIDIA logits are mapped with sigmoid, while probability-valued `relevance_score` responses are used directly ([model scoring documentation](https://huggingface.co/nvidia/llama-nemotron-rerank-vl-1b-v2)). The default cutoff of 0.5 is a starting decision boundary, not a confidence calibration for this codebase; tune it using representative queries and relevant/irrelevant examples.

There is no default fixed result count or per-file quota: `RETRIEVAL_TOP_K`, `RETRIEVAL_MAX_CONTEXT_CHUNKS`, `RETRIEVAL_MAX_SUPPORTING_CHUNKS`, and `RETRIEVAL_MAX_CHUNKS_PER_FILE` are optional operational ceilings. The approximate 6,000-token context budget and duplicate-span removal remain. Chat JSON and streaming metadata expose counts for candidates, ranked/relevant primary hits, supporting candidates/relevant hits, and the final context; returned chunks expose `rerank_relevance`. Loading is capped at 2,000 files, 500 KB per file, and 50 MB total source. The `local` input indexes this backend directory, with change detection every 15 seconds while running.

Both full and incremental builds preserve the live run until a fenced, atomic publication. Unchanged rows are copied into the staging run, and embedding batches are buffered into `SUPABASE_BATCH_SIZE` database writes. A failed or superseded build cannot publish or delete the active run. Background job retries rebuild staging from scratch; they do not resume partial embedding progress. Applying the graph fixes changes the pipeline fingerprint, so existing indexes rebuild on their next sync.

The separate Voyage and NVIDIA limiters use the database clock and a hash of the API key, never the key itself. Background requests obey both the total request interval and a separate background interval. Worker-loop and heartbeat failures are logged.

## Tests

```powershell
uv run python -m unittest discover -s tests -v
```

Unit tests mock external services and include API authentication/ownership coverage. On Windows, symlink creation may cause one test to skip. Async tests require permission to create local event-loop sockets.

Optional live checks (network access and configured services required):

```powershell
uv run python tests/smoke_test_ingestion.py
uv run python tests/smoke_test_embeddings.py
```

The embedding smoke test writes an ownerless maintenance index, which is deliberately absent from user workspaces.

Hugging Face: select `EMBEDDING_PROVIDER=huggingface`, set `HF_TOKEN` with Inference Providers permissions, and use `HUGGINGFACE_EMBED_MODEL=nvidia/Nemotron-3-Embed-1B-BF16`. The adapter uses `/pipeline/feature-extraction`, query/passage prefixes, and L2 normalization after shortening vectors to 1024 dimensions. `HUGGINGFACE_REQUESTS_PER_MINUTE` defaults to 10; this is an app setting, not a provider quota. Restart and reindex after switching models. A live test without database writes is available at `tests/smoke_test_huggingface.py`. Live authentication and account balance are required; provider listing alone does not guarantee successful inference.
