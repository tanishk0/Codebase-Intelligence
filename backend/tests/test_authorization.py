from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
import main
from ingestion.vector_store import SupabaseVectorStore


class TestWorkspaceAuthorization(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        main._TOKEN_CACHE.clear()

    def test_all_workspace_routes_reject_missing_or_invalid_tokens(self):
        routes = [
            ("GET", "/api/repos", None),
            ("DELETE", "/api/repos/repo-1", None),
            ("GET", "/api/repos/repo-1/conversations", None),
            ("POST", "/api/repos/repo-1/conversations", {"title": "New chat"}),
            ("GET", "/api/conversations/conv-1/messages", None),
            ("POST", "/api/ingest", {"repo_url": "local"}),
            ("POST", "/api/repos/repo-1/reindex", None),
            ("POST", "/api/repos/repo-1/sync", None),
            ("GET", "/api/jobs/job-1", None),
            ("GET", "/api/repos/repo-1/jobs", None),
            ("POST", "/api/chat", {"message": "Explain", "repo_id": "repo-1"}),
            ("POST", "/api/chat/stream", {"message": "Explain", "repo_id": "repo-1"}),
        ]
        with patch("main._verify_supabase_token", return_value=None), patch("main.SupabaseVectorStore") as store:
            for headers in ({}, {"X-User-Id": "victim"}, {"Authorization": "Bearer invalid", "X-User-Id": "victim"}):
                for method, url, body in routes:
                    with self.subTest(method=method, url=url, headers=headers):
                        response = self.client.request(method, url, json=body, headers=headers)
                        self.assertEqual(response.status_code, 401, response.text)
            store.assert_not_called()

    @patch("main._verify_supabase_token", return_value={"id": "user-1"})
    @patch("main.IndexJobStore")
    @patch("main.SupabaseVectorStore")
    def test_other_users_and_ownerless_repositories_are_inaccessible(self, store_cls, jobs_cls, _verify):
        store = store_cls.return_value
        store.get_conversation.return_value = {"id": "conv-1", "repo_id": "repo-1"}
        jobs_cls.return_value.get.return_value = {"id": "job-1", "repo_id": "repo-1"}
        headers = {"Authorization": "Bearer valid", "X-User-Id": "user-2"}
        routes = [
            ("DELETE", "/api/repos/repo-1", None),
            ("GET", "/api/repos/repo-1/conversations", None),
            ("POST", "/api/repos/repo-1/conversations", {}),
            ("GET", "/api/conversations/conv-1/messages", None),
            ("POST", "/api/repos/repo-1/reindex", None),
            ("POST", "/api/repos/repo-1/sync", None),
            ("GET", "/api/jobs/job-1", None),
            ("GET", "/api/repos/repo-1/jobs", None),
            ("POST", "/api/chat", {"message": "Explain", "repo_id": "repo-1"}),
            ("POST", "/api/chat/stream", {"message": "Explain", "conversation_id": "conv-1"}),
        ]
        with patch("main.Embedder") as embedder:
            for owner in ("user-2", None):
                store.get_repository.return_value = {"id": "repo-1", "owner_id": owner}
                for method, url, body in routes:
                    with self.subTest(owner=owner, url=url):
                        response = self.client.request(method, url, json=body, headers=headers)
                        self.assertEqual(response.status_code, 404, response.text)
            embedder.assert_not_called()
        store.delete_repository.assert_not_called()
        store.create_conversation.assert_not_called()
        store.get_conversation_messages.assert_not_called()
        jobs_cls.return_value.enqueue.assert_not_called()

    @patch("main._verify_supabase_token", return_value={"id": "user-1"})
    @patch("main.SupabaseVectorStore")
    def test_repository_list_is_scoped_to_verified_user(self, store_cls, _verify):
        store_cls.return_value.list_repositories.return_value = []
        response = self.client.get("/api/repos", headers={"Authorization": "Bearer valid", "X-User-Id": "other"})
        self.assertEqual(response.status_code, 200)
        store_cls.return_value.list_repositories.assert_called_once_with(owner_id="user-1")

    @patch("main._verify_supabase_token", return_value={"id": "user-1"})
    @patch("main.SupabaseVectorStore")
    def test_repository_list_hides_pending_and_failed_empty_indexes(self, stores, _verify):
        stores.return_value.list_repositories.return_value = [
            {"id": "pending", "active_run_id": None, "chunk_count": 0},
            {"id": "empty", "active_run_id": "run", "chunk_count": 0},
            {"id": "ready", "active_run_id": "run", "chunk_count": 10},
        ]
        response = self.client.get("/api/repos", headers={"Authorization": "Bearer valid"})
        self.assertEqual([r["id"] for r in response.json()["repos"]], ["ready"])

    @patch("main._verify_supabase_token", return_value={"id": "user-1"})
    @patch("main.IndexJobStore")
    def test_failed_job_error_survives_repository_removal_and_stays_private(self, jobs, _verify):
        jobs.return_value.get.return_value = {
            "id": "job-1", "repo_id": None, "owner_id": "user-1", "status": "failed",
            "error": "Embedding input rejected",
        }
        headers = {"Authorization": "Bearer valid"}
        response = self.client.get("/api/jobs/job-1", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["job"]["error"], "Embedding input rejected")
        jobs.return_value.get.return_value["owner_id"] = "other-user"
        self.assertEqual(self.client.get("/api/jobs/job-1", headers=headers).status_code, 404)

    def test_chat_cannot_mix_repository_and_conversation(self):
        store = MagicMock()
        store.get_conversation.return_value = {"repo_id": "repo-1"}
        store.get_repository.return_value = {"owner_id": "user-1"}
        with self.assertRaises(main.HTTPException) as error:
            main.authorize_chat(store, main.ChatRequest(message="Explain", repo_id="repo-2", conversation_id="conv-1"), main.AuthContext(user_id="user-1"))
        self.assertEqual(error.exception.status_code, 400)

    def test_ingestion_queues_a_durable_job_for_the_verified_owner(self):
        with patch("main._verify_supabase_token", return_value={"id": "user-1"}), \
             patch("main.SupabaseVectorStore") as store, patch("main.IndexJobStore") as jobs, \
             patch("main._claim_and_run_once", new_callable=AsyncMock), patch("main._execute_ingest") as ingest:
            store.return_value.get_or_create_repository.return_value = "repo-1"
            jobs.return_value.enqueue.return_value = {"id": "job-1", "repo_id": "repo-1", "status": "queued", "kind": "full"}
            response = self.client.post("/api/ingest", json={"repo_url": "local"}, headers={"Authorization": "Bearer valid", "X-User-Id": "other"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["job_id"], "job-1")
            store.return_value.get_or_create_repository.assert_called_once_with(main.LOCAL_REPO_URL, "main", "user-1")
            jobs.return_value.enqueue.assert_called_once_with("repo-1", main.LOCAL_REPO_URL, "main", "full", False)
            ingest.assert_not_called()

    def test_workspace_refresh_and_public_assets(self):
        self.assertEqual(self.client.get("/workspace").status_code, 200)
        self.assertEqual(self.client.get("/arcline-icon.svg").status_code, 200)
        self.assertEqual(self.client.get("/static/package.json").status_code, 404)
        self.assertEqual(self.client.get("/static/src/App.jsx").status_code, 404)

    @patch("main._verify_supabase_token", return_value={"id": "user-1"})
    @patch("main.SupabaseVectorStore")
    def test_saved_messages_include_only_owned_available_source_chunks(self, stores, _verify):
        store = stores.return_value
        store.get_conversation.return_value = {"id": "conv-1", "repo_id": "repo-1"}
        store.get_repository.return_value = {"id": "repo-1", "owner_id": "user-1"}
        store.get_conversation_messages.return_value = ([
            {"id": 1, "role": "user", "content": "Explain"},
            {"id": 2, "role": "assistant", "content": "[main.py:L10-L11]", "cited_chunk_ids": [7, 8]},
            {"id": 3, "role": "assistant", "content": "Again", "cited_chunk_ids": [7]},
        ], False)
        store.fetch_chunks_by_ids.return_value = [
            {"id": 7, "file_path": "main.py", "start_line": 10, "end_line": 11,
             "content": "def main():\n    return True", "node_type": "function"},
        ]
        response = self.client.get("/api/conversations/conv-1/messages", headers={"Authorization": "Bearer valid"})
        self.assertEqual(response.status_code, 200, response.text)
        messages = response.json()["messages"]
        self.assertNotIn("chunks", messages[0])
        self.assertEqual([c["id"] for c in messages[1]["chunks"]], [7, 8])
        self.assertTrue(messages[1]["chunks"][1]["unavailable"])
        self.assertIn("def main()", messages[1]["chunks"][0]["content"])
        self.assertEqual(messages[2]["chunks"][0], messages[1]["chunks"][0])
        store.fetch_chunks_by_ids.assert_called_once_with("repo-1", [7, 8])

    def test_service_key_is_never_used_as_public_auth_configuration(self):
        for key in ("sb_secret_test", "eyJhbGciOi.service_role.signature"):
            with patch.object(main.settings, "SUPABASE_URL", "https://example.supabase.co"), patch.object(main.settings, "SUPABASE_ANON_KEY", ""), patch.object(main.settings, "SUPABASE_KEY", key):
                config = main.get_auth_config()
                self.assertEqual(config["supabase_anon_key"], "")
                self.assertFalse(config["enabled"])

    def test_repository_upsert_and_listing_include_owner(self):
        client = MagicMock()
        table = client.table.return_value
        table.upsert.return_value.execute.return_value.data = [{"id": "repo-1"}]
        store = SupabaseVectorStore(client=client)
        self.assertEqual(store.get_or_create_repository("https://github.com/org/repo", owner_id="user-1"), "repo-1")
        self.assertEqual(table.upsert.call_args.args[0]["owner_id"], "user-1")
        self.assertEqual(table.upsert.call_args.kwargs["on_conflict"], "owner_id,repo_url")
        store.list_repositories(owner_id="user-1")
        table.select.return_value.order.return_value.eq.assert_called_once_with("owner_id", "user-1")
