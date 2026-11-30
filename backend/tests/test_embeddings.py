from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, call, patch

import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from ingestion.chunker import CodeChunk
from config import Settings
from ingestion.embedder import EmbeddedChunk, EmbeddingError, Embedder, RateLimiter, parse_retry_after
from ingestion.loader import LoadedFile
from ingestion.vector_store import SupabaseVectorStore


def make_response(status: int, data: list | None = None, headers: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = headers or {}
    resp.text = "error body"
    resp.json.return_value = {"data": data or []}
    return resp


def make_embedder(**overrides) -> tuple[Embedder, list[float]]:
    """Embedder with no real sleeping and no rate limiting; returns it plus a list recording sleeps."""
    sleeps: list[float] = []
    kwargs = dict(
        provider="voyage",
        api_key="voyage-test-key",
        base_url="https://api.voyageai.com/v1",
        model="test-model",
        dimensions=2,
        batch_size=2,
        requests_per_minute=0,
        max_retries=3,
        sleep=sleeps.append,
    )
    kwargs.update(overrides)
    return Embedder(**kwargs), sleeps


class TestEmbedder(unittest.TestCase):
    @patch("ingestion.embedder.httpx.Client")
    def test_huggingface_uses_vectors_task_prefixes_and_normalized_shortening(self, mock_client_cls):
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = make_response(200)
        client.post.return_value.json.return_value = [[3.0, 4.0, 12.0]]
        embedder, _ = make_embedder(provider="huggingface", model="nvidia/Nemotron-3-Embed-1B-BF16",
                                  base_url="https://router.huggingface.co/hf-inference/models")
        for kind in ("passage", "query"):
            self.assertEqual(embedder.embed_texts(["code"], input_type=kind), [[0.6, 0.8]])
            self.assertEqual(client.post.call_args.kwargs["json"], {
                "inputs": [f"{kind}: code"], "normalize": True, "truncate": False,
            })
            self.assertEqual(client.post.call_args.args[0],
                             "https://router.huggingface.co/hf-inference/models/nvidia/Nemotron-3-Embed-1B-BF16/pipeline/feature-extraction")

    @patch("ingestion.embedder.httpx.Client")
    def test_huggingface_rejects_similarity_scores_and_malformed_vectors(self, mock_client_cls):
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = make_response(200)
        for response in ([0.9], [[1.0]], [[[1.0, 2.0]]], [[0, 0]], [[float('nan'), 1]], [], {"error": "failed"}):
            with self.subTest(response=response):
                client.post.return_value.json.return_value = response
                embedder, _ = make_embedder(provider="huggingface")
                with self.assertRaises(EmbeddingError):
                    embedder.embed_query("query")

    @patch("ingestion.embedder.httpx.Client")
    def test_nvidia_uses_its_own_passage_and_query_payloads(self, mock_client_cls):
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = make_response(200, [{"index": 0, "embedding": [0.9, 0.8]}])
        embedder, _ = make_embedder(provider="nvidia", base_url="https://integrate.api.nvidia.com/v1")
        for kind in ("passage", "query"):
            self.assertEqual(embedder.embed_texts(["code"], input_type=kind), [[0.9, 0.8]])
            self.assertEqual(client.post.call_args.kwargs["json"], {
                "input": ["code"], "model": "test-model", "input_type": kind,
                "dimensions": 2, "encoding_format": "float", "truncate": "NONE",
            })
            self.assertEqual(client.post.call_args.args[0], "https://integrate.api.nvidia.com/v1/embeddings")

    def test_provider_selects_credentials_model_and_shared_budget(self):
        for provider in ("nvidia", "voyage", "huggingface"):
            config = Settings(_env_file=None, EMBEDDING_PROVIDER=provider,
                              NVIDIA_API_KEY="nvidia-key", VOYAGE_API_KEY="voyage-key", HF_TOKEN="huggingface-key")
            with self.subTest(provider=provider), patch("ingestion.embedder.settings", config), \
                    patch("ingestion.embedder.shared_rate_limiter") as limiter:
                embedder = Embedder()
                self.assertEqual(embedder.provider, provider)
                self.assertEqual(embedder.api_key, config.embedding_api_key)
                self.assertEqual(embedder.model, config.embedding_model)
                self.assertEqual(limiter.call_args.args[0], "nvidia_nim" if provider == "nvidia" else provider)
                self.assertEqual(limiter.call_args.kwargs["api_key"], f"{provider}-key")
                self.assertEqual(limiter.call_args.args[1], getattr(config, f"{provider.upper()}_REQUESTS_PER_MINUTE"))

    def test_missing_selected_key_does_not_use_the_other_provider(self):
        for provider in ("nvidia", "voyage"):
            config = Settings(_env_file=None, NVIDIA_API_KEY="", VOYAGE_API_KEY="")
            setattr(config, "VOYAGE_API_KEY" if provider == "nvidia" else "NVIDIA_API_KEY", "other-key")
            with self.subTest(provider=provider), patch("ingestion.embedder.settings", config):
                with self.assertRaisesRegex(ValueError, f"{provider.upper()}_API_KEY is missing"):
                    Embedder(provider=provider)

    def test_invalid_provider_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "EMBEDDING_PROVIDER"):
            Embedder(provider="typo")

    def test_huggingface_requires_its_token(self):
        config = Settings(_env_file=None, HF_TOKEN="", NVIDIA_API_KEY="other-key", VOYAGE_API_KEY="other-key")
        with patch("ingestion.embedder.settings", config):
            with self.assertRaisesRegex(ValueError, "HF_TOKEN is missing"):
                Embedder(provider="huggingface")

    @patch("ingestion.embedder.httpx.Client")
    def test_embed_chunks_batches_and_preserves_order(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.side_effect = [
            make_response(200, [{"index": 1, "embedding": [0.2, 0.2]}, {"index": 0, "embedding": [0.1, 0.1]}]),
            make_response(200, [{"index": 0, "embedding": [0.3, 0.3]}]),
        ]
        embedder, _ = make_embedder()
        chunks = [CodeChunk(f"{n}.py", f"def {n}(): pass", 1, 1, "function") for n in "abc"]

        embedded = embedder.embed_chunks(chunks)

        self.assertEqual([e.embedding for e in embedded], [[0.1, 0.1], [0.2, 0.2], [0.3, 0.3]])
        self.assertEqual([e.chunk.file_path for e in embedded], ["a.py", "b.py", "c.py"])
        payload = client.post.call_args_list[0].kwargs["json"]
        self.assertEqual(payload["input_type"], "document")
        self.assertEqual(payload["output_dimension"], 2)
        self.assertEqual(payload["output_dtype"], "float")
        self.assertFalse(payload["truncation"])
        self.assertNotIn("truncate", payload)
        self.assertNotIn("dimensions", payload)
        self.assertEqual(client.post.call_args.args[0], "https://api.voyageai.com/v1/embeddings")

    def test_index_must_use_the_same_model_and_dimensions(self):
        embedder, _ = make_embedder()
        embedder.check_index({"embed_model": "test-model", "embedding_dim": 2})
        for metadata in ({}, {"embed_model": "nvidia/old-model", "embedding_dim": 2},
                         {"embed_model": "test-model", "embedding_dim": 1024}):
            with self.subTest(metadata=metadata), self.assertRaisesRegex(ValueError, "Reindex"):
                embedder.check_index(metadata)

    @patch("ingestion.embedder.settings")
    def test_default_configuration_uses_voyage_credentials_and_separate_limiter(self, settings):
        settings.EMBEDDING_PROVIDER = "voyage"
        settings.VOYAGE_API_KEY = "voyage-key"
        settings.VOYAGE_BASE_URL = "https://api.voyageai.com/v1"
        settings.VOYAGE_EMBED_MODEL = "voyage-code-4"
        settings.VOYAGE_REQUESTS_PER_MINUTE = 3
        settings.EMBEDDING_DIMENSIONS = 1024
        with patch("ingestion.embedder.shared_rate_limiter") as limiter:
            embedder = Embedder()
        self.assertEqual((embedder.api_key, embedder.model, embedder.dimensions),
                         ("voyage-key", "voyage-code-4", 1024))
        limiter.assert_called_once_with("voyage", 3, reserved_interactive_rpm=1, api_key="voyage-key")

    @patch("ingestion.embedder.httpx.Client")
    def test_embed_query_uses_query_input_type(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = make_response(200, [{"index": 0, "embedding": [0.9, 0.8]}])
        embedder, _ = make_embedder()

        self.assertEqual(embedder.embed_query("where is auth?"), [0.9, 0.8])
        self.assertEqual(client.post.call_args.kwargs["json"]["input_type"], "query")

    @patch("ingestion.embedder.httpx.Client")
    def test_permanent_errors_fail_fast_without_retry(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        for status in (400, 401, 410, 422):
            client.post.reset_mock()
            client.post.return_value = make_response(status)
            embedder, sleeps = make_embedder()
            with self.assertRaises(EmbeddingError):
                embedder.embed_texts(["x"])
            self.assertEqual(client.post.call_count, 1, f"status {status} should not be retried")
            self.assertEqual(sleeps, [])

    @patch("ingestion.embedder.httpx.Client")
    def test_429_retries_honouring_retry_after(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.side_effect = [
            make_response(429, headers={"Retry-After": "7"}),
            make_response(503),
            make_response(200, [{"index": 0, "embedding": [1.0, 0.0]}]),
        ]
        embedder, sleeps = make_embedder()

        self.assertEqual(embedder.embed_texts(["x"]), [[1.0, 0.0]])
        self.assertEqual(client.post.call_count, 3)
        self.assertEqual(sleeps, [7.0, 4])  # Retry-After honoured, then exponential backoff (2**2)

    @patch("ingestion.embedder.httpx.Client")
    def test_retries_exhausted_raises(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.return_value = make_response(429)
        embedder, _ = make_embedder(max_retries=2)
        with self.assertRaises(EmbeddingError):
            embedder.embed_texts(["x"])
        self.assertEqual(client.post.call_count, 3)

    @patch("ingestion.embedder.httpx.Client")
    def test_transport_errors_are_retried(self, mock_client_cls: MagicMock) -> None:
        client = mock_client_cls.return_value.__enter__.return_value
        client.post.side_effect = [
            httpx.ConnectTimeout("timeout"),
            make_response(200, [{"index": 0, "embedding": [0.5, 0.5]}]),
        ]
        embedder, _ = make_embedder()
        self.assertEqual(embedder.embed_texts(["x"]), [[0.5, 0.5]])

    def test_parse_retry_after(self) -> None:
        self.assertEqual(parse_retry_after("12"), 12.0)
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("garbage"))
        # A past HTTP date must not crash and clamps to 0
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)

    def test_rate_limiter_spaces_requests(self) -> None:
        now = [100.0]
        sleeps: list[float] = []

        def fake_sleep(s: float) -> None:
            sleeps.append(s)
            now[0] += s

        limiter = RateLimiter(requests_per_minute=30, clock=lambda: now[0], sleep=fake_sleep)
        limiter.wait()  # first call: immediate
        limiter.wait()  # must wait 2s (60/30)
        now[0] += 5.0
        limiter.wait()  # enough time passed: immediate
        self.assertEqual(sleeps, [2.0])

    def test_rate_limiter_reserves_headroom_for_interactive_traffic(self) -> None:
        now = [100.0]
        sleeps: list[float] = []

        def fake_sleep(s: float) -> None:
            sleeps.append(round(s, 2))
            now[0] += s

        # 40 total RPM, 10 reserved for interactive => background capped at 30 RPM (2.0s spacing),
        # while interactive uses full 40 RPM (1.5s spacing).
        limiter = RateLimiter(
            requests_per_minute=40,
            reserved_interactive_rpm=10,
            clock=lambda: now[0],
            sleep=fake_sleep,
        )
        limiter.wait(priority="background")  # immediate at t=100.0
        limiter.wait(priority="background")  # waits 2.0s -> t=102.0
        limiter.wait(priority="interactive")  # waits 1.5s -> t=103.5
        self.assertEqual(sleeps, [2.0, 1.5])

    def test_waiting_background_does_not_reserve_the_next_interactive_slot(self):
        now = [100.0]
        interactive = []
        limiter = None
        def sleep(delay):
            end = now[0] + delay
            if not interactive:
                now[0] += 1.5
                limiter.wait("interactive")
                interactive.append(now[0])
            now[0] = max(now[0], end)
        limiter = RateLimiter(40, reserved_interactive_rpm=10, clock=lambda: now[0], sleep=sleep)
        limiter.wait("background")
        limiter.wait("background")
        self.assertEqual(interactive, [101.5])
        self.assertGreater(now[0], interactive[0])

    @patch("ingestion.vector_store.shared_supabase_client")
    def test_shared_limiter_uses_database_budget(self, client):
        client.return_value.rpc.return_value.execute.side_effect = [MagicMock(data=2.0), MagicMock(data=0.0)]
        sleeps = []
        RateLimiter(30, shared_key="provider-key-hash", sleep=sleeps.append).wait("background")
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(client.return_value.rpc.call_count, 2)


class TestSupabaseVectorStore(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.rpc.side_effect = lambda name, args: MagicMock(**{"execute.return_value.data": 2 if name == "copy_chunks_to_run" else True})
        self.store = SupabaseVectorStore(client=self.client, batch_size=3)
        self.store.get_or_create_repository = MagicMock(return_value="repo-1")
        self.store.get_repository = MagicMock(return_value={})
        self.embedder = MagicMock(model="test-model", dimensions=2, batch_size=2)
        self.embedder.iter_embedded_chunks.side_effect = lambda cs: (
            [EmbeddedChunk(c, [0.1, 0.2]) for c in cs[i:i + 2]] for i in range(0, len(cs), 2)
        )

    def rpc_calls(self, name):
        return [c.args[1] for c in self.client.rpc.call_args_list if c.args[0] == name]

    def index(self, chunks, **kwargs):
        return self.store.index_chunks("https://github.com/org/repo", chunks, self.embedder,
                                       include_summaries=False, **kwargs)

    def previous(self, sources):
        from ingestion.chunker import TreeSitterChunker
        from ingestion.dependency import DependencyAnalyzer
        loaded = [LoadedFile(p, code, ".py", len(code)) for p, code in sources.items()]
        chunks = TreeSitterChunker().chunk_all(loaded)
        DependencyAnalyzer().analyze(chunks, files=loaded)
        self.store.get_repository.return_value = {
            "active_run_id": "old", "embed_model": "test-model", "embedding_dim": 2,
            "pipeline_version": self.store.pipeline_version("test-model", 2),
            "file_hashes": {f.file_path: f.content_hash for f in loaded},
            "file_edges": self.store._file_edge_signatures(chunks),
        }

    def test_full_build_batches_database_writes_independently_of_embeddings(self):
        chunks = [CodeChunk("a.py", "x", i, i, "text") for i in range(1, 9)]
        self.index(chunks)
        writes = self.client.table.return_value.insert.call_args_list
        self.assertEqual([len(c.args[0]) for c in writes], [3, 3, 2])
        publish = self.rpc_calls("publish_index_run")[0]
        self.assertEqual(publish["p_metadata"]["chunk_count"], 8)
        self.assertIsNone(publish["p_expected_run_id"])
        self.assertEqual({r["run_id"] for c in writes for r in c.args[0]}, {publish["p_run_id"]})

    def test_failure_after_first_write_keeps_the_live_run_untouched(self):
        self.store.get_repository.return_value = {"active_run_id": "old"}
        def failing(cs):
            yield [EmbeddedChunk(c, [0.1, 0.2]) for c in cs[:3]]
            raise EmbeddingError("service down")
        self.embedder.iter_embedded_chunks.side_effect = failing
        with self.assertRaises(EmbeddingError):
            self.index([CodeChunk("a.py", "x", i, i, "text") for i in range(1, 5)])
        self.assertFalse(self.rpc_calls("publish_index_run"))
        discarded = self.rpc_calls("discard_index_run")
        self.assertEqual(len(discarded), 1)
        self.assertNotEqual(discarded[0]["p_run_id"], "old")
        self.client.table.return_value.delete.assert_not_called()

    def test_conflicting_publication_discards_only_its_staging_run(self):
        self.store.get_repository.return_value = {"active_run_id": "old"}
        self.client.rpc.side_effect = lambda name, args: MagicMock(**{"execute.return_value.data": name != "publish_index_run"})
        with self.assertRaisesRegex(RuntimeError, "claim changed"):
            self.index([CodeChunk("a.py", "x", 1, 1, "text")])
        publish = self.rpc_calls("publish_index_run")[0]
        self.assertEqual(publish["p_expected_run_id"], "old")
        self.assertEqual(self.rpc_calls("discard_index_run"), [{"p_repo_id": "repo-1", "p_run_id": publish["p_run_id"]}])

    def test_successful_rebuild_only_cleans_its_known_predecessor(self):
        self.store.get_repository.return_value = {"active_run_id": "old"}
        claim = {"id": "job", "worker_id": "worker", "attempt": 2}
        self.index([CodeChunk("a.py", "x", 1, 1, "text")], job_claim=claim)
        self.assertEqual(self.rpc_calls("discard_index_run"), [{"p_repo_id": "repo-1", "p_run_id": "old"}])
        publish = self.rpc_calls("publish_index_run")[0]
        self.assertEqual((publish["p_job_id"], publish["p_worker_id"], publish["p_attempt"]), ("job", "worker", 2))

    def test_incremental_copy_is_private_and_embeds_only_changed_files(self):
        from ingestion.chunker import TreeSitterChunker
        self.previous({"a.py": "def a(): return 1", "b.py": "def b(): return 1", "deleted.py": "x=1"})
        files = [LoadedFile("a.py", "def a(): return 1", ".py", 17), LoadedFile("b.py", "def b(): return 2", ".py", 17)]
        self.index(TreeSitterChunker().chunk_all(files), files=files)
        copy = self.rpc_calls("copy_chunks_to_run")[0]
        self.assertEqual(copy["p_file_paths"], ["a.py"])
        self.assertNotEqual(copy["p_target_run"], copy["p_source_run"])
        inputs = self.embedder.iter_embedded_chunks.call_args.args[0]
        self.assertEqual({c.file_path for c in inputs}, {"b.py"})
        self.assertEqual(self.store.last_sync_stats["deleted_files"], 1)
        self.assertEqual(self.rpc_calls("publish_index_run")[0]["p_metadata"]["chunk_count"], 3)
        self.assertFalse(self.rpc_calls("replace_file_chunks"))

    def test_model_change_reembeds_unchanged_files_instead_of_copying_old_vectors(self):
        from ingestion.chunker import TreeSitterChunker
        self.previous({"a.py": "def a(): return 1"})
        self.store.get_repository.return_value["embed_model"] = "nvidia/old-model"
        files = [LoadedFile("a.py", "def a(): return 1", ".py", 17)]
        chunks = TreeSitterChunker().chunk_all(files)
        self.index(chunks, files=files)
        self.assertFalse(self.rpc_calls("copy_chunks_to_run"))
        self.assertEqual(len(self.embedder.iter_embedded_chunks.call_args.args[0]), len(chunks))
        self.assertEqual(self.rpc_calls("publish_index_run")[0]["p_metadata"]["embed_model"], "test-model")

    def test_new_incoming_dependency_invalidates_a_previously_isolated_file(self):
        from ingestion.chunker import TreeSitterChunker
        self.previous({"a.py": "def target(): return 1", "b.py": "def caller(): return 0"})
        self.store.get_repository.return_value["file_edges"].pop("a.py")
        files = [LoadedFile("a.py", "def target(): return 1", ".py", 21),
                 LoadedFile("b.py", "from a import target\ndef caller(): return target()", ".py", 49)]
        self.index(TreeSitterChunker().chunk_all(files), files=files)
        self.assertEqual({c.file_path for c in self.embedder.iter_embedded_chunks.call_args.args[0]}, {"a.py", "b.py"})

    def test_fingerprint_preserves_which_function_owns_an_edge(self):
        before = [CodeChunk("a.py", "", 1, 1, "function", symbol_name="a", called_by=["first"]),
                  CodeChunk("a.py", "", 2, 2, "function", symbol_name="b", called_by=["second"])]
        after = [CodeChunk("a.py", "", 1, 1, "function", symbol_name="a", called_by=["second"]),
                 CodeChunk("a.py", "", 2, 2, "function", symbol_name="b", called_by=["first"])]
        self.assertNotEqual(self.store._file_edge_signatures(before), self.store._file_edge_signatures(after))

    def test_one_large_file_never_exceeds_database_batch_size(self):
        self.index([CodeChunk("large.py", "x", i, i, "text") for i in range(1, 201)])
        sizes = [len(c.args[0]) for c in self.client.table.return_value.insert.call_args_list]
        self.assertEqual(sum(sizes), 200)
        self.assertLessEqual(max(sizes), self.store.batch_size)

    def test_unchanged_index_avoids_embedding_calls(self):
        from ingestion.chunker import TreeSitterChunker
        self.previous({"a.py": "x=1"})
        files = [LoadedFile("a.py", "x=1", ".py", 3)]
        self.index(TreeSitterChunker().chunk_all(files), files=files)
        self.embedder.iter_embedded_chunks.assert_not_called()
        self.assertEqual(self.store.last_sync_stats["mode"], "noop")

    def test_dimension_mismatch_discards_staging(self):
        self.embedder.iter_embedded_chunks.side_effect = lambda cs: iter([[EmbeddedChunk(cs[0], [1])]])
        with self.assertRaisesRegex(ValueError, "dimension mismatch"):
            self.index([CodeChunk("a.py", "x", 1, 1, "text")])
        self.assertFalse(self.rpc_calls("publish_index_run"))

    def test_hybrid_search_fuses_independent_results(self):
        self.client.rpc.side_effect = lambda name, args: MagicMock(**{"execute.return_value.data": [
            {"id": 1, "similarity": .9}, {"id": 2, "similarity": .8}
        ] if name == "semantic_search_code_chunks" else [{"id": 2, "bm25_score": 3}]})
        rows = self.store.hybrid_search([0.1, 0.2], "query", "repo-1")
        self.assertEqual([r["id"] for r in rows], [2, 1])


if __name__ == "__main__":
    unittest.main()
