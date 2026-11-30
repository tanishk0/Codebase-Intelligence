from pathlib import Path
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(ROOT_DIR / ".env"), str(BACKEND_DIR / ".env")),
        extra="ignore",
    )

    # External API & Database credentials
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_ANON_KEY: str = ""
    NVIDIA_API_KEY: str = ""

    # Select embeddings independently of NVIDIA chat and reranking.
    EMBEDDING_PROVIDER: Literal["voyage", "nvidia", "huggingface"] = "voyage"
    HF_TOKEN: str = ""
    HUGGINGFACE_BASE_URL: str = "https://router.huggingface.co/hf-inference/models"
    HUGGINGFACE_EMBED_MODEL: str = "nvidia/Nemotron-3-Embed-1B-BF16"
    HUGGINGFACE_REQUESTS_PER_MINUTE: int = 10  # Set to your account's quota
    VOYAGE_API_KEY: str = ""
    VOYAGE_BASE_URL: str = "https://api.voyageai.com/v1"
    VOYAGE_EMBED_MODEL: str = "voyage-code-4"
    VOYAGE_REQUESTS_PER_MINUTE: int = 3  # Raise to your dashboard quota

    NVIDIA_BASE_URL: str = "https://integrate.api.nvidia.com/v1"
    NVIDIA_EMBED_MODEL: str = "nvidia/nemotron-3.5-embed-8b"
    NVIDIA_CHAT_MODEL: str = "nvidia/nemotron-3-ultra-550b-a55b"
    NVIDIA_FAST_MODEL: str = "nvidia/nemotron-3-ultra-550b-a55b"
    NVIDIA_RERANK_MODEL: str = "nvidia/llama-nemotron-rerank-vl-1b-v2"
    NVIDIA_RERANK_URL: str = "https://ai.api.nvidia.com/v1/retrieval/nvidia/llama-nemotron-rerank-vl-1b-v2/reranking"
    EMBEDDING_DIMENSIONS: int = 1024
    EMBED_BATCH_SIZE: int = 32
    NVIDIA_REQUESTS_PER_MINUTE: int = 35  # Free tier is ~40 RPM; keep headroom
    NVIDIA_INTERACTIVE_RESERVED_RPM: int = 10  # Reserved RPM headroom for chat while background jobs run
    SUPABASE_BATCH_SIZE: int = 100

    @property
    def embedding_api_key(self) -> str:
        return self.HF_TOKEN if self.EMBEDDING_PROVIDER == "huggingface" else getattr(self, f"{self.EMBEDDING_PROVIDER.upper()}_API_KEY")

    @property
    def embedding_key_name(self) -> str:
        return "HF_TOKEN" if self.EMBEDDING_PROVIDER == "huggingface" else f"{self.EMBEDDING_PROVIDER.upper()}_API_KEY"

    @property
    def embedding_model(self) -> str:
        return getattr(self, f"{self.EMBEDDING_PROVIDER.upper()}_EMBED_MODEL")

    # Retrieval defaults
    RETRIEVAL_CANDIDATE_POOL: int = 40
    RETRIEVAL_MIN_RELEVANCE: float = 0.5
    # Optional operational ceilings; relevance determines the default result count.
    RETRIEVAL_TOP_K: int | None = None
    RETRIEVAL_MAX_CONTEXT_CHUNKS: int | None = None
    RETRIEVAL_MAX_SUPPORTING_CHUNKS: int | None = None
    RETRIEVAL_MAX_CHUNKS_PER_FILE: int | None = None
    RETRIEVAL_CONTEXT_TOKEN_BUDGET: int = 6_000

    # Background indexing jobs
    INDEX_JOB_LEASE_SECONDS: int = 900       # A worker that stops heartbeating is presumed dead
    INDEX_JOB_HEARTBEAT_SECONDS: float = 60.0  # Lease extension interval during active jobs
    INDEX_JOB_POLL_SECONDS: float = 2.0      # Idle poll interval for the job worker

    # Ingestion limits
    MAX_FILE_SIZE_BYTES: int = 500_000       # 500 KB per file limit
    MAX_TOTAL_FILES: int = 2_000             # Safety cap for huge repos
    MAX_TOTAL_BYTES: int = 50_000_000        # 50 MB total source cap to stay well under 512 MB RAM

    # File / directory filters
    IGNORED_DIRS: set[str] = {
        ".git",
        ".github",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        ".vscode",
        ".idea",
    }

    IGNORED_EXTENSIONS: set[str] = {
        # Binaries & archives
        ".exe", ".dll", ".so", ".dylib", ".zip", ".tar", ".gz", ".7z",
        # Images & Media
        ".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".mp4", ".mp3", ".pdf",
        # Lockfiles (too noisy for code RAG)
        ".lock",
        # Compiled Python
        ".pyc", ".pyo", ".pyd",
    }


settings = Settings()
