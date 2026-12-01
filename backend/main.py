import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import time
from typing import Any, Iterator
from urllib.parse import urlencode
import uuid
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn

from config import BACKEND_DIR, ROOT_DIR, settings
from ingestion.chunker import TreeSitterChunker
from ingestion.embedder import Embedder
from ingestion.git_clone import RepoCloner, validate_github_url
from ingestion.jobs import IndexJobStore, public_job, retryable_error
from ingestion.loader import build_file_manifest, load_repository_files
from ingestion.summarizer import RepoSummarizer
from ingestion.vector_store import SupabaseVectorStore
from retrieval.chat_engine import ConversationalRAGEngine
from retrieval.llm import NvidiaChatClient
from retrieval.query_router import QueryRewriteError
from retrieval.reranker import RerankerServiceError
from retrieval.retriever import CodebaseRetriever

FRONTEND_DIR = ROOT_DIR / "frontend"
LOCAL_REPO_URL = "https://github.com/local/codebase-copilot"
_SYNC_LOCKS: dict[str, asyncio.Lock] = {}
_WORKER_GATE = asyncio.Semaphore(1)
_LOG = logging.getLogger(__name__)
_WORKER_ID = f"worker-{uuid.uuid4().hex[:8]}"


def _execute_ingest(raw_url: str, branch: str | None = None, llm_summaries: bool = False, owner_id: str | None = None, *, job: dict[str, Any] | None = None) -> dict[str, Any]:
    """Loads files with SHA-256 hashes, chunks ASTs, and runs full or incremental indexing."""
    store = SupabaseVectorStore()
    embedder = Embedder()
    llm_client = NvidiaChatClient() if llm_summaries else None
    summarizer = RepoSummarizer(llm_client=llm_client)
    chunker = TreeSitterChunker()

    if raw_url.lower() == "local" or raw_url.rstrip("/") == LOCAL_REPO_URL:
        files = load_repository_files(BACKEND_DIR)
        chunks = chunker.chunk_all(files)
        repo_url_key = LOCAL_REPO_URL
        branch_label = branch if branch and branch.lower() != "default" else "main"
    else:
        cloner = RepoCloner(raw_url, branch=branch or None)
        try:
            repo_dir = cloner.clone()
            files = load_repository_files(repo_dir)
            chunks = chunker.chunk_all(files)
            repo_url_key = raw_url.rstrip("/")
            branch_label = cloner.resolved_branch
        finally:
            cloner.cleanup()

    if not chunks:
        raise ValueError("No indexable source files found in repository.")

    repo_id = store.index_chunks(
        repo_url=repo_url_key,
        chunks=chunks,
        embedder=embedder,
        branch=branch_label,
        files=files,
        include_summaries=True,
        summarizer=summarizer,
        llm_summaries=llm_summaries,
        owner_id=owner_id,
        job_claim=job,
    )
    repo_meta = store.get_repository(repo_id) or {}
    return {
        "repo_id": repo_id,
        "repo_url": repo_url_key,
        "file_count": len(files),
        "ast_chunk_count": len(chunks),
        "total_indexed_chunks": repo_meta.get("chunk_count", len(chunks)),
        **store.last_sync_stats,
    }


async def _heartbeat_loop(job_store: IndexJobStore, job: dict[str, Any]) -> None:
    """Periodically extends the job lease while an indexing job is actively running."""
    while True:
        await asyncio.sleep(settings.INDEX_JOB_HEARTBEAT_SECONDS)
        try:
            renewed = await asyncio.to_thread(
                job_store.heartbeat, job["id"], settings.INDEX_JOB_LEASE_SECONDS,
                worker_id=job["worker_id"], attempt=job["attempt"],
            )
            if not renewed:
                _LOG.warning("Index job %s lost its lease", job["id"])
                return
        except Exception:
            _LOG.exception("Index heartbeat failed for %s", job["id"])


async def _run_job_record(job: dict[str, Any], job_store: IndexJobStore) -> None:
    """Executes a claimed indexing job with periodic lease heartbeats and updates its terminal status."""
    job_id = str(job.get("id") or job.get("job_id") or "")
    repo_url = str(job.get("repo_url") or "")
    branch = str(job.get("branch") or "main")
    llm_summaries = bool(job.get("llm_summaries", False))
    lock_key = LOCAL_REPO_URL if repo_url.lower() == "local" else repo_url.rstrip("/")
    lock = _SYNC_LOCKS.setdefault(lock_key, asyncio.Lock())

    heartbeat_task = asyncio.create_task(_heartbeat_loop(job_store, job))
    try:
        async with lock:
            repo = await asyncio.to_thread(SupabaseVectorStore().get_repository, str(job.get("repo_id") or ""))
            if not repo:
                raise ValueError("Repository no longer exists.")
            stats = await asyncio.to_thread(_execute_ingest, repo_url, branch, llm_summaries, repo.get("owner_id"), job=job)
        await asyncio.to_thread(job_store.succeed, job_id, stats=stats, worker_id=job["worker_id"], attempt=job["attempt"])
    except Exception as exc:
        try:
            await asyncio.to_thread(job_store.fail, job_id, str(exc), worker_id=job["worker_id"],
                                    attempt=job["attempt"], retry=retryable_error(exc))
        except Exception:
            _LOG.exception("Could not record failure for index job %s", job_id)
        _LOG.exception("Index job %s failed", job_id)
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


async def _claim_and_run_once() -> None:
    """Claims and executes one queued job from `index_jobs` if available."""
    async with _WORKER_GATE:
        try:
            job_store = IndexJobStore()
            await asyncio.to_thread(job_store.sweep_expired)
            claimed = await asyncio.to_thread(
                job_store.claim_next, _WORKER_ID, settings.INDEX_JOB_LEASE_SECONDS
            )
            if claimed:
                await _run_job_record(claimed, job_store=job_store)
        except Exception:
            _LOG.exception("Index worker failed")


async def _background_job_worker_loop() -> None:
    while True:
        await asyncio.sleep(settings.INDEX_JOB_POLL_SECONDS)
        if settings.embedding_api_key and settings.SUPABASE_URL and settings.SUPABASE_KEY:
            await _claim_and_run_once()


async def _background_local_sync_loop() -> None:
    """Watches the local workspace and enqueues an incremental sync job when saved files change."""
    while True:
        await asyncio.sleep(15)
        if not (settings.embedding_api_key and settings.SUPABASE_URL and settings.SUPABASE_KEY):
            continue
        try:
            store = SupabaseVectorStore()
            repos = await asyncio.to_thread(store.list_repositories)
            files = await asyncio.to_thread(load_repository_files, BACKEND_DIR)
            new_hashes = build_file_manifest(files)
            for local_repo in (r for r in repos if r.get("repo_url") == LOCAL_REPO_URL):
                repo_id = str(local_repo["id"])
                full_meta = await asyncio.to_thread(store.get_repository, repo_id)
                old_hashes = (full_meta or {}).get("file_hashes")
                if isinstance(old_hashes, dict) and old_hashes and new_hashes != old_hashes:
                    job_store = IndexJobStore()
                    await asyncio.to_thread(
                        job_store.enqueue, repo_id, LOCAL_REPO_URL,
                        str(local_repo.get("branch") or "main"), "incremental", False,
                    )
        except Exception:
            _LOG.exception("Local index watcher failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    sync_task = asyncio.create_task(_background_local_sync_loop())
    worker_task = asyncio.create_task(_background_job_worker_loop())
    try:
        yield
    finally:
        sync_task.cancel()
        worker_task.cancel()
        await asyncio.gather(sync_task, worker_task, return_exceptions=True)


app = FastAPI(title="Arcline API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class IngestRequest(BaseModel):
    repo_url: str
    branch: str | None = None
    llm_summaries: bool = False


class ChatRequest(BaseModel):
    message: str
    repo_id: str | None = None
    conversation_id: str | None = None


class CreateConversationRequest(BaseModel):
    title: str = "New chat"


_TOKEN_CACHE_TTL_SECONDS = 300.0
_TOKEN_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _verify_supabase_token(token: str) -> dict[str, Any] | None:
    """Verifies a Supabase Auth JWT and returns normalized operator profile metadata."""
    cleaned = (token or "").strip()
    if not cleaned:
        return None

    now = time.monotonic()
    cached = _TOKEN_CACHE.get(cleaned)
    if cached and cached[0] > now:
        return dict(cached[1])

    try:
        from ingestion.vector_store import shared_supabase_client

        client = shared_supabase_client()
        res = client.auth.get_user(cleaned)
        user = getattr(res, "user", None)
        if not user or not getattr(user, "id", None):
            return None

        meta = dict(getattr(user, "user_metadata", None) or {})
        app_meta = dict(getattr(user, "app_metadata", None) or {})
        email = str(getattr(user, "email", None) or meta.get("email") or "")
        fallback_name = email.split("@")[0] if "@" in email else "Operator"
        profile = {
            "id": str(user.id),
            "email": email,
            "name": str(
                meta.get("full_name")
                or meta.get("name")
                or meta.get("user_name")
                or fallback_name
            ),
            "avatar_url": str(meta.get("avatar_url") or meta.get("picture") or ""),
            "provider": str(app_meta.get("provider") or "google"),
        }
        _TOKEN_CACHE[cleaned] = (now + _TOKEN_CACHE_TTL_SECONDS, profile)
        return dict(profile)
    except Exception:
        return None


@dataclass
class AuthContext:
    """Request-scoped auth context verified via Supabase Auth (Google OAuth JWT)."""
    user_id: str | None = None
    email: str | None = None
    name: str | None = None
    avatar_url: str | None = None
    access_token: str | None = None


def get_auth_context(
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
) -> AuthContext:
    token = None
    if isinstance(authorization, str) and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip() or None

    resolved_user_id = None
    email = None
    name = None
    avatar_url = None

    if token:
        verified = _verify_supabase_token(token)
        if verified:
            resolved_user_id = verified.get("id")
            email = verified.get("email")
            name = verified.get("name")
            avatar_url = verified.get("avatar_url")

    return AuthContext(
        user_id=resolved_user_id,
        email=email,
        name=name,
        avatar_url=avatar_url,
        access_token=token,
    )


def require_auth(auth: AuthContext = Depends(get_auth_context)) -> AuthContext:
    if not auth.user_id or not auth.access_token:
        raise HTTPException(status_code=401, detail="Sign in with Google to access your workspace.")
    return auth


def require_repository(store: SupabaseVectorStore, repo_id: str, auth: AuthContext) -> dict[str, Any]:
    repo = store.get_repository(repo_id)
    if not repo or repo.get("owner_id") != auth.user_id:
        raise HTTPException(status_code=404, detail="Repository not found.")
    return repo


def require_conversation(store: SupabaseVectorStore, conversation_id: str, auth: AuthContext) -> dict[str, Any]:
    conversation = store.get_conversation(conversation_id)
    if not conversation or not conversation.get("repo_id"):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    require_repository(store, str(conversation["repo_id"]), auth)
    return conversation


def authorize_chat(store: SupabaseVectorStore, req: ChatRequest, auth: AuthContext) -> None:
    if req.conversation_id:
        conversation = require_conversation(store, req.conversation_id, auth)
        if req.repo_id and req.repo_id != str(conversation["repo_id"]):
            raise HTTPException(status_code=400, detail="Conversation does not belong to the selected repository.")
        req.repo_id = str(conversation["repo_id"])
    if not req.repo_id:
        raise HTTPException(status_code=400, detail="Select an indexed repository before asking a question.")
    require_repository(store, req.repo_id, auth)


@app.get("/api/auth/config")
def get_auth_config() -> dict[str, Any]:
    """Returns public Supabase Auth configuration for Google OAuth sign-in on the frontend."""
    anon_key = settings.SUPABASE_ANON_KEY.strip()
    if not anon_key and settings.SUPABASE_KEY.startswith("sb_publishable_"):
        anon_key = settings.SUPABASE_KEY.strip()
    return {
        "enabled": bool(settings.SUPABASE_URL and anon_key),
        "providers": ["google"],
        "supabase_url": settings.SUPABASE_URL.rstrip("/") if settings.SUPABASE_URL else "",
        "supabase_anon_key": anon_key,
    }


@app.get("/api/auth/google/url")
def get_google_oauth_url(redirect_to: str = Query(default="")) -> dict[str, Any]:
    """Returns the Supabase Google OAuth authorization URL."""
    if not settings.SUPABASE_URL:
        raise HTTPException(status_code=400, detail="SUPABASE_URL is not configured in .env")
    base_url = settings.SUPABASE_URL.rstrip("/")
    params: dict[str, str] = {"provider": "google"}
    if isinstance(redirect_to, str) and redirect_to.strip():
        params["redirect_to"] = redirect_to.strip()
    authorize_url = f"{base_url}/auth/v1/authorize?{urlencode(params)}"
    return {"url": authorize_url, "provider": "google"}


@app.get("/api/auth/me")
def get_current_user(auth: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Verifies the active Bearer token and returns the authenticated Google user profile."""
    if not auth.access_token:
        raise HTTPException(status_code=401, detail="Missing authentication token.")
    verified = _verify_supabase_token(auth.access_token)
    if not verified:
        raise HTTPException(status_code=401, detail="Invalid or expired authentication session.")
    return {"authenticated": True, "user": verified}


@app.post("/api/auth/logout")
def logout_user(auth: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Evicts the current access token from the server verification cache."""
    if auth.access_token:
        _TOKEN_CACHE.pop(auth.access_token, None)
    return {"ok": True}


@app.get("/api/health")
def health_check() -> dict[str, Any]:
    """Checks environment credentials and Supabase table readiness for the UI banner."""
    issues: list[str] = []
    if not settings.embedding_api_key:
        issues.append(f"{settings.embedding_key_name} is missing in .env")
    if not settings.NVIDIA_API_KEY:
        issues.append("NVIDIA_API_KEY is missing in .env")
    if not settings.SUPABASE_URL or not settings.SUPABASE_KEY:
        issues.append("SUPABASE_URL or SUPABASE_KEY is missing in .env")

    db_ready = False
    if not issues:
        try:
            store = SupabaseVectorStore()
            store.list_repositories()
            db_ready = True
        except Exception as exc:
            issues.append(
                f"Supabase tables not created yet ({exc}). Copy and run backend/supabase_schema.sql in your Supabase Dashboard -> SQL Editor."
            )

    return {
        "ok": len(issues) == 0 and db_ready,
        "db_ready": db_ready,
        "embed_provider": settings.EMBEDDING_PROVIDER,
        "embed_model": settings.embedding_model,
        "chat_model": settings.NVIDIA_CHAT_MODEL,
        "fast_model": settings.NVIDIA_FAST_MODEL,
        "issues": issues,
    }


@app.get("/api/repos")
def list_repos(_auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    try:
        store = SupabaseVectorStore()
        return {"repos": [repo for repo in store.list_repositories(owner_id=_auth.user_id)
                          if repo.get("active_run_id") and int(repo.get("chunk_count") or 0) > 0]}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/repos/{repo_id}")
def delete_repo(
    repo_id: str,
    _auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    try:
        store = SupabaseVectorStore()
        require_repository(store, repo_id, _auth)
        store.delete_repository(repo_id)
        return {"deleted": True, "repo_id": repo_id}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/repos/{repo_id}/conversations")
def list_conversations(repo_id: str, _auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    try:
        store = SupabaseVectorStore()
        require_repository(store, repo_id, _auth)
        return {"conversations": store.list_conversations(repo_id)}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/repos/{repo_id}/conversations")
def create_conversation(repo_id: str, req: CreateConversationRequest, _auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    try:
        store = SupabaseVectorStore()
        require_repository(store, repo_id, _auth)
        conversation_id = store.create_conversation(repo_id=repo_id, title=req.title.strip() or "New chat")
        conversation = store.get_conversation(conversation_id)
        return {"conversation": conversation}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/conversations/{conversation_id}/messages")
def get_conversation_messages(
    conversation_id: str,
    limit: int = Query(default=4, ge=1, le=50),
    before_id: int | None = Query(default=None, ge=1),
    _auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    try:
        store = SupabaseVectorStore()
        conversation = require_conversation(store, conversation_id, _auth)
        messages, has_more = store.get_conversation_messages(
            conversation_id, limit=limit, before_id=before_id
        )
        # One repository-scoped fetch per page, after ownership authorization.
        # Old IDs removed by a reindex remain unavailable rather than showing new code.
        chunk_ids = list(dict.fromkeys(
            chunk_id for message in messages if message.get("role") == "assistant"
            for chunk_id in (message.get("cited_chunk_ids") or [])
        ))
        chunks = store.fetch_chunks_by_ids(str(conversation["repo_id"]), chunk_ids) if chunk_ids else []
        by_id = {chunk["id"]: chunk for chunk in chunks}
        messages = [
            {**message, "chunks": [
                _format_retrieved_chunks([by_id[chunk_id]])[0]
                if chunk_id in by_id else {"id": chunk_id, "unavailable": True}
                for chunk_id in (message.get("cited_chunk_ids") or [])
            ]} if message.get("role") == "assistant" else message
            for message in messages
        ]
        return {
            "conversation": conversation,
            "messages": messages,
            "has_more": has_more,
            "next_before_id": messages[0]["id"] if has_more and messages else None,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/ingest")
async def ingest_repository(
    req: IngestRequest,
    background_tasks: BackgroundTasks,
    _auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    raw_url = req.repo_url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="Repository URL is required.")

    repo_url = LOCAL_REPO_URL if raw_url.lower() == "local" else raw_url.rstrip("/")
    try:
        if repo_url != LOCAL_REPO_URL:
            validate_github_url(repo_url)
        branch = req.branch or ("main" if repo_url == LOCAL_REPO_URL else "default")
        store = SupabaseVectorStore()
        repo_id = await asyncio.to_thread(store.get_or_create_repository, repo_url, branch, _auth.user_id)
        row = await asyncio.to_thread(IndexJobStore().enqueue, repo_id, repo_url, branch, "full", req.llm_summaries)
        background_tasks.add_task(_claim_and_run_once)
        return public_job(row)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/repos/{repo_id}/reindex")
async def reindex_repository(
    repo_id: str,
    background_tasks: BackgroundTasks,
    wait: bool = Query(default=False),
    _auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Queues a background incremental re-index job (or runs synchronously when `?wait=true`)."""
    try:
        store = SupabaseVectorStore()
        repo = await asyncio.to_thread(require_repository, store, repo_id, _auth)
        repo_url = str(repo["repo_url"])
        branch = str(repo.get("branch") or "main")

        job_store = IndexJobStore()
        row = await asyncio.to_thread(
            job_store.enqueue, repo_id, repo_url, branch, "incremental", False
        )
        if wait:
            while row["status"] in {"queued", "running"}:
                await _claim_and_run_once()
                row = await asyncio.to_thread(job_store.get, row["id"])
                if row["status"] in {"queued", "running"}:
                    await asyncio.sleep(1)
            if row["status"] != "succeeded":
                raise HTTPException(status_code=400, detail=row.get("error") or "Indexing failed.")
            return row.get("stats") or {}
        background_tasks.add_task(_claim_and_run_once)
        return public_job(row)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/repos/{repo_id}/sync")
async def sync_repository_async(
    repo_id: str,
    background_tasks: BackgroundTasks,
    _auth: AuthContext = Depends(require_auth),
) -> dict[str, Any]:
    """Queues an asynchronous incremental SHA-256 sync job for an existing repository."""
    try:
        store = SupabaseVectorStore()
        repo = await asyncio.to_thread(require_repository, store, repo_id, _auth)
        repo_url = str(repo["repo_url"])
        branch = str(repo.get("branch") or "main")

        job_store = IndexJobStore()
        row = await asyncio.to_thread(
            job_store.enqueue, repo_id, repo_url, branch, "incremental", False
        )
        background_tasks.add_task(_claim_and_run_once)
        return public_job(row)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}")
def get_index_job(job_id: str, _auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    """Returns the current status and stats of a background indexing job."""
    try:
        job_store = IndexJobStore()
        row = job_store.get(job_id)
        if not row:
            raise HTTPException(status_code=404, detail="Job not found.")
        if row.get("owner_id") != _auth.user_id:
            raise HTTPException(status_code=404, detail="Job not found.")
        if row.get("repo_id"):
            require_repository(SupabaseVectorStore(), str(row["repo_id"]), _auth)
        return {"job": public_job(row)}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/repos/{repo_id}/jobs")
def list_repo_index_jobs(repo_id: str, limit: int = Query(default=10, ge=1, le=50), _auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    """Lists recent indexing jobs for a repository."""
    try:
        job_store = IndexJobStore()
        require_repository(SupabaseVectorStore(), repo_id, _auth)
        rows = job_store.list_for_repo(repo_id, limit=limit)
        return {"jobs": [public_job(r) for r in rows]}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _format_retrieved_chunks(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": c.get("id"),
            "file_path": c.get("file_path"),
            "start_line": c.get("start_line"),
            "end_line": c.get("end_line"),
            "node_type": c.get("node_type"),
            "parent_class": c.get("parent_class", ""),
            "symbol_name": c.get("symbol_name", ""),
            "similarity": round(float(c.get("similarity") or 0.0), 4),
            "rrf_score": round(float(c.get("rrf_score") or 0.0), 4),
            "fts_rank": round(float(c.get("fts_rank") or 0.0), 4),
            "rerank_score": round(float(c.get("rerank_score") or 0.0), 4),
            "rerank_relevance": round(float(c["rerank_relevance"]), 4)
            if c.get("rerank_relevance") is not None else None,
            "is_context_expansion": bool(c.get("is_context_expansion", False)),
            "is_dependency_neighbor": bool(c.get("is_dependency_neighbor", False)),
            "content": c.get("content", ""),
        }
        for c in chunks
    ]


@app.post("/api/chat")
def chat_with_repo(req: ChatRequest, _auth: AuthContext = Depends(require_auth)) -> dict[str, Any]:
    if not req.message or not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    try:
        store = SupabaseVectorStore()
        authorize_chat(store, req, _auth)
        embedder = Embedder()
        llm = NvidiaChatClient()
        retriever = CodebaseRetriever(vector_store=store, embedder=embedder, llm_client=llm)
        engine = ConversationalRAGEngine(retriever=retriever, llm_client=llm, vector_store=store)

        conv_id = req.conversation_id
        if not conv_id and req.repo_id:
            try:
                conv_id = store.create_conversation(repo_id=req.repo_id, title=req.message[:80])
            except Exception:
                conv_id = None

        turn = engine.ask(
            user_message=req.message,
            repo_id=req.repo_id,
            conversation_id=conv_id,
        )

        return {
            "answer": turn.answer,
            "original_query": turn.plan.original_query,
            "standalone_query": turn.plan.standalone_query,
            "needs_retrieval": turn.plan.needs_retrieval,
            "target_symbol": turn.plan.target_symbol,
            "target_file": turn.plan.target_file,
            "conversation_id": turn.conversation_id,
            "cited_chunk_ids": turn.cited_chunk_ids,
            "chunks": _format_retrieved_chunks(turn.retrieval.chunks),
            "retrieval_counts": turn.retrieval.counts,
            "timings_ms": turn.timings_ms,
        }
    except HTTPException:
        raise
    except (QueryRewriteError, RerankerServiceError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/chat/stream")
def chat_with_repo_stream(req: ChatRequest, _auth: AuthContext = Depends(require_auth)) -> StreamingResponse:
    """Streams retrieved chunks and LLM answer tokens via Server-Sent Events (SSE)."""
    if not req.message or not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    store = SupabaseVectorStore()
    authorize_chat(store, req, _auth)
    embedder = Embedder()
    llm = NvidiaChatClient()
    retriever = CodebaseRetriever(vector_store=store, embedder=embedder, llm_client=llm)
    engine = ConversationalRAGEngine(retriever=retriever, llm_client=llm, vector_store=store)

    conv_id = req.conversation_id
    if not conv_id and req.repo_id:
        try:
            conv_id = store.create_conversation(repo_id=req.repo_id, title=req.message[:80])
        except Exception:
            conv_id = None

    def _event_generator() -> Iterator[str]:
        try:
            for event in engine.ask_stream(
                user_message=req.message,
                repo_id=req.repo_id,
                conversation_id=conv_id,
            ):
                if event["type"] == "metadata":
                    plan = event["plan"]
                    retrieval = event["retrieval"]
                    payload = {
                        "type": "metadata",
                        "conversation_id": event["conversation_id"],
                        "original_query": plan.original_query,
                        "standalone_query": plan.standalone_query,
                        "needs_retrieval": plan.needs_retrieval,
                        "target_symbol": plan.target_symbol,
                        "target_file": plan.target_file,
                        "chunks": _format_retrieved_chunks(retrieval.chunks),
                        "retrieval_counts": retrieval.counts,
                    }
                    yield f"data: {json.dumps(payload)}\n\n"
                else:
                    yield f"data: {json.dumps(event)}\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'detail': str(exc)})}\n\n"

    return StreamingResponse(_event_generator(), media_type="text/event-stream")


FRONTEND_DIR.mkdir(parents=True, exist_ok=True)
FRONTEND_DIST_DIR = FRONTEND_DIR / "dist"
if (FRONTEND_DIST_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST_DIR / "assets")), name="assets")
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR / "public")), name="static")


@app.get("/workspace")
@app.get("/")
def serve_frontend() -> FileResponse:
    dist_index = FRONTEND_DIST_DIR / "index.html"
    if dist_index.is_file():
        return FileResponse(str(dist_index))
    return FileResponse(str(FRONTEND_DIR / "index.html"))


@app.get("/{asset_name}")
def serve_public_asset(asset_name: str) -> FileResponse:
    public_dir = (FRONTEND_DIR / "public").resolve()
    asset = (public_dir / asset_name).resolve()
    if asset.parent != public_dir or not asset.is_file():
        raise HTTPException(status_code=404, detail="Not found.")
    return FileResponse(str(asset))


def main() -> None:
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)


if __name__ == "__main__":
    main()
