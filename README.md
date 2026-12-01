<div align="center">

![Arcline — Understand your codebase.](docs/assets/arcline-cover.png)

# Arcline · Codebase Copilot

**Ask questions about a repository. Follow the answer back to the code.**

A repository assistant that combines syntax-aware indexing, hybrid search, and conversational AI to explain code with file and line citations.

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Supabase](https://img.shields.io/badge/Storage-Supabase-3FCF8E?logo=supabase&logoColor=white)
![NVIDIA NIM](https://img.shields.io/badge/AI-NVIDIA_NIM-76B900?logo=nvidia&logoColor=white)

[Getting started](#getting-started) · [How it works](#how-it-works) · [Configuration](#configuration) · [API](#api-reference) · [Contributing](#contributing)

</div>

## Why Arcline exists

Understanding an unfamiliar repository means connecting information scattered across source files, imports, tests, configuration, and documentation. Finding a symbol is only the beginning: you still need to understand what calls it, what it depends on, and how it fits into the application.

Arcline builds a searchable index before answering questions. It retrieves relevant source, reranks the evidence, adds useful surrounding context, and streams an explanation with citations such as `[ingestion/chunker.py:L150-L192]`. You can inspect the referenced code and ask follow-up questions in the same conversation.

The application is branded **Arcline**; this repository is named **Codebase-Intelligence**, and some package names retain **codebase-copilot**.

## Contents

- [Who it helps](#who-it-helps)
- [Features](#features)
- [How it works](#how-it-works)
- [Technology stack](#technology-stack)
- [Getting started](#getting-started)
- [Using the workspace](#using-the-workspace)
- [Configuration](#configuration)
- [API reference](#api-reference)
- [Project structure](#project-structure)
- [Index reliability and ownership](#index-reliability-and-ownership)
- [Limits and data handling](#limits-and-data-handling)
- [Verification](#verification)
- [Serving a built frontend](#serving-a-built-frontend)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [Acknowledgments and license](#acknowledgments-and-license)

## Who it helps

| Audience                    | What Arcline helps you do                                                                             |
| --------------------------- | ----------------------------------------------------------------------------------------------------- |
| New engineers and interns   | Find entry points, understand folder structure, and trace an implementation before asking a teammate. |
| Engineers sharing knowledge | Support a handover with cited explanations and revisit implementation details in saved conversations. |
| Open source contributors    | Locate modules and tests related to a change and learn the repository's conventions.                  |
| Maintainers and reviewers   | Explore dependencies, callers, configuration, and failure handling using indexed source as evidence.  |

Generated explanations should be checked against the cited source, especially before changing behavior.

## Features

| Capability                     | Implementation                                                                                                          |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| Repository chat with citations | Answers are prompted to reference retrieved file paths and line ranges and state when evidence is missing.              |
| Syntax-aware code chunks       | Tree-sitter parses Python, JavaScript, TypeScript, JSX, and TSX; other text files use line-based chunks.                |
| Hybrid retrieval               | Semantic vector search and BM25 keyword search are combined with reciprocal rank fusion.                                |
| Model reranking                | An NVIDIA cross-encoder reranks candidates and filters weak matches before context assembly.                            |
| Dependency context             | Static import, inheritance, and call evidence supports expansion with relevant headers and one-hop callers.             |
| Multi-turn conversations       | Follow-up rewriting, prior cited chunk carry-over, recent messages, and rolling summaries support continued discussion. |
| Streaming answers              | Server-Sent Events deliver retrieval metadata and answer tokens; the frontend can fall back to JSON chat.               |
| Incremental indexing           | SHA-256 manifests identify changes, and unchanged embeddings can be reused in a staged replacement index.               |
| Durable indexing jobs          | Supabase-backed jobs use atomic claims, leases, heartbeats, and bounded transient-error retries.                        |
| User-owned workspaces          | Google sign-in, verified Supabase Bearer tokens, and backend ownership checks protect workspace resources.              |
| Configurable embeddings        | Choose Voyage AI, NVIDIA, or Hugging Face while keeping NVIDIA for chat and reranking.                                  |
| Local self-indexing            | The special `local` source indexes this checkout's `backend/` directory and checks for changes every 15 seconds.        |

## How it works

![Arcline architecture: authenticated workspace, staged ingestion, Supabase storage, and hybrid retrieval into cited streaming answers.](docs/assets/arcline-architecture.svg)

### Repository ingestion

Google sign-in supplies a Supabase session token; FastAPI verifies it and checks repository ownership. Submitting a public GitHub URL creates a durable indexing job. The worker shallow-clones the selected branch into a temporary directory, loads eligible text files, and hashes their contents. Sorted file selection keeps repeated runs consistent when source limits are reached.

### Chunking: preserve code structure

[The chunker](backend/ingestion/chunker.py) uses Tree-sitter for Python, JavaScript, TypeScript, JSX, and TSX. Classes up to **50 lines** stay together; larger classes are separated into headers, methods, and other members so fields between methods are preserved. Functions exceeding **120 lines** are split with **10-line overlap** and a continuation signature to retain context.

Imports, constants, and other uncovered top-level code receive their own chunks. Other text formats use **60-line windows with 10-line overlap**. Each chunk retains its file, symbol, parent class, and original line range. Search text also expands identifiers such as `getUserById` into individual words, helping natural-language questions match code names.

### Dependency evidence: connect related code

[Dependency analysis](backend/ingestion/dependency.py) walks each supported file's syntax tree to collect imports, inheritance, calls, and reverse caller relationships. It resolves repository-local paths, common aliases, and package entry files such as `index.ts` and `__init__.py`, then attaches compact relationship metadata to chunks.

Resolution is deliberately conservative: a call such as `client.save()` is left unresolved when the receiver's type is unknown. These relationships help retrieval find relevant callers and class context, but are static evidence rather than a complete runtime call graph.

### Embeddings: separate search meaning from exact names

[The embedding adapter](backend/ingestion/embedder.py) distinguishes source passages from search queries and supports Voyage, NVIDIA, and Hugging Face. Every provider produces **1,024-dimensional vectors** for the same database schema; Hugging Face vectors are shortened and normalized locally. Responses are checked for expected counts and vectors are checked for dimensions before storage.

Transient network failures, rate limits, and selected server errors retry with bounded backoff and `Retry-After` support; permanent client errors fail immediately. Searches reject indexes built with a different model or dimension, preventing incompatible vectors from being compared. [Provider choices and defaults](#embedding-providers) are documented below.

### Ingestion performance: reuse expensive work

[The indexing pipeline](backend/ingestion/vector_store.py) reduces repeated API work and database round trips:

- **Reuse embeddings:** SHA-256 manifests identify changed and removed files. Unchanged rows are copied into the replacement index inside the database.
- **Refresh derived relationships:** dependency fingerprints detect files whose caller/import metadata changed even when their own source did not. A pipeline fingerprint also invalidates reuse when parsing rules or embedding settings change.
- **Bound vector buffers:** embedding requests default to **32 chunks**, and results are buffered into **100-row database writes**. Raw file contents are released after dependency analysis; chunks still remain in memory.
- **Limit provider contention:** shared request budgets reserve headroom for interactive queries while indexing runs. Structural file/repository outlines require no LLM calls by default; natural-language enrichment is optional.

Incremental runs still load and chunk the source before checking for reusable embeddings. Total indexing time depends on repository size, hosted API latency, and provider quotas.

### Publication: keep a working index available

Full and incremental builds write isolated staging runs. Atomic publication verifies both the previous active index and the worker's current lease before activating a replacement. A stale worker cannot publish, and a failed rebuild preserves the previous working index. New repositories appear only after a nonempty index publishes.

### Retrieval: select evidence before generation

[The retriever](backend/retrieval/retriever.py) follows one hybrid path for code questions:

1. Rewrite follow-ups using conversation history and carry forward previously cited chunks.
2. Search the active index with both semantic similarity and SQL-based BM25. Combine their rankings using reciprocal rank fusion so exact identifiers and related concepts both contribute.
3. Rerank the default **40-candidate pool**, plus any carried-over chunks, with NVIDIA's cross-encoder and reject weak matches.
4. Fetch class headers, module setup, and one-hop callers associated with selected hits. Rerank this supporting evidence against the same question.
5. Merge overlapping spans from the same symbol, remove redundant context, and fit the selection into an approximate **6,000-token budget**.

Greetings and simple formatting requests can skip retrieval. Counts and stage timings expose how candidates become final context, making retrieval behavior easier to inspect.

### Answer generation: grounded, conversational output

[The chat engine](backend/retrieval/chat_engine.py) gives NVIDIA's answer model the selected evidence, up to **six recent messages**, and a rolling summary of older turns. Repository outlines supplement first-turn, overview, or sparse-context questions. Only messages leaving the recent window are folded into the summary, avoiding repeated summarization of the same turns.

The prompt treats repository text as untrusted reference material, requests exact file/line citations from retrieved context, and asks the model to identify missing evidence. Tokens stream through Server-Sent Events; completed turns and retrieved chunk IDs are saved for later conversations. These instructions support inspectable answers, but citation correctness still needs human review.

## Technology stack

| Layer                 | Technologies                                             | Purpose                                                      |
| --------------------- | -------------------------------------------------------- | ------------------------------------------------------------ |
| Frontend              | React 19, Vite 6, Tailwind CSS, Radix UI, Motion, Lucide | Landing page, repository workspace, chat, and sources.       |
| Markdown              | react-markdown, remark-gfm                               | Explanations, code blocks, and GitHub-flavored Markdown.     |
| API                   | Python 3.11+, FastAPI, Uvicorn, Pydantic Settings        | Routes, configuration, streaming, and worker lifecycle.      |
| Ingestion             | GitPython, Tree-sitter                                   | Shallow clones, syntax-aware chunks, dependency analysis.    |
| Database              | Supabase Postgres, pgvector, SQL RPCs                    | Vectors, BM25 search, metadata, conversations, durable jobs. |
| Authentication        | Supabase Auth, Google OAuth                              | Browser sessions and server-verified identity.               |
| Embeddings            | Voyage AI, NVIDIA, or Hugging Face                       | Source and query embeddings.                                 |
| Reranking and answers | NVIDIA-hosted models                                     | Cross-encoder scoring and conversational generation.         |

## Getting started

### Prerequisites

- **Python 3.11+** for the supported backend.
- **[uv](https://docs.astral.sh/uv/)** to install locked Python dependencies.
- **Node.js and npm** for the frontend. Node.js 22+ is a suitable baseline; this Vite version declares support for Node 18, 20, and 22+.
- **Git**, available on your command line.
- **A Supabase project** running Postgres 15+ with pgvector and Google authentication configured.
- **An NVIDIA API key** for chat and reranking.
- **Embedding credentials**: a Voyage API key by default, the NVIDIA key for NVIDIA embeddings, or a Hugging Face token with inference permissions and applicable credits.

Hosted services may require billing or inference credits. Application request limits do not increase your provider's quota.

### 1. Clone the project

```bash
git clone https://github.com/tanishk0/Codebase-Intelligence.git
cd Codebase-Intelligence
```

The setup examples below use **PowerShell**. On macOS/Linux, replace `Copy-Item .env.example .env` with `cp .env.example .env`; the `uv` and `npm` commands are the same.

### 2. Configure environment variables

From the repository root:

```powershell
Copy-Item .env.example .env
```

Fill in `.env` with your own values. For the default Voyage setup:

```dotenv
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_KEY=sb_secret_your-supabase-secret-key
SUPABASE_ANON_KEY=sb_publishable_your-supabase-publishable-key

EMBEDDING_PROVIDER=voyage
VOYAGE_API_KEY=your-voyage-api-key
NVIDIA_API_KEY=nvapi-your-nvidia-api-key
```

`SUPABASE_KEY` is the **backend secret/service-role credential**. `SUPABASE_ANON_KEY` is the separate public publishable/anon key used for browser sign-in. Keep backend secrets and provider credentials out of frontend code and Git.

Settings load from the root `.env`, with optional overrides in `backend/.env`. The frontend obtains public auth configuration from `/api/auth/config`; this setup does not require a separate frontend environment file. Restart the backend after configuration changes.

### 3. Initialize the database

For a **new database**, paste and run [backend/supabase_schema.sql](backend/supabase_schema.sql) in the Supabase SQL Editor. It includes the complete schema and the migrations below.

For an **existing installation**, apply these files in order before starting this version:

1. [001_workspace_ownership.sql](backend/migrations/001_workspace_ownership.sql) — ownership and backend-only database access.
2. [002_index_reliability.sql](backend/migrations/002_index_reliability.sql) — staged publication, active-index-safe cleanup, coordinated request budgets.
3. [003_failed_ingestion_cleanup.sql](backend/migrations/003_failed_ingestion_cleanup.sql) — retain failed job errors and ownership while cleaning up never-indexed repositories.

Existing rows without an `owner_id` are retained but hidden from workspaces. Sign in and re-ingest them, or have an administrator explicitly assign the correct Supabase user UUID to `repositories.owner_id`. Conversation access follows the parent repository. The migration does not infer ownership.

### 4. Enable Google sign-in

1. Create Google OAuth credentials for your Supabase project.
2. Set Google's authorized redirect URI to the callback URL shown in Supabase's Google provider settings.
3. Enable Google under **Supabase Authentication → Providers** and enter the Google client credentials.
4. Add `http://localhost:5173/workspace` to Supabase's allowed redirect URLs.
5. Add your deployed application's `/workspace` URL when hosting it.

Google redirects to Supabase's callback; Supabase then returns the user to Arcline's `/workspace` route.

### 5. Start the backend

In a terminal at the repository root:

```powershell
cd backend
uv sync --locked
uv run python main.py
```

The API listens at `http://127.0.0.1:8000`.

### 6. Start the frontend

In a second terminal at the repository root:

```powershell
cd frontend
npm ci
npm run dev
```

Open **[http://localhost:5173](http://localhost:5173)**. Vite proxies `/api` to the backend on port 8000.

| Local URL                            | Purpose                               |
| ------------------------------------ | ------------------------------------- |
| `http://localhost:5173`              | Frontend development server.          |
| `http://127.0.0.1:8000/api/health`   | Configuration and database readiness. |
| `http://127.0.0.1:8000/docs`         | Interactive FastAPI reference.        |
| `http://127.0.0.1:8000/openapi.json` | OpenAPI schema.                       |

## Using the workspace

1. **Sign in with Google.**
2. **Add a public GitHub repository.** Use its HTTPS URL; choose a branch or leave it blank for the default.
3. **Wait for indexing.** The app polls the job; the repository becomes available after successful publication.
4. **Ask an implementation question.** Start with a named component or behavior when possible.
5. **Inspect citations and sources.** Compare the answer with the referenced file spans.
6. **Ask follow-ups in the same conversation.** Recent turns and earlier cited chunks retain context.
7. **Reindex after source changes.** Incremental processing can reuse unchanged embeddings. Delete an indexed repository from the workspace when no longer needed.

Example questions for this project's backend:

```text
How does an ingestion request become a durable indexing job?
Where does the API check that a repository belongs to the signed-in user?
How are Python functions and TypeScript components split into chunks?
Trace a chat request from the API route through retrieval to streaming output.
What happens if a worker loses its lease while rebuilding an index?
Which tests cover repository ownership and failed ingestion cleanup?
```

Follow up with “Which function calls that?”, “What happens when this fails?”, or “Show the tests for that behavior.”

### Local self-indexing

Choose the local source in the workspace, or submit `repo_url: "local"` through the API. This indexes **only this checkout's `backend/` directory**, not an arbitrary directory on your computer. The running backend checks registered local indexes every 15 seconds for incremental updates.

## Configuration

The source of truth is [backend/config.py](backend/config.py). The root [.env.example](.env.example) provides a starting point.

### Credentials

| Variable            | When required           | Purpose                                                 |
| ------------------- | ----------------------- | ------------------------------------------------------- |
| `SUPABASE_URL`      | Always                  | Supabase project endpoint.                              |
| `SUPABASE_KEY`      | Always                  | Backend secret/service-role access to storage and RPCs. |
| `SUPABASE_ANON_KEY` | Browser sign-in         | Public publishable/anon key.                            |
| `NVIDIA_API_KEY`    | Chat/reranking          | NVIDIA models; also NVIDIA embeddings if selected.      |
| `VOYAGE_API_KEY`    | Voyage embeddings       | Voyage API access.                                      |
| `HF_TOKEN`          | Hugging Face embeddings | Inference access.                                       |

### Embedding providers

| Provider     | `EMBEDDING_PROVIDER` | Default model                     | Default app request limit                                   |
| ------------ | -------------------- | --------------------------------- | ----------------------------------------------------------- |
| Voyage AI    | `voyage`             | `voyage-code-4`                   | `VOYAGE_REQUESTS_PER_MINUTE=3`                              |
| NVIDIA       | `nvidia`             | `nvidia/nemotron-3.5-embed-8b`    | Shares `NVIDIA_REQUESTS_PER_MINUTE=35` with chat/reranking. |
| Hugging Face | `huggingface`        | `nvidia/Nemotron-3-Embed-1B-BF16` | `HUGGINGFACE_REQUESTS_PER_MINUTE=10`                        |

All adapters target the schema's **1,024-dimensional vectors**. Voyage and NVIDIA request that dimension. Hugging Face applies query/passage prefixes, shortens native 2,048-dimensional vectors to 1,024, and L2-normalizes them. It calls feature extraction, not sentence-similarity scoring.

For NVIDIA embeddings:

```dotenv
EMBEDDING_PROVIDER=nvidia
NVIDIA_EMBED_MODEL=nvidia/nemotron-3.5-embed-8b
```

For Hugging Face:

```dotenv
EMBEDDING_PROVIDER=huggingface
HF_TOKEN=your-hugging-face-token
HUGGINGFACE_EMBED_MODEL=nvidia/Nemotron-3-Embed-1B-BF16
```

Use a token with Inference Providers permissions and applicable credits/billing. A model listing alone does not guarantee successful inference.

After changing providers or models, **restart the backend and reindex affected repositories**. The pipeline fingerprint forces a full rebuild on the next sync when needed, and incompatible indexes cannot be searched. Previous vectors remain stored until a replacement publishes. Switching among these adapters requires no additional migration; keep `EMBEDDING_DIMENSIONS=1024` aligned with the schema.

Provider failures are surfaced directly; switching providers is explicit. Set request limits to your account quota. RPM settings do not cover separate token-per-minute limits, including Voyage's TPM limits. Keep `NVIDIA_API_KEY` configured for chat and reranking with every embedding provider.

### Generation and retrieval

| Variable                          | Default                                 | Effect                                                      |
| --------------------------------- | --------------------------------------- | ----------------------------------------------------------- |
| `NVIDIA_CHAT_MODEL`               | `nvidia/nemotron-3-ultra-550b-a55b`     | Answer model.                                               |
| `NVIDIA_FAST_MODEL`               | `nvidia/nemotron-3-ultra-550b-a55b`     | Separately configurable rewrites and summaries.             |
| `NVIDIA_RERANK_MODEL`             | `nvidia/llama-nemotron-rerank-vl-1b-v2` | Cross-encoder reranker.                                     |
| `NVIDIA_INTERACTIVE_RESERVED_RPM` | `10`                                    | Interactive request-budget headroom during background work. |
| `EMBED_BATCH_SIZE`                | `32`                                    | Embedding batch size.                                       |
| `SUPABASE_BATCH_SIZE`             | `100`                                   | Buffered database write batch size.                         |
| `RETRIEVAL_CANDIDATE_POOL`        | `40`                                    | Hybrid candidates before reranking.                         |
| `RETRIEVAL_MIN_RELEVANCE`         | `0.5`                                   | Reranker relevance cutoff.                                  |
| `RETRIEVAL_CONTEXT_TOKEN_BUDGET`  | `6000`                                  | Approximate context token budget.                           |
| `INDEX_JOB_LEASE_SECONDS`         | `900`                                   | Lease duration for a non-heartbeating worker.               |
| `INDEX_JOB_HEARTBEAT_SECONDS`     | `60`                                    | Active job heartbeat interval.                              |
| `INDEX_JOB_POLL_SECONDS`          | `2`                                     | Idle worker polling interval.                               |

`RETRIEVAL_TOP_K`, `RETRIEVAL_MAX_CONTEXT_CHUNKS`, `RETRIEVAL_MAX_SUPPORTING_CHUNKS`, and `RETRIEVAL_MAX_CHUNKS_PER_FILE` are optional operational ceilings, unset by default. Relevance and the context budget determine the result count. The default relevance cutoff is a starting decision boundary, not calibrated answer confidence; tune it against representative relevant/irrelevant examples.

## API reference

Routes live in [backend/main.py](backend/main.py). Repository, conversation, message, ingestion, job, and chat operations require a verified Supabase Bearer token. Auth configuration, the Google authorization URL, and health information are public.

| Method   | Route                                           | Purpose                                                    |
| -------- | ----------------------------------------------- | ---------------------------------------------------------- |
| `GET`    | `/api/health`                                   | Configuration and database readiness.                      |
| `GET`    | `/api/auth/config`                              | Public browser auth configuration.                         |
| `GET`    | `/api/auth/google/url`                          | Google authorization URL.                                  |
| `GET`    | `/api/auth/me`                                  | Verify the session and return the user profile.            |
| `POST`   | `/api/auth/logout`                              | Evict the token from the backend verification cache.       |
| `GET`    | `/api/repos`                                    | List the user's published repositories.                    |
| `DELETE` | `/api/repos/{repo_id}`                          | Delete an owned repository.                                |
| `POST`   | `/api/ingest`                                   | Queue ingestion.                                           |
| `POST`   | `/api/repos/{repo_id}/reindex`                  | Incremental rebuild; `?wait=true` waits for completion.    |
| `POST`   | `/api/repos/{repo_id}/sync`                     | Asynchronous incremental sync.                             |
| `GET`    | `/api/jobs/{job_id}`                            | Poll an owned indexing job.                                |
| `GET`    | `/api/repos/{repo_id}/jobs`                     | Recent jobs for an owned repository.                       |
| `GET`    | `/api/repos/{repo_id}/conversations`            | Saved conversations.                                       |
| `POST`   | `/api/repos/{repo_id}/conversations`            | Create a conversation with an optional title.              |
| `GET`    | `/api/conversations/{conversation_id}/messages` | Messages with `limit` and optional `before_id` pagination. |
| `POST`   | `/api/chat`                                     | Answer with retrieval metadata.                            |
| `POST`   | `/api/chat/stream`                              | SSE metadata, answer tokens, completion, and errors.       |

### Example requests

Using a current Supabase access token:

```http
POST /api/ingest HTTP/1.1
Host: 127.0.0.1:8000
Authorization: Bearer <supabase-access-token>
Content-Type: application/json

{
  "repo_url": "https://github.com/tanishk0/Codebase-Intelligence",
  "branch": null,
  "llm_summaries": false
}
```

Poll `/api/jobs/{job_id}` using the returned job ID. Job statuses are `queued`, `running`, `succeeded`, and `failed`. After success, use the repository ID in a chat request:

```http
POST /api/chat HTTP/1.1
Host: 127.0.0.1:8000
Authorization: Bearer <supabase-access-token>
Content-Type: application/json

{
  "repo_id": "<repository-uuid>",
  "conversation_id": null,
  "message": "How does repository indexing work?"
}
```

JSON responses include `answer`, `conversation_id`, original/standalone queries, `chunks`, `retrieval_counts`, cited chunk IDs, and `timings_ms`. Pass the returned conversation ID on subsequent turns. Streaming uses `metadata`, `token`, and `done` events, or an `error` event on failure. See `/docs` for schemas and parameters.

## Project structure

```text
Codebase-Intelligence/
├── README.md
├── CHANGELOG.md
├── .env.example
├── docs/assets/                  # README visuals and provenance
├── backend/                     # Supported Python application
│   ├── main.py                  # API, auth, SSE, workers, static serving
│   ├── config.py                # Settings and safety limits
│   ├── pyproject.toml
│   ├── uv.lock
│   ├── supabase_schema.sql      # Fresh-install schema
│   ├── migrations/              # Ordered database upgrades
│   ├── ingestion/
│   │   ├── git_clone.py         # Validation and temporary clones
│   │   ├── loader.py            # Text loading and SHA-256 manifests
│   │   ├── chunker.py           # AST-aware and fallback chunks
│   │   ├── dependency.py        # Imports, inheritance, calls
│   │   ├── summarizer.py        # Outlines and optional LLM summaries
│   │   ├── embedder.py          # Provider adapters and request limits
│   │   ├── vector_store.py      # Storage, staged indexes, hybrid search
│   │   └── jobs.py              # Claims, leases, retries, recovery
│   ├── retrieval/
│   │   ├── query_router.py      # Rewrites and file/symbol hints
│   │   ├── retriever.py         # Search and context expansion
│   │   ├── reranker.py          # Relevance and context budgets
│   │   ├── chat_engine.py       # Cited answers and memory
│   │   └── llm.py               # NVIDIA chat client
│   └── tests/                   # Unit tests and live smoke scripts
└── frontend/
    ├── package.json
    ├── package-lock.json
    ├── vite.config.js           # Development proxy and build settings
    ├── public/                  # Application branding
    └── src/
        ├── App.jsx              # Application state and pages
        ├── api.js               # Authenticated API and SSE client
        ├── lib/auth.js          # Browser sessions
        ├── pages/               # Landing and workspace
        └── components/          # Chat, sidebar, ingestion, messages, UI
```

The root `pyproject.toml`, `src/`, `app/`, and root `tests/` are legacy prototype/compatibility files retained locally and ignored by Git. Use **`backend/`** for Python dependency installation, execution, and tests. See the [backend README](backend/README.md) for module/scoring details and the [changelog](CHANGELOG.md) for recorded changes.

## Index reliability and ownership

- **Independent ownership:** different users can index the same URL independently. Each user currently has one index per URL; choosing another branch updates that index.
- **Durable work:** jobs survive restarts. Atomic claims, fenced updates, leases, and heartbeats coordinate workers and prevent stale publication.
- **Safe replacement:** failed rebuilds preserve the previous working index.
- **Initial failures:** terminal failure removes the empty repository and staging chunks, while retaining the failed job, its owner, and its error.
- **Bounded retries:** transient database/transport failures can retry. Restarted attempts rebuild staging from scratch rather than resume partial embedding progress.
- **Shared budgets:** Voyage and NVIDIA request slots are coordinated through Supabase across processes and hosts. Key hashes identify budgets; waiting background work does not reserve future interactive slots.
- **Backend-only storage:** browsers use Supabase for auth. Application tables and RPCs are restricted to the backend service role by the schema/migrations.

## Limits and data handling

| Area                | Current default or behavior                                                                                                   |
| ------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| Repository source   | HTTPS GitHub URLs; intended for public repositories. No private-repository credential flow is provided.                       |
| History             | Shallow checkout of the selected branch.                                                                                      |
| Loaded files        | `MAX_TOTAL_FILES=2000`.                                                                                                       |
| Individual file     | `MAX_FILE_SIZE_BYTES=500000` — 500 KB.                                                                                        |
| Total source budget | `MAX_TOTAL_BYTES=50000000` — 50 MB.                                                                                           |
| AST-aware languages | Python, JavaScript, TypeScript, JSX, TSX.                                                                                     |
| Other readable text | Line-based fallback chunks.                                                                                                   |
| Exclusions          | Environment files, `.pem`/`.key` files, symlinks, ignored directories, configured binary/media extensions, and `.lock` files. |
| Local source        | Only the application's `backend/` directory.                                                                                  |
| Answer context      | Approximately 6,000 tokens by default.                                                                                        |

### Coverage and tradeoffs

Directory exclusions include `.git`, `.github`, virtual environments, `node_modules`, caches, build outputs, and common editor directories. Empty, oversized, and unreadable files are skipped. File selection stops at the file count or total byte budget, so a successful index can represent only part of a checkout. Other readable text, including configuration and documentation, uses fallback chunks; unsupported languages do not receive AST-derived dependency evidence.

Ingestion statistics report loaded files, chunks, changed/deleted files, dependency-driven refreshes, and reused/new embeddings. They do not provide an exhaustive omitted-file report. Retrieval also selects a bounded evidence set rather than reading every indexed file for each answer. Static relationships and generated summaries cannot establish behavior absent from that evidence.

### Data handling

Selected source goes to the configured hosted embedding provider. Retrieved source and applicable summaries go to NVIDIA for reranking and answers; optional LLM summaries also use the hosted model. Supabase stores indexed source, vectors, metadata, jobs, and conversations. Exclusions reduce ingestion of common secret files but do not detect every secret embedded in ordinary source. Index material you are authorized to process through these services.

## Verification

### Backend unit suite

From the repository root:

```powershell
cd backend
uv sync --locked
uv run python -m unittest discover -s tests -v
```

Unit tests mock external APIs and cover chunking, embeddings, ingestion, jobs, retrieval, auth, and ownership. On Windows, a symlink test may skip if symlinks cannot be created. Async tests need permission to create local event-loop sockets.

### Frontend build

From the repository root:

```powershell
cd frontend
npm ci
npm run build
```

### Optional live smoke checks

From `backend/`, with credentials and network access:

```powershell
uv run python tests/smoke_test_ingestion.py
uv run python tests/smoke_test_embeddings.py
uv run python tests/smoke_test_huggingface.py
```

These scripts are separate from unit verification and contact external services, consuming quota or potentially incurring usage charges. The embedding script writes an ownerless maintenance index hidden from workspaces. The Hugging Face script checks two documents and a query without database writes.

For a manual end-to-end check, sign in, index a small public repository, inspect an answer's citations, reload the conversation, and reindex. Confirm a second account cannot access the first account's repository or conversation.

## Serving a built frontend

Build before starting the backend:

```powershell
cd frontend
npm ci
npm run build
cd ../backend
uv run python main.py
```

FastAPI detects `frontend/dist` at startup and serves the app at `http://127.0.0.1:8000/` and `/workspace`. Allow `http://127.0.0.1:8000/workspace` in Supabase redirects when using that local origin.

For a hosted process, run without the development reloader from `backend/`:

```bash
uv run uvicorn main:app --host 0.0.0.0 --port 8000
```

Configure HTTPS/public routing through your host or reverse proxy, supply backend environment variables securely, and allow the production `/workspace` OAuth redirect. Preserve SSE streaming through proxies. Current CORS settings allow all origins; review them for your intended frontend origin. `python main.py` is the local development launcher and binds to loopback with reload enabled.

## Troubleshooting

| Symptom                                      | What to check                                                                                                             |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| Google sign-in unavailable                   | Check `SUPABASE_URL`, the separate `SUPABASE_ANON_KEY`, and Google provider settings. Restart after editing `.env`.       |
| OAuth redirect failure                       | Check Google's Supabase callback and the exact app `/workspace` URL, including port and `localhost` versus `127.0.0.1`.   |
| Missing tables/RPCs                          | Apply the fresh-install schema or all ordered migrations. Use the backend secret/service-role key.                        |
| Workspace requests return `401`              | Sign in again. A supplied user ID alone does not authorize access.                                                        |
| Older repository missing                     | Check `owner_id`; re-ingest while signed in or arrange explicit administrator assignment.                                 |
| New repository absent                        | Poll its job. It appears after nonempty publication; failed ingestion retains the error and removes the empty repository. |
| Incompatible index after model change        | Restart and reindex. Equal vector dimensions do not make models interchangeable.                                          |
| Slow or quota-limited indexing               | Check provider RPM/TPM, credits, model access, and the relevant app request limit.                                        |
| Hugging Face lists model but inference fails | Check inference permissions, balance, and availability through the configured endpoint.                                   |
| Clone failure                                | Verify the public HTTPS GitHub URL, branch, Git installation, and network access.                                         |
| Missing source or relationships              | Check exclusions, source limits, parsers, and whether reindexing is needed.                                               |
| Built frontend unavailable                   | Build in `frontend/`, then restart the backend to detect assets.                                                          |

## Contributing

Contributions can improve source understanding, retrieval relevance, indexing reliability, accessibility, or documentation.

1. Fork the repository and create a focused branch.
2. Read this README and [backend/README.md](backend/README.md). Run unit tests and the frontend build to establish a baseline.
3. Keep changes focused and keep secrets, environments, and build output out of the patch.
4. Add regression coverage for behavior changes. Verify user isolation for authorization changes; provide representative questions and evidence comparisons for retrieval changes.
5. Run relevant checks and `git diff --check`.
6. Open a pull request describing the problem, resulting behavior, validation, and configuration/migration steps.

Useful areas include additional language parsers, dependency-resolution edge cases, retrieval evaluation, provider diagnostics, and clearer indexing failure states. Schema changes should account for fresh installs and ordered upgrades.
