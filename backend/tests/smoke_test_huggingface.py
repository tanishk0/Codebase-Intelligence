"""Run manually after setting HF_TOKEN; requests a few vectors without database writes."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ingestion.embedder import Embedder


def main() -> None:
    embedder = Embedder(provider="huggingface", requests_per_minute=0, max_retries=0)
    documents = embedder.embed_texts([
        "def add(a, b): return a + b",
        "def subtract(a, b): return a - b",
    ])
    query = embedder.embed_query("Which function adds two numbers?")
    if len(documents) != 2 or any(len(v) != embedder.dimensions for v in [*documents, query]):
        raise RuntimeError("Unexpected embedding count or dimensions.")
    print(f"Model: {embedder.model}; documents: 2; queries: 1; dimensions: {len(query)}")
    print("Example similarity scores:", [round(sum(a * b for a, b in zip(query, v)), 4) for v in documents])


if __name__ == "__main__":
    main()
