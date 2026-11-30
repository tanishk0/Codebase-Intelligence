from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from config import settings
from ingestion.chunker import CodeChunk, TreeSitterChunker, build_search_text, split_identifier_tokens
from ingestion.dependency import DependencyAnalyzer
from ingestion.embedder import Embedder
from ingestion.loader import LoadedFile
from ingestion.summarizer import RepoSummarizer, build_file_outline
from ingestion.vector_store import SupabaseVectorStore
from retrieval.chat_engine import ConversationalRAGEngine
from retrieval.query_router import QueryPlan, QueryRewriteError, QueryRouter
from retrieval.reranker import ContextAssembler, NvidiaCrossEncoderReranker, RerankerServiceError
from retrieval.retriever import CodebaseRetriever


class TestIdentifierSplittingAndChunkSymbols(unittest.TestCase):
    def test_split_identifier_tokens_handles_camel_and_snake(self) -> None:
        tokens = split_identifier_tokens("def getUserById(user_repo_id): return TreeSitterChunker")
        self.assertIn("get user by id", tokens)
        self.assertIn("user repo id", tokens)
        self.assertIn("tree sitter chunker", tokens)

    def test_chunker_extracts_symbol_names_and_splits_oversized_functions(self) -> None:
        chunker = TreeSitterChunker(max_class_lines=10, max_function_lines=6, fallback_overlap_lines=2)
        py_code = "\n".join(
            [
                "def long_worker(x: int) -> int:",
                "    step1 = x + 1",
                "    step2 = step1 + 1",
                "    step3 = step2 + 1",
                "    step4 = step3 + 1",
                "    step5 = step4 + 1",
                "    step6 = step5 + 1",
                "    return step6",
            ]
        )
        loaded = LoadedFile("src/worker.py", py_code, ".py", len(py_code))
        chunks = chunker.chunk_file(loaded)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0].symbol_name, "long_worker")
        self.assertEqual(chunks[1].symbol_name, "long_worker")
        self.assertIn("# Function: def long_worker(x: int) -> int: (continued)", chunks[1].content)

        search_txt = build_search_text(chunks[0])
        self.assertIn("long worker", search_txt)


class TestSummarizer(unittest.TestCase):
    def test_build_file_outline_and_summary_chunks(self) -> None:
        chunks = [
            CodeChunk("src/auth.py", "# File: src/auth.py\nimport jwt", 1, 1, "module_preamble"),
            CodeChunk(
                "src/auth.py",
                '# File: src/auth.py\n# Class: AuthService (Header)\nclass AuthService:\n    """Handles JWT auth."""',
                3,
                5,
                "class_header",
                parent_class="AuthService",
                symbol_name="AuthService",
            ),
            CodeChunk(
                "src/auth.py",
                "# File: src/auth.py\n# Class: AuthService\ndef verify_token(self, token: str): return True",
                7,
                8,
                "method",
                parent_class="AuthService",
                symbol_name="verify_token",
            ),
        ]
        outline = build_file_outline("src/auth.py", chunks)
        self.assertIn("AuthService", outline)
        self.assertIn("verify_token", outline)

        summarizer = RepoSummarizer()
        summary_chunks = summarizer.build_file_summary_chunks(chunks, use_llm=False)
        self.assertEqual(len(summary_chunks), 1)
        self.assertEqual(summary_chunks[0].node_type, "file_summary")
        self.assertEqual(summary_chunks[0].symbol_name, "auth.py")

        repo_summary = summarizer.build_repo_summary("https://github.com/org/repo", summary_chunks, use_llm=False)
        self.assertIn("src/auth.py", repo_summary)


class TestQueryRouter(unittest.TestCase):
    def test_extracts_hints_for_unified_hybrid_search(self) -> None:
        router = QueryRouter()

        p_sym = router.plan("where is `RepoCloner` defined?")
        self.assertTrue(p_sym.needs_retrieval)
        self.assertEqual(p_sym.target_symbol, "RepoCloner")

        p_file = router.plan("how does chunker.py handle decorators?")
        self.assertTrue(p_file.needs_retrieval)
        self.assertEqual(p_file.target_file, "chunker.py")

        p_meta = router.plan("summarize that in bullet points", history=[{"role": "assistant", "content": "..."}])
        self.assertFalse(p_meta.needs_retrieval)

    def test_greetings_and_chitchat_skip_retrieval(self) -> None:
        router = QueryRouter()
        for phrase in ("hi", "hello!", "hey", "good morning", "thanks", "thank you!", "ok got it", "who are you"):
            plan = router.plan(phrase)
            self.assertFalse(plan.needs_retrieval, f"Expected {phrase} to skip retrieval")

        # But a greeting combined with a file or question must retrieve
        code_plan = router.plan("hi what is chunker.py")
        self.assertTrue(code_plan.needs_retrieval)
        self.assertEqual(code_plan.target_file, "chunker.py")

    def test_condenses_followup_with_llm(self) -> None:
        mock_llm = MagicMock()
        mock_llm.complete_json.return_value = {
            "needs_retrieval": True,
            "standalone_query": "Why does `TreeSitterChunker.chunk_python` mark the class span as covered?",
        }
        router = QueryRouter(llm_client=mock_llm)
        history = [
            {"role": "user", "content": "How does TreeSitterChunker.chunk_python split large classes?"},
            {"role": "assistant", "content": "It emits a class_header and marks all class lines in covered_lines."},
        ]
        plan = router.plan("why does it do that?", history=history)
        self.assertTrue(plan.needs_retrieval)
        self.assertIn("TreeSitterChunker", plan.standalone_query)

    def test_followup_rewrite_failure_is_reported(self) -> None:
        mock_llm = MagicMock()
        mock_llm.complete_json.side_effect = RuntimeError("service unavailable")

        with self.assertRaisesRegex(QueryRewriteError, "AI service is unavailable"):
            QueryRouter(llm_client=mock_llm).plan(
                "why does it do that?",
                history=[{"role": "assistant", "content": "It chunks large classes."}],
            )


class TestRerankerAndContextAssembler(unittest.TestCase):
    def test_cross_encoder_uses_model_scores_for_final_order(self) -> None:
        client = MagicMock()
        client.__enter__.return_value.post.return_value.status_code = 200
        client.__enter__.return_value.post.return_value.json.return_value = {
            "rankings": [
                {"index": 1, "logit": 2.0},
                {"index": 0, "logit": 0.5},
            ]
        }
        with patch("retrieval.reranker.httpx.Client", return_value=client):
            ranked = NvidiaCrossEncoderReranker(api_key="key").rerank(
                "where is the handler?",
                [
                    {"id": 1, "file_path": "a.py", "content": "def unrelated(): pass"},
                    {"id": 2, "file_path": "b.py", "content": "def handler(): pass"},
                ],
                top_k=1,
            )
        self.assertEqual(ranked[0]["id"], 2)
        self.assertEqual(ranked[0]["model_rerank_score"], 2.0)

    def test_cross_encoder_failure_does_not_fall_back_to_heuristics(self) -> None:
        client = MagicMock()
        client.__enter__.return_value.post.return_value.status_code = 503
        with patch("retrieval.reranker.httpx.Client", return_value=client):
            with self.assertRaises(RerankerServiceError):
                NvidiaCrossEncoderReranker(api_key="key").rerank(
                    "query", [{"id": 1, "content": "code"}], top_k=1
                )

    def test_cross_encoder_retries_429_before_succeeding(self) -> None:
        resp_429 = MagicMock(status_code=429, headers={"Retry-After": "1"})
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {"rankings": [{"index": 0, "logit": 1.5}]}
        client = MagicMock()
        client.__enter__.return_value.post.side_effect = [resp_429, resp_200]
        sleeps: list[float] = []
        with patch("retrieval.reranker.httpx.Client", return_value=client):
            ranked = NvidiaCrossEncoderReranker(api_key="key", sleep=sleeps.append).rerank(
                "query", [{"id": 1, "content": "code"}], top_k=1
            )
        self.assertEqual(ranked[0]["id"], 1)
        self.assertEqual(sleeps, [1.0])

    def test_context_assembler_merges_overlapping_chunks_and_attaches_headers(self) -> None:
        assembler = ContextAssembler(token_budget=2000)
        primary = [
            {
                "id": 10,
                "file_path": "README.md",
                "start_line": 1,
                "end_line": 4,
                "node_type": "text",
                "content": "# File: README.md\nline 1\nline 2\nline 3\nline 4",
                "rerank_score": 0.8,
            },
            {
                "id": 11,
                "file_path": "README.md",
                "start_line": 3,
                "end_line": 6,
                "node_type": "text",
                "content": "# File: README.md\nline 3\nline 4\nline 5\nline 6",
                "rerank_score": 0.75,
            },
        ]
        neighbors = [
            {
                "id": 99,
                "file_path": "src/service.py",
                "start_line": 1,
                "end_line": 5,
                "node_type": "class_header",
                "parent_class": "Service",
                "content": "# File: src/service.py\nclass Service:",
            }
        ]
        assembled = assembler.assemble(primary, neighbor_chunks=neighbors)
        readme_chunks = [c for c in assembled if c["file_path"] == "README.md"]
        self.assertEqual(len(readme_chunks), 1)
        self.assertEqual(readme_chunks[0]["start_line"], 1)
        self.assertEqual(readme_chunks[0]["end_line"], 6)
        self.assertEqual(readme_chunks[0]["content"].count("line 3"), 1)

    def test_context_assembler_does_not_merge_adjacent_symbols(self) -> None:
        chunks = [
            {
                "file_path": "src/service.py", "start_line": 1, "end_line": 3,
                "node_type": "method", "parent_class": "Service", "symbol_name": "first",
                "content": "# File: src/service.py\n# Class: Service\ndef first(self):\n    pass",
                "rerank_score": 0.9,
            },
            {
                "file_path": "src/service.py", "start_line": 5, "end_line": 6,
                "node_type": "function", "parent_class": "", "symbol_name": "second",
                "content": "# File: src/service.py\ndef second():\n    pass",
                "rerank_score": 0.8,
            },
        ]
        self.assertEqual(len(ContextAssembler.merge_adjacent_chunks(chunks)), 2)

    def test_context_assembler_enforces_budget_for_first_chunk(self) -> None:
        assembler = ContextAssembler(token_budget=2)
        chunks = [{"file_path": "src/large.py", "content": "x" * 20, "rerank_score": 1.0}]
        self.assertEqual(assembler.assemble(chunks), [])

    @staticmethod
    def hit(index, path=None, kind="method", start=10, end=12):
        return {"id": index, "file_path": path or f"f{index}.py", "start_line": start,
                "end_line": end, "node_type": kind, "parent_class": f"C{index}",
                "symbol_name": f"run{index}", "content": "def run(self): pass", "rerank_score": 1 - index / 100}

    def test_final_context_caps_primary_and_supporting_chunks(self):
        primary = [self.hit(i) for i in range(8)]
        headers = [{**self.hit(100 + i, f"f{i}.py", "class_header", 1, 3),
                    "parent_class": f"C{i}", "rerank_score": 1.0} for i in range(8)]
        preambles = [self.hit(200 + i, f"f{i}.py", "module_preamble", 4, 5) for i in range(8)]
        dependencies = [{**self.hit(300 + i, f"dep{i}.py", "function"),
                         "is_dependency_neighbor": True} for i in range(4)]
        with patch.object(settings, "RETRIEVAL_TOP_K", 4), \
             patch.object(settings, "RETRIEVAL_MAX_CONTEXT_CHUNKS", 6), \
             patch.object(settings, "RETRIEVAL_MAX_SUPPORTING_CHUNKS", 2):
            result = ContextAssembler().assemble(primary, headers + preambles + dependencies)
        self.assertEqual(len(result), 6)
        self.assertEqual(sum(bool(c.get("is_context_expansion")) for c in result), 2)
        self.assertFalse(any(c["file_path"] in {f"f{i}.py" for i in range(4, 8)} for c in result))

    def test_primary_selection_enforces_per_file_limit_without_losing_other_files(self):
        ranked = [self.hit(i, "shared.py", start=i * 10, end=i * 10 + 2) for i in range(5)]
        ranked.append(self.hit(9, "other.py"))
        with patch.object(settings, "RETRIEVAL_MAX_CHUNKS_PER_FILE", 3):
            result = ContextAssembler().select_primary(ranked, top_k=4)
        self.assertEqual([c["id"] for c in result], [0, 1, 2, 9])

    def test_headers_for_discarded_primary_chunks_are_not_attached(self):
        primary = [self.hit(1), {**self.hit(2), "content": "x" * 1000}]
        neighbors = [{**self.hit(10, "f2.py", "class_header", 1, 3), "parent_class": "C2"}]
        result = ContextAssembler(token_budget=100).assemble(primary, neighbors)
        self.assertEqual([c["id"] for c in result], [1])

    def test_supporting_context_respects_file_cap_and_existing_spans(self):
        primary = [self.hit(i, "shared.py", start=i * 10 + 10, end=i * 10 + 12) for i in range(3)]
        neighbors = [{**self.hit(99, "shared.py", "class_header", 1, 3), "parent_class": "C0"}]
        with patch.object(settings, "RETRIEVAL_MAX_CHUNKS_PER_FILE", 3):
            self.assertEqual(len(ContextAssembler().assemble(primary, neighbors)), 3)
        whole_class = self.hit(1, "shared.py", "class", 1, 50)
        dependency = {**self.hit(2, "shared.py", "method", 10, 12), "is_dependency_neighbor": True}
        self.assertEqual(ContextAssembler().assemble([whole_class], [dependency]), [whole_class])

    def test_expansion_uses_selected_hits_and_reports_stage_counts(self):
        store, embedder, router, reranker = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        store.get_repository.return_value = {"repo_summary": "test"}
        candidates = [self.hit(i) for i in range(8)]
        store.hybrid_search.return_value = candidates
        store.fetch_context_neighbors.return_value = []
        router.plan.return_value = QueryPlan("question", "question")
        reranker.rerank.side_effect = lambda query, chunks, top_k: chunks[:top_k]
        result = CodebaseRetriever(store, embedder=embedder, router=router, model_reranker=reranker).retrieve("question", "repo")
        self.assertEqual(result.counts["final"], 8)
        self.assertEqual(result.counts["candidates"], 8)
        self.assertEqual(result.counts["relevant"], 8)
        self.assertEqual(result.counts["primary"], 8)
        self.assertEqual(set(store.fetch_context_neighbors.call_args.kwargs["file_paths"]),
                         {c["file_path"] for c in result.chunks})

    def test_old_index_is_rejected_before_embedding_or_search(self):
        store, router, reranker = MagicMock(), MagicMock(), MagicMock()
        store.get_repository.return_value = {"embed_model": "nvidia/old-model", "embedding_dim": 1024}
        router.plan.return_value = QueryPlan("question", "question")
        embedder = Embedder(provider="voyage", api_key="test-key", requests_per_minute=0)
        with patch.object(embedder, "embed_query") as embed_query:
            with self.assertRaisesRegex(ValueError, "Reindex"):
                CodebaseRetriever(store, embedder=embedder, router=router,
                                  model_reranker=reranker).retrieve("question", "repo")
        embed_query.assert_not_called()
        store.hybrid_search.assert_not_called()

    def test_relevance_rejects_weak_hits_without_filling_a_quota(self):
        hits = [{**self.hit(1), "rerank_score": 4.0},
                {**self.hit(2), "rerank_score": -3.0},
                {**self.hit(3), "rerank_score": -5.0}]
        self.assertEqual([c["id"] for c in ContextAssembler().assemble(hits)], [1])
        self.assertEqual(ContextAssembler().assemble(hits[1:]), [])

    def test_many_relevant_hits_from_one_file_are_retained(self):
        hits = [self.hit(i, "shared.py", start=i * 10, end=i * 10 + 2) for i in range(12)]
        self.assertEqual(len(ContextAssembler().assemble(hits)), 12)

    def test_unscored_or_weak_support_is_not_automatically_added(self):
        hit = self.hit(1)
        support = [{**self.hit(2, "f1.py", "class_header", 1, 3),
                    "parent_class": "C1", "rerank_score": -5.0},
                   {"file_path": "f1.py", "node_type": "module_preamble", "content": "import os"}]
        self.assertEqual(ContextAssembler().assemble([hit], support), [hit])

    def test_probability_scores_are_not_treated_as_logits(self):
        client = MagicMock()
        client.__enter__.return_value.post.return_value.status_code = 200
        client.__enter__.return_value.post.return_value.json.return_value = {"rankings": [
            {"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.1},
        ]}
        with patch("retrieval.reranker.httpx.Client", return_value=client):
            ranked = NvidiaCrossEncoderReranker(api_key="key").rerank("question", [self.hit(1), self.hit(2)])
        self.assertEqual([c["id"] for c in NvidiaCrossEncoderReranker.relevant(ranked)], [1])
        self.assertEqual(ranked[1]["rerank_relevance"], 0.1)

    def test_support_is_scored_against_the_query_before_assembly(self):
        store, embedder, router, reranker = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        store.get_repository.return_value = {"repo_summary": "test"}
        store.hybrid_search.return_value = [self.hit(1)]
        store.fetch_context_neighbors.return_value = [
            {**self.hit(2, "f1.py", "class_header", 1, 3), "parent_class": "C1"}
        ]
        router.plan.return_value = QueryPlan("question", "question")
        reranker.rerank.side_effect = [[self.hit(1)], [{**store.fetch_context_neighbors.return_value[0], "rerank_score": -5.0}]]
        result = CodebaseRetriever(store, embedder=embedder, router=router, model_reranker=reranker).retrieve("question", "repo")
        self.assertEqual(reranker.rerank.call_count, 2)
        self.assertEqual(reranker.rerank.call_args.args[0], "question")
        self.assertEqual([c["id"] for c in result.chunks], [1])
        self.assertEqual(result.counts["support_candidates"], 1)
        self.assertEqual(result.counts["support_relevant"], 0)


class TestConversationalRAGFlow(unittest.TestCase):
    def test_multi_turn_rag_carries_over_previous_chunks_and_rewrites_followup(self) -> None:
        mock_store = MagicMock()
        mock_store.get_repository.return_value = {
            "id": "repo-1",
            "active_run_id": "run-1",
            "repo_summary": "Codebase Copilot backend.",
        }
        mock_store.hybrid_search.return_value = [
            {
                "id": 42,
                "file_path": "ingestion/chunker.py",
                "start_line": 150,
                "end_line": 192,
                "node_type": "method",
                "parent_class": "TreeSitterChunker",
                "symbol_name": "chunk_python",
                "content": "# File: ingestion/chunker.py\ndef chunk_python(self, file): ...",
                "similarity": 0.82,
                "rrf_score": 0.03,
            }
        ]
        mock_store.fetch_chunks_by_ids.return_value = [
            {
                "id": 41,
                "file_path": "ingestion/chunker.py",
                "start_line": 42,
                "end_line": 50,
                "node_type": "class_header",
                "parent_class": "TreeSitterChunker",
                "symbol_name": "TreeSitterChunker",
                "content": "# File: ingestion/chunker.py\nclass TreeSitterChunker:",
            }
        ]
        mock_store.fetch_context_neighbors.return_value = []

        mock_embedder = MagicMock()
        mock_embedder.embed_query.return_value = [0.1, 0.2]

        mock_llm = MagicMock()
        mock_llm.complete_json.return_value = {
            "needs_retrieval": True,
            "standalone_query": "How does TreeSitterChunker.chunk_python handle decorated classes?",
        }
        mock_llm.complete.return_value = (
            "It unwraps `decorated_definition` in `[ingestion/chunker.py:L150-L192]`."
        )
        mock_model_reranker = MagicMock()
        mock_model_reranker.rerank.side_effect = lambda _query, chunks, top_k: [{**c, "rerank_score": 2.0} for c in chunks[:top_k]]

        retriever = CodebaseRetriever(
            vector_store=mock_store,
            embedder=mock_embedder,
            llm_client=mock_llm,
            model_reranker=mock_model_reranker,
        )
        engine = ConversationalRAGEngine(retriever=retriever, llm_client=mock_llm, vector_store=mock_store)

        history = [
            {"role": "user", "content": "Tell me about TreeSitterChunker"},
            {"role": "assistant", "content": "It chunks ASTs.", "cited_chunk_ids": [41]},
        ]
        turn = engine.ask("how does it handle decorated classes?", repo_id="repo-1", history=history)

        self.assertIn("ingestion/chunker.py:L150-L192", turn.answer)
        self.assertIn(42, turn.cited_chunk_ids)
        self.assertIn("total_ms", turn.timings_ms)
        self.assertIn("generate_ms", turn.timings_ms)
        mock_store.fetch_chunks_by_ids.assert_called_once_with("repo-1", [41])

    def test_rolling_summary_evicts_oldest_pair_only_when_window_overflows(self) -> None:
        mock_store = MagicMock()
        mock_llm = MagicMock()
        mock_llm.complete.return_value = "Updated summary."
        engine = ConversationalRAGEngine(
            retriever=MagicMock(),
            llm_client=mock_llm,
            vector_store=mock_store,
            max_recent_messages=4,
        )
        fake_retrieval = MagicMock()
        fake_retrieval.plan.standalone_query = "q"
        fake_retrieval.cited_chunk_ids = []

        # Window of 2 (< max_recent_messages=4) -> must NOT summarize yet
        engine._persist_turn(
            conversation_id="conv-1",
            conv={"id": "conv-1", "title": "Chat", "rolling_summary": ""},
            user_message="u2",
            answer="a2",
            retrieval=fake_retrieval,
            active_history=[
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
            ],
            recent_window=[
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
            ],
            rolling_summary="",
        )
        mock_llm.complete.assert_not_called()

        # Window of 4 (== max_recent_messages=4) -> evicts u1/a1 and summarizes exactly once
        window_4 = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        engine._persist_turn(
            conversation_id="conv-1",
            conv={"id": "conv-1", "title": "Chat", "rolling_summary": ""},
            user_message="u3",
            answer="a3",
            retrieval=fake_retrieval,
            active_history=window_4,
            recent_window=window_4,
            rolling_summary="",
        )
        mock_llm.complete.assert_called_once()
        summary_prompt = mock_llm.complete.call_args.args[0][1]["content"]
        self.assertIn("u1", summary_prompt)
        self.assertIn("a1", summary_prompt)
        self.assertNotIn("u2", summary_prompt)

    def test_ask_stream_yields_meta_tokens_and_done_payload(self) -> None:
        mock_store = MagicMock()
        mock_store.get_repository.return_value = {"id": "repo-1", "active_run_id": "run-1", "repo_summary": "Summary"}
        mock_store.hybrid_search.return_value = [
            {
                "id": 7,
                "file_path": "main.py",
                "start_line": 1,
                "end_line": 10,
                "node_type": "function",
                "symbol_name": "app",
                "content": "# File: main.py\ndef app(): pass",
                "similarity": 0.9,
                "rrf_score": 0.04,
            }
        ]
        mock_store.fetch_context_neighbors.return_value = []
        mock_embedder = MagicMock()
        mock_embedder.embed_query.return_value = [0.1, 0.2]
        mock_llm = MagicMock()
        mock_llm.stream.return_value = iter(["See ", "`[main.py:L1-L10]`."])
        mock_reranker = MagicMock()
        mock_reranker.rerank.side_effect = lambda _q, chunks, top_k: [{**c, "rerank_score": 2.0} for c in chunks[:top_k]]

        retriever = CodebaseRetriever(
            vector_store=mock_store,
            embedder=mock_embedder,
            llm_client=mock_llm,
            model_reranker=mock_reranker,
        )
        engine = ConversationalRAGEngine(retriever=retriever, llm_client=mock_llm, vector_store=mock_store)

        events = list(engine.ask_stream("where is app defined?", repo_id="repo-1"))
        event_types = [e["type"] for e in events]
        self.assertEqual(event_types, ["metadata", "token", "token", "done"])
        done_event = events[-1]
        self.assertEqual(done_event["answer"], "See `[main.py:L1-L10]`.")
        self.assertEqual(done_event["cited_chunk_ids"], [7])
        self.assertIn("total_ms", done_event["timings_ms"])


class TestDependencyAnalyzer(unittest.TestCase):
    def test_python_import_alias_resolves_to_exported_symbol(self) -> None:
        files = [
            LoadedFile("pkg/lib.py", "def actual():\n    pass\n", ".py", 20),
            LoadedFile(
                "pkg/main.py",
                "from .lib import actual as alias\n\ndef caller():\n    alias()\n",
                ".py",
                60,
            ),
        ]
        chunks = TreeSitterChunker().chunk_all(files)
        DependencyAnalyzer().analyze(chunks, files=files)

        caller = next(c for c in chunks if c.symbol_name == "caller")
        target = next(c for c in chunks if c.symbol_name == "actual")
        self.assertEqual(caller.calls, ["actual"])
        self.assertEqual(target.called_by, ["caller"])

    def test_python_imports_inheritance_and_call_graph_disambiguation(self) -> None:
        chunker = TreeSitterChunker(max_class_lines=5)
        analyzer = DependencyAnalyzer()

        files = [
            LoadedFile(
                "backend/core/base.py",
                "\n".join(
                    [
                        "class BaseService:",
                        "    def audit_log(self, msg: str) -> None:",
                        "        pass",
                        "",
                        "    def ping(self) -> str:",
                        "        return 'ok'",
                    ]
                ),
                ".py",
                120,
            ),
            LoadedFile(
                "backend/utils/crypto.py",
                "\n".join(
                    [
                        "def verify_signature(payload: str) -> bool:",
                        "    return len(payload) > 0",
                        "",
                        "def common_helper() -> int:",
                        "    return 1",
                    ]
                ),
                ".py",
                110,
            ),
            LoadedFile(
                "backend/other/ambiguous.py",
                "\n".join(
                    [
                        "def common_helper() -> int:",
                        "    return 2",
                        "",
                        "def unique_repo_func() -> str:",
                        "    return 'unique'",
                    ]
                ),
                ".py",
                110,
            ),
            LoadedFile(
                "backend/services/auth.py",
                "\n".join(
                    [
                        "from core.base import BaseService",
                        "from ..utils.crypto import verify_signature",
                        "",
                        "class AuthService(BaseService):",
                        "    def login(self, token: str) -> bool:",
                        "        self.audit_log(token)",
                        "        ok = verify_signature(token)",
                        "        unique_repo_func()",
                        "        common_helper()",
                        "        return ok",
                    ]
                ),
                ".py",
                260,
            ),
        ]

        chunks = chunker.chunk_all(files)
        analyzer.analyze(chunks, files=files)
        # Re-running analyze() must be idempotent
        analyzer.analyze(chunks, files=files)

        by_sym = {(c.file_path, c.node_type, c.symbol_name): c for c in chunks}
        login_chunk = by_sym[("backend/services/auth.py", "method", "login")]
        verify_chunk = by_sym[("backend/utils/crypto.py", "function", "verify_signature")]
        audit_chunk = by_sym[("backend/core/base.py", "method", "audit_log")]

        # 1. File-level imports & reverse imported_by
        self.assertEqual(
            login_chunk.imports,
            ["backend/core/base.py", "backend/utils/crypto.py"],
        )
        self.assertIn("backend/services/auth.py", verify_chunk.imported_by)
        self.assertIn("backend/services/auth.py", audit_chunk.imported_by)

        # 2. Class inheritance
        self.assertEqual(login_chunk.inherits_from, ["BaseService"])

        # 3. Call graph disambiguation:
        # - `audit_log` resolved via inherited method on BaseService
        # - `verify_signature` resolved via imported file `backend/utils/crypto.py`
        # - Unimported names are not guessed from repository-wide definitions
        # - Importing one symbol does not import unrelated names from that module
        self.assertEqual(
            login_chunk.calls,
            ["audit_log", "verify_signature"],
        )
        self.assertIn("AuthService.login", verify_chunk.called_by)
        self.assertIn("AuthService.login", audit_chunk.called_by)

        ambiguous_other = by_sym[("backend/other/ambiguous.py", "function", "common_helper")]
        self.assertEqual(ambiguous_other.called_by, [])

        # 4. Injected headers on chunk.content
        self.assertIn("# Inherits from: BaseService", login_chunk.content)
        self.assertIn("# Calls: audit_log, verify_signature", login_chunk.content)
        self.assertIn("# Called by: AuthService.login", verify_chunk.content)

    def test_typescript_alias_and_barrel_resolution(self) -> None:
        chunker = TreeSitterChunker(max_class_lines=5)
        analyzer = DependencyAnalyzer()

        files = [
            LoadedFile(
                "src/api/index.ts",
                "export function fetchJson(url: string) {\n    return url;\n}\n",
                ".ts",
                60,
            ),
            LoadedFile(
                "src/services/user.ts",
                "\n".join(
                    [
                        "import { fetchJson } from '@/api';",
                        "",
                        "export class UserService extends BaseClient {",
                        "    loadUser(id: string) {",
                        "        return fetchJson(id);",
                        "    }",
                        "    reset() {",
                        "        return null;",
                        "    }",
                        "}",
                    ]
                ),
                ".ts",
                200,
            ),
        ]

        chunks = chunker.chunk_all(files)
        analyzer.analyze(chunks, files=files)

        load_user = next(c for c in chunks if c.symbol_name == "loadUser")
        fetch_json = next(c for c in chunks if c.symbol_name == "fetchJson")

        self.assertEqual(load_user.imports, ["src/api/index.ts"])
        self.assertEqual(fetch_json.imported_by, ["src/services/user.ts"])
        self.assertEqual(load_user.inherits_from, ["BaseClient"])
        self.assertEqual(load_user.calls, ["fetchJson"])
        self.assertEqual(fetch_json.called_by, ["UserService.loadUser"])

    def test_typescript_named_import_alias_preserves_call_edges(self):
        files = [LoadedFile("a.ts", "export function target() { return 1; }", ".ts", 40),
                 LoadedFile("b.ts", 'import { target as renamed } from "./a";\nexport function caller() { return renamed(); }', ".ts", 90)]
        chunks = TreeSitterChunker().chunk_all(files)
        DependencyAnalyzer().analyze(chunks, files=files)
        self.assertEqual(next(c for c in chunks if c.symbol_name == "caller").calls, ["target"])
        self.assertEqual(next(c for c in chunks if c.symbol_name == "target").called_by, ["caller"])

    def test_unimported_definition_does_not_capture_a_builtin_call(self):
        files = [LoadedFile("a.py", "def abs(x): return x + 1", ".py", 25),
                 LoadedFile("b.py", "def caller(x): return abs(x)", ".py", 29)]
        chunks = TreeSitterChunker().chunk_all(files)
        DependencyAnalyzer().analyze(chunks, files=files)
        self.assertEqual(next(c for c in chunks if c.symbol_name == "caller").calls, [])
        self.assertEqual(next(c for c in chunks if c.symbol_name == "abs").called_by, [])

    def test_top_level_callers_are_included_in_context_expansion(self):
        self.assertEqual(CodebaseRetriever._extract_dependency_symbols([
            {"symbol_name": "target", "node_type": "function", "called_by": ["caller"]}
        ]), ["caller"])

    def test_one_hop_dependency_expansion_capped_at_four(self) -> None:
        primary_chunks = [
            {
                "id": 1,
                "file_path": "backend/services/auth.py",
                "start_line": 10,
                "end_line": 20,
                "node_type": "method",
                "parent_class": "AuthService",
                "symbol_name": "login",
                "calls": ["verify_signature", "decode_jwt"],
                "called_by": [
                    "Router.post_login", "Router.post_logout", "Router.post_refresh",
                    "Router.post_revoke", "Router.post_status",
                ],
                "inherits_from": ["BaseService"],
                "content": "# File: backend/services/auth.py\ndef login(self, token): ...",
                "rerank_score": 0.92,
            }
        ]
        dep_symbols = CodebaseRetriever._extract_dependency_symbols(primary_chunks, max_primary=3)
        self.assertEqual(
            dep_symbols[:5],
            ["Router.post_login", "Router.post_logout", "Router.post_refresh", "Router.post_revoke", "Router.post_status"],
        )

        # Verify SupabaseVectorStore.fetch_context_neighbors caps 1-hop dependency chunks at 4
        mock_client = MagicMock()
        repo_table = MagicMock()
        chunks_table = MagicMock()
        mock_client.table.side_effect = lambda name: repo_table if name == "repositories" else chunks_table
        repo_table.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": "repo-1", "active_run_id": "run-1"}
        ]

        # First query: module_preamble / class_header; Second query: dependency symbols
        preamble_exec = MagicMock()
        preamble_exec.data = []
        dep_exec = MagicMock()
        dep_exec.data = [
            {
                "id": 100 + i,
                "file_path": f"backend/utils/dep_{i}.py",
                "start_line": 1,
                "end_line": 5,
                "node_type": "function",
                "parent_class": "Router",
                "symbol_name": sym,
                "content": f"def {sym}(): pass",
            }
            for i, sym in enumerate(["post_login", "post_logout", "post_refresh", "post_revoke", "post_status"])
        ]
        (
            chunks_table.select.return_value.eq.return_value.eq.return_value.in_.return_value.in_.return_value.execute
        ).side_effect = [preamble_exec, dep_exec]

        store = SupabaseVectorStore(client=mock_client)
        neighbors = store.fetch_context_neighbors(
            repo_id="repo-1",
            file_paths=["backend/services/auth.py"],
            parent_classes=["AuthService"],
            dependency_symbols=dep_symbols,
            max_dependency_chunks=4,
        )
        dep_neighbors = [n for n in neighbors if n.get("is_dependency_neighbor")]
        self.assertEqual(len(dep_neighbors), 4)
        self.assertEqual(
            [n["symbol_name"] for n in dep_neighbors],
            ["post_login", "post_logout", "post_refresh", "post_revoke"],
        )


if __name__ == "__main__":
    unittest.main()

