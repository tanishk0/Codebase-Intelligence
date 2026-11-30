from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import math
import threading
import time
from typing import Callable, Iterator, Literal
import httpx
from config import settings
from ingestion.chunker import CodeChunk

# Only these are worth retrying; 4xx like 400/401/403/404/410 are permanent and should fail fast.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_BACKOFF_SECONDS = 60.0


@dataclass
class EmbeddedChunk:
    chunk: CodeChunk
    embedding: list[float]


class EmbeddingError(RuntimeError):
    """Raised when the embedding API fails permanently or exhausts retries."""


class RateLimiter:
    """Thread-safe priority rate limiter that spaces requests under an RPM budget.

    Interactive calls (chat, query embedding, reranking) use the full RPM rate, while
    background calls (batch passage indexing) use a lower rate when `reserved_interactive_rpm`
    is set so background indexing never starves interactive chat.
    """

    def __init__(
        self,
        requests_per_minute: int,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        reserved_interactive_rpm: int = 0,
        shared_key: str | None = None,
    ) -> None:
        self.min_interval = 60.0 / requests_per_minute if requests_per_minute > 0 else 0.0
        bg_rpm = max(1, requests_per_minute - reserved_interactive_rpm) if requests_per_minute > 0 else 0
        self.background_interval = 60.0 / bg_rpm if bg_rpm > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._last_dispatched = float("-inf")
        self._last_background = float("-inf")
        self.shared_key = shared_key
        self._lock = threading.Lock()

    def wait(self, priority: Literal["interactive", "background"] = "interactive") -> None:
        while True:
            if self.shared_key:
                # The database coordinates the same provider budget across processes/hosts.
                from ingestion.vector_store import shared_supabase_client
                wait_seconds = float(shared_supabase_client().rpc("try_nvidia_request", {
                    "p_key": self.shared_key, "p_interval": self.min_interval,
                    "p_background_interval": self.background_interval,
                    "p_background": priority == "background",
                }).execute().data)
            else:
                with self._lock:
                    now = self._clock()
                    ready = self._last_dispatched + self.min_interval
                    if priority == "background":
                        ready = max(ready, self._last_background + self.background_interval)
                    wait_seconds = max(0.0, ready - now)
                    if wait_seconds <= 1e-9:
                        self._last_dispatched = now
                        if priority == "background":
                            self._last_background = now
                        return
            if wait_seconds <= 0:
                return
            # Waiting callers never reserve future slots ahead of interactive traffic.
            self._sleep(wait_seconds)


_SHARED_LIMITERS: dict[str, RateLimiter] = {}
_SHARED_LIMITERS_LOCK = threading.Lock()


def shared_rate_limiter(
    name: str,
    requests_per_minute: int,
    reserved_interactive_rpm: int | None = None,
    api_key: str | None = None,
) -> RateLimiter:
    """Returns a process-wide thread-safe limiter per provider."""
    with _SHARED_LIMITERS_LOCK:
        limiter = _SHARED_LIMITERS.get(name)
        if limiter is None:
            reserved = (
                reserved_interactive_rpm
                if reserved_interactive_rpm is not None
                else settings.NVIDIA_INTERACTIVE_RESERVED_RPM
            )
            provider_key = settings.NVIDIA_API_KEY if api_key is None else api_key
            shared_key = hashlib.sha256(provider_key.encode()).hexdigest() if (
                settings.SUPABASE_URL and settings.SUPABASE_KEY and provider_key
            ) else None
            limiter = RateLimiter(requests_per_minute, reserved_interactive_rpm=reserved, shared_key=shared_key)
            _SHARED_LIMITERS[name] = limiter
        return limiter


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header, which may be delta-seconds or an HTTP date."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


class Embedder:
    """Generates code and query vectors using the configured embedding provider."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        dimensions: int | None = None,
        batch_size: int | None = None,
        requests_per_minute: int | None = None,
        max_retries: int = 5,
        timeout: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        rate_limiter: RateLimiter | None = None,
        provider: Literal["voyage", "nvidia", "huggingface"] | None = None,
    ) -> None:
        self.provider = provider if provider is not None else settings.EMBEDDING_PROVIDER
        if self.provider not in {"voyage", "nvidia", "huggingface"}:
            raise ValueError("EMBEDDING_PROVIDER must be 'voyage', 'nvidia', or 'huggingface'.")
        prefix = self.provider.upper()
        key_name = "HF_TOKEN" if self.provider == "huggingface" else f"{prefix}_API_KEY"
        self.api_key = api_key if api_key is not None else getattr(settings, key_name)
        if not self.api_key:
            raise ValueError(f"{key_name} is missing. Set it in your .env file.")

        self.base_url = (base_url or getattr(settings, f"{prefix}_BASE_URL")).rstrip("/")
        self.model = model or getattr(settings, f"{prefix}_EMBED_MODEL")
        self.dimensions = dimensions or settings.EMBEDDING_DIMENSIONS
        self.batch_size = batch_size or settings.EMBED_BATCH_SIZE
        self.max_retries = max_retries
        self.timeout = timeout
        self._sleep = sleep
        rpm = requests_per_minute if requests_per_minute is not None else getattr(settings, f"{prefix}_REQUESTS_PER_MINUTE")
        if rate_limiter is not None:
            self.rate_limiter = rate_limiter
        elif requests_per_minute is None and sleep is time.sleep:
            self.rate_limiter = shared_rate_limiter(
                "nvidia_nim" if self.provider == "nvidia" else self.provider, rpm,
                reserved_interactive_rpm=settings.NVIDIA_INTERACTIVE_RESERVED_RPM if self.provider == "nvidia" else 1,
                api_key=self.api_key,
            )
        else:
            self.rate_limiter = RateLimiter(rpm, sleep=sleep)

    def check_index(self, repository: dict) -> None:
        """Reject vectors from a different model, even when dimensions match."""
        if (repository.get("embed_model") != self.model
                or repository.get("embedding_dim") != self.dimensions):
            raise ValueError("Reindex this repository with the configured embedding model before searching.")

    def _backoff(self, attempt: int, response: httpx.Response | None = None) -> float:
        retry_after = parse_retry_after(response.headers.get("Retry-After")) if response is not None else None
        delay = retry_after if retry_after is not None else 2 ** (attempt + 1)
        return min(delay, MAX_BACKOFF_SECONDS)

    def _embed_batch(
        self,
        texts: list[str],
        input_type: Literal["passage", "query"],
        client: httpx.Client,
    ) -> list[list[float]]:
        if not texts:
            return []

        url = f"{self.base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        safe_texts = [t if (isinstance(t, str) and t.strip()) else "# empty" for t in texts]
        payload = {
            "input": safe_texts,
            "model": self.model,
            "input_type": "document" if input_type == "passage" else "query",
            "output_dimension": self.dimensions,
            "output_dtype": "float",
            "truncation": False,
        }
        if self.provider == "nvidia":
            payload = {
                "input": safe_texts, "model": self.model, "input_type": input_type,
                "dimensions": self.dimensions, "encoding_format": "float", "truncate": "NONE",
            }
        elif self.provider == "huggingface":
            url = f"{self.base_url}/{self.model}/pipeline/feature-extraction"
            payload = {
                "inputs": [f"{'query' if input_type == 'query' else 'passage'}: {text}" for text in safe_texts],
                "normalize": True, "truncate": False,
            }

        priority: Literal["interactive", "background"] = "interactive" if input_type == "query" else "background"
        for attempt in range(self.max_retries + 1):
            is_last = attempt == self.max_retries
            self.rate_limiter.wait(priority)

            try:
                response = client.post(url, headers=headers, json=payload)
            except httpx.TransportError as exc:
                # Network-level failure (timeout, connection reset): transient, retry.
                if is_last:
                    raise EmbeddingError(f"Embedding request failed after {attempt + 1} attempts: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue

            if response.status_code in RETRYABLE_STATUS:
                if is_last:
                    raise EmbeddingError(
                        f"Embedding API returned {response.status_code} after {attempt + 1} attempts: "
                        f"{response.text[:200]}"
                    )
                self._sleep(self._backoff(attempt, response))
                continue

            if response.status_code >= 400:
                # Permanent client error (bad key, retired model, bad payload): fail fast, no retries.
                raise EmbeddingError(
                    f"Embedding API returned {response.status_code} for model '{self.model}': {response.text[:200]}"
                )

            if self.provider == "huggingface":
                vectors = response.json()
                # Nemotron supports shorter vectors when sliced and L2-normalized.
                if not isinstance(vectors, list) or any(
                    not isinstance(v, list) or len(v) < self.dimensions
                    or any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in v)
                    for v in vectors
                ):
                    raise EmbeddingError("Hugging Face must return one embedding vector per input, not similarity scores.")
                vectors = [v[:self.dimensions] for v in vectors]
                norms = [math.sqrt(sum(x * x for x in v)) for v in vectors]
                if any(not math.isfinite(norm) or norm == 0 for norm in norms):
                    raise EmbeddingError("Hugging Face returned an invalid embedding vector.")
                vectors = [[x / norm for x in v] for v, norm in zip(vectors, norms)]
            else:
                items = sorted(response.json()["data"], key=lambda item: item["index"])
                vectors = [item["embedding"] for item in items]
            if len(vectors) != len(texts):
                raise EmbeddingError(f"Expected {len(texts)} embeddings, got {len(vectors)}")
            return vectors

        raise EmbeddingError("Unreachable: retry loop exited without result")  # pragma: no cover

    def iter_embedded_batches(
        self,
        texts: list[str],
        input_type: Literal["passage", "query"] = "passage",
    ) -> Iterator[list[list[float]]]:
        """Yields embeddings batch by batch so callers can persist incrementally."""
        with httpx.Client(timeout=self.timeout) as client:
            for start in range(0, len(texts), self.batch_size):
                yield self._embed_batch(texts[start : start + self.batch_size], input_type=input_type, client=client)

    def embed_texts(
        self,
        texts: list[str],
        input_type: Literal["passage", "query"] = "passage",
    ) -> list[list[float]]:
        """Embeds a list of strings in batches."""
        all_embeddings: list[list[float]] = []
        for batch in self.iter_embedded_batches(texts, input_type=input_type):
            all_embeddings.extend(batch)
        return all_embeddings

    def embed_query(self, query: str) -> list[float]:
        """Embeds a single user search query using input_type='query'."""
        if not query or not query.strip():
            raise ValueError("Search query cannot be empty.")
        return self.embed_texts([query], input_type="query")[0]

    def iter_embedded_chunks(self, chunks: list[CodeChunk]) -> Iterator[list[EmbeddedChunk]]:
        """Yields EmbeddedChunk batches aligned with the embedding batch size."""
        texts = [c.content for c in chunks]
        offset = 0
        for vectors in self.iter_embedded_batches(texts, input_type="passage"):
            batch_chunks = chunks[offset : offset + len(vectors)]
            offset += len(vectors)
            yield [EmbeddedChunk(chunk=c, embedding=v) for c, v in zip(batch_chunks, vectors, strict=True)]

    def embed_chunks(self, chunks: list[CodeChunk]) -> list[EmbeddedChunk]:
        """Embeds a list of CodeChunk objects and returns EmbeddedChunk instances."""
        result: list[EmbeddedChunk] = []
        for batch in self.iter_embedded_chunks(chunks):
            result.extend(batch)
        return result
