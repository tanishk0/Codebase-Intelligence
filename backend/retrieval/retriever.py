from dataclasses import dataclass, field
import time
from typing import Any
from config import settings
from ingestion.embedder import VoyageEmbedder
from ingestion.vector_store import SupabaseVectorStore
from retrieval.llm import NvidiaChatClient
from retrieval.query_router import QueryPlan, QueryRouter
from retrieval.reranker import ContextAssembler, NvidiaCrossEncoderReranker


@dataclass
class RetrievalResult:
    plan: QueryPlan
    chunks: list[dict[str, Any]] = field(default_factory=list)
    repo_summary: str = ""
    no_relevant_code: bool = False
    timings_ms: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def cited_chunk_ids(self) -> list[int]:
        return [
            int(c["id"])
            for c in self.chunks
            if c.get("id") is not None and not c.get("is_context_expansion")
        ]

    def format_context_for_llm(self, include_repo_summary: bool = True) -> str:
        """Formats the retrieved chunks and repository summary into a cited prompt block."""
        sections: list[str] = []
        if include_repo_summary and self.repo_summary:
            sections.append(f"## Repository Overview\n{self.repo_summary}")

        if self.chunks:
            chunk_blocks: list[str] = []
            for idx, c in enumerate(self.chunks, start=1):
                fp = c.get("file_path", "unknown")
                start_l = c.get("start_line", 1)
                end_l = c.get("end_line", start_l)
                kind = c.get("node_type", "code")
                if c.get("is_dependency_neighbor"):
                    tag = f"1-hop dependency {kind}"
                elif c.get("is_context_expansion"):
                    tag = "context header"
                else:
                    tag = kind
                chunk_blocks.append(
                    f"### [{idx}] {fp}:L{start_l}-L{end_l} ({tag})\n```\n{c.get('content', '').strip()}\n```"
                )
            sections.append("## Retrieved Code Context\n" + "\n\n".join(chunk_blocks))
        elif self.no_relevant_code:
            sections.append("## Retrieval Status\nNo relevant indexed code chunks were found for this question.")

        return "\n\n".join(sections)


class CodebaseRetriever:
    """Unified hybrid code retriever: every query runs through keyword + semantic RRF search, reranking, and context expansion."""

    def __init__(
        self,
        vector_store: SupabaseVectorStore,
        embedder: VoyageEmbedder | None = None,
        llm_client: NvidiaChatClient | None = None,
        router: QueryRouter | None = None,
        model_reranker: NvidiaCrossEncoderReranker | None = None,
        assembler: ContextAssembler | None = None,
        candidate_pool: int | None = None,
    ) -> None:
        self.store = vector_store
        self.embedder = embedder or VoyageEmbedder()
        self.router = router or QueryRouter(llm_client=llm_client)
        self.model_reranker = model_reranker or NvidiaCrossEncoderReranker()
        self.assembler = assembler or ContextAssembler()
        self.candidate_pool = candidate_pool or settings.RETRIEVAL_CANDIDATE_POOL

    @staticmethod
    def _extract_dependency_symbols(chunks: list[dict[str, Any]], max_primary: int = 3) -> list[str]:
        """Collects 1-hop callers from the top primary chunks."""
        primary_symbols = {
            str(c.get("symbol_name") or "")
            for c in chunks
            if c.get("symbol_name") and c.get("node_type") in {"function", "method", "class"}
        }
        ordered: list[str] = []
        seen: set[str] = set()

        for c in chunks[:max_primary]:
            called_by_list = [str(x) for x in (c.get("called_by") or []) if x]
            for sym in called_by_list:
                bare = sym.rsplit(".", 1)[-1]
                if not bare or bare in primary_symbols or sym in seen:
                    continue
                seen.add(sym)
                ordered.append(sym)

        return ordered

    def retrieve(
        self,
        user_message: str,
        repo_id: str,
        *,
        history: list[dict[str, Any]] | None = None,
        rolling_summary: str = "",
        carryover_chunk_ids: list[int] | None = None,
    ) -> RetrievalResult:
        t0 = time.perf_counter()
        plan = self.router.plan(user_message, history=history, rolling_summary=rolling_summary)
        t_route = (time.perf_counter() - t0) * 1000.0

        if not repo_id:
            raise ValueError("Select an indexed repository before asking a question.")
        repo_meta = self.store.get_repository(repo_id)
        if repo_meta is None:
            raise ValueError("The selected repository no longer exists. Refresh the repository list and try again.")
        repo_summary = str((repo_meta or {}).get("repo_summary") or "")

        if not plan.needs_retrieval:
            return RetrievalResult(
                plan=plan,
                chunks=[],
                repo_summary=repo_summary,
                timings_ms={"route_ms": round(t_route, 1)},
            )

        self.embedder.check_index(repo_meta)

        # 1. Unified hybrid search (keyword + semantic RRF) for every query
        t_emb_start = time.perf_counter()
        query_embedding = self.embedder.embed_query(plan.standalone_query)
        t_embed = (time.perf_counter() - t_emb_start) * 1000.0

        t_search_start = time.perf_counter()
        candidates = self.store.hybrid_search(
            query_embedding=query_embedding,
            query_text=plan.standalone_query,
            repo_id=repo_id,
            match_count=self.candidate_pool,
        )

        # 2. Carry over chunks cited in the previous turn so follow-ups stay grounded
        carry_set = set(carryover_chunk_ids or [])
        if carry_set:
            for item in self.store.fetch_chunks_by_ids(repo_id, list(carry_set)):
                item.setdefault("similarity", 0.45)
                candidates.append(item)
        t_search = (time.perf_counter() - t_search_start) * 1000.0

        # 3. Score every candidate, reject weak matches, then fit relevant code to the context budget.
        model_candidates = NvidiaCrossEncoderReranker.deduplicate(candidates)
        if len(model_candidates) > 1000:
            raise RuntimeError("Too many retrieval candidates for the reranking model. Reduce RETRIEVAL_CANDIDATE_POOL.")
        t_rerank_start = time.perf_counter()
        ranked = self.model_reranker.rerank(
            plan.standalone_query,
            model_candidates,
            top_k=len(model_candidates),
        )
        relevant = NvidiaCrossEncoderReranker.relevant(ranked)
        top_chunks = self.assembler.select_primary(ranked, settings.RETRIEVAL_TOP_K)
        t_rerank = (time.perf_counter() - t_rerank_start) * 1000.0

        # 4. Supporting context must independently pass query relevance as well.
        t_exp_start = time.perf_counter()
        neighbors: list[dict[str, Any]] = []
        if repo_id and top_chunks:
            matched_files = [str(c["file_path"]) for c in top_chunks if c.get("file_path")]
            matched_classes = [
                str(c["parent_class"])
                for c in top_chunks
                if c.get("node_type") == "method" and c.get("parent_class")
            ]
            dep_symbols = self._extract_dependency_symbols(top_chunks, max_primary=3)
            neighbors = self.store.fetch_context_neighbors(
                repo_id=repo_id,
                file_paths=matched_files,
                parent_classes=matched_classes,
                dependency_symbols=dep_symbols,
                max_dependency_chunks=settings.RETRIEVAL_MAX_SUPPORTING_CHUNKS
                if settings.RETRIEVAL_MAX_SUPPORTING_CHUNKS is not None else self.candidate_pool,
            )
        neighbors = NvidiaCrossEncoderReranker.deduplicate(neighbors)
        support_candidates = len(neighbors)
        if neighbors:
            neighbors = NvidiaCrossEncoderReranker.relevant(self.model_reranker.rerank(
                plan.standalone_query, neighbors, top_k=len(neighbors),
            ))

        # 5. Merge overlapping spans and enforce token budget
        assembled = self.assembler.assemble(top_chunks, neighbor_chunks=neighbors)
        t_expand = (time.perf_counter() - t_exp_start) * 1000.0

        return RetrievalResult(
            plan=plan,
            chunks=assembled,
            repo_summary=repo_summary,
            no_relevant_code=not assembled,
            counts={
                "candidates": len(model_candidates), "ranked": len(ranked),
                "relevant": len(relevant), "support_candidates": support_candidates,
                "support_relevant": len(neighbors),
                "primary": len(top_chunks),
                "supporting": sum(bool(c.get("is_context_expansion")) for c in assembled),
                "final": len(assembled),
            },
            timings_ms={
                "route_ms": round(t_route, 1),
                "embed_ms": round(t_embed, 1),
                "search_ms": round(t_search, 1),
                "rerank_ms": round(t_rerank, 1),
                "expand_ms": round(t_expand, 1),
            },
        )
