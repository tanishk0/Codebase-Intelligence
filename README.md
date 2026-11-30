# Arcline / Codebase Copilot

Arcline indexes a GitHub repository and answers questions about its code with file and line citations. The application consists of a React/Vite frontend and a Python/FastAPI backend using configurable Voyage AI or NVIDIA embeddings, NVIDIA NIM, and Supabase Postgres/pgvector.

## Setup

Requirements: Python 3.11+, uv, Node.js/npm, Git, a Supabase project running Postgres 15+, NVIDIA API access for chat/reranking, and an API key for your selected embedding provider (Voyage or NVIDIA).

1. Copy `.env.example` to `.env` at the repository root and fill in the credentials. `SUPABASE_KEY` must be a backend secret/service-role key. `SUPABASE_ANON_KEY` is a separate public publishable/anon key used for sign-in.
2. For a new database, run `backend/supabase_schema.sql` in Supabase's SQL Editor. For an existing database, run `backend/migrations/001_workspace_ownership.sql` then `backend/migrations/002_index_reliability.sql` and `backend/migrations/003_failed_ingestion_cleanup.sql` before starting this version.
3. Enable Google in Supabase Authentication providers, configure its Google OAuth credentials, and allow `http://localhost:5173/workspace` as a redirect URL. Add your production `/workspace` URL when deploying.
4. Install and start the backend:

   ```powershell
   cd backend
   uv sync --locked
   uv run python main.py
   ```

5. In another terminal, install and start the frontend:

   ```powershell
   cd frontend
   npm ci
   npm run dev
   ```

Open `http://localhost:5173`, sign in, and add a GitHub repository. Vite proxies `/api` to the backend on port 8000.

Select embeddings in the root `.env` with `EMBEDDING_PROVIDER=voyage` (default), `nvidia`, or `huggingface`. Voyage uses `VOYAGE_API_KEY`, `VOYAGE_EMBED_MODEL=voyage-code-4`, and `VOYAGE_REQUESTS_PER_MINUTE` (default 3). NVIDIA uses `NVIDIA_API_KEY`, `NVIDIA_EMBED_MODEL=nvidia/nemotron-3.5-embed-8b`, and the same NVIDIA request budget as chat/reranking. Both request 1024-dimensional vectors. Keep `NVIDIA_API_KEY` for chat and reranking regardless of the embedding provider. Restart the backend after changing `.env`, then reindex repositories when changing embedding models. Old vectors remain active until the rebuild succeeds, but incompatible indexes cannot be searched. Provider errors are returned directly; switching providers is explicit. No new database migration is needed. Voyage token-per-minute limits still apply; the request limiter controls RPM only.

For a production frontend build, run `npm run build` in `frontend`, then start the backend. It serves the built application at `http://127.0.0.1:8000/` and `/workspace`. Update OAuth redirect URLs for that origin.

To try the Hugging Face-hosted Nemotron 3 Embed 1B, set:

```env
EMBEDDING_PROVIDER=huggingface
HF_TOKEN=your-hugging-face-token
HUGGINGFACE_EMBED_MODEL=nvidia/Nemotron-3-Embed-1B-BF16
```

Create a token at https://huggingface.co/settings/tokens with permission to call Inference Providers. Your Hugging Face account needs applicable inference credits/billing. Restart the backend, then reindex. The adapter uses feature extraction (vectors), not sentence-similarity scores, applies query/passage prefixes, and slices and normalizes the native 2048-dimensional vectors to the configured 1024 dimensions. No new database migration is needed. Test two sample documents and one query without database writes using `cd backend` then `.\.venv\Scripts\python.exe tests/smoke_test_huggingface.py`. This is an authenticated API test; it is not part of the unit suite.

## How it works

Git clone → safe text-file loading → Tree-sitter chunks and dependency analysis → summaries and embeddings → Supabase index.

Questions → optional follow-up rewriting → semantic and BM25 search → reciprocal rank fusion → model reranking → headers and one-hop caller context → cited, streamed answer.

Python, JavaScript, TypeScript, JSX, and TSX receive AST-aware parsing; other text files use line-based chunks. Full and incremental builds write isolated staging runs in bounded database batches, copying unchanged embeddings when possible. Publication atomically checks the previous index and worker claim before activating the new run. Initial ingestion and reindex jobs persist in Supabase with fenced leases, heartbeats, and bounded retries for transient database errors. Separate Voyage and NVIDIA request slots are coordinated through Supabase across processes and hosts; waiting background work does not reserve future interactive slots.

The special `local` repository indexes only this checkout's `backend/` directory. While the backend runs, it checks registered local indexes every 15 seconds. Environment files and `.pem`/`.key` files are excluded from ingestion.

## Workspace access and migration

All repository, conversation, message, job, ingestion, and chat API routes require a verified Supabase Bearer token. The API checks repository ownership, and users can independently index the same repository URL. Pending repositories appear in the workspace only after a nonempty index is published. A terminal failure deletes the empty repository and staging chunks, while retaining the failed job and its owner so the original error remains available. An existing working index survives a failed reindex.

Each user currently has one index per URL; choosing another branch updates that index.

Browser clients use Supabase for authentication only. Database tables and application RPCs are restricted to the backend service role by the schema/migration.

Existing repositories without an `owner_id` are retained but hidden from user workspaces. Sign in and re-ingest them to create an owned index. An administrator can instead explicitly assign the correct Supabase user UUID to `repositories.owner_id` in SQL; conversation access follows the parent repository. The migration never guesses ownership.

The root `pyproject.toml`, `src/`, `app/`, and root `tests/` are ignored legacy prototype files, retained locally for compatibility. The supported application and dependency lock live under `backend/`; the frontend lives under `frontend/`.

## Verification

```powershell
cd backend
uv run python -m unittest discover -s tests -v
```

The unit suite mocks external APIs. Live smoke scripts under `backend/tests/smoke_test_*.py` contact GitHub/Voyage/NVIDIA/Supabase and may incur API usage. They are separate from unit verification.

See `backend/README.md` for the module map and model settings.
