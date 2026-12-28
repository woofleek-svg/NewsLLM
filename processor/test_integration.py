import importlib
import sys
import os
import json
from unittest.mock import patch, MagicMock
import requests
import time

# Set up environment for module initialization
os.environ["MINIFLUX_URL"] = "http://miniflux"
os.environ["MINIFLUX_API_KEY"] = "test"
os.environ["OUTPUT_DB_URL"] = "postgresql://test:real-password@localhost/test"
os.environ["LLM_URL"] = "http://llm"
os.environ["POLL_INTERVAL"] = "60"
os.environ["PURGE_INTERVAL_HOURS"] = "48"

# Ensure we can import main
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import main
importlib.reload(main)

class TestRunCycle:
    """Integration tests for the main processing cycle."""
    @patch("main.fetch_unread_entries")
    @patch("main.get_db_connection")
    @patch("main.get_already_processed_ids")
    @patch("main.process_article_task")
    @patch("main.insert_processed_article")
    @patch("main.mark_entry_read")
    @patch("main.purge_old_records")
    def test_run_cycle_success(self, mock_purge, mock_mark_read, mock_insert, mock_process_task, mock_get_processed, mock_get_db, mock_fetch):
        """Test a successful processing cycle with articles."""
        # Setup mocks
        entries = [{"id": 1, "title": "Article 1"}, {"id": 2, "title": "Article 2"}]
        mock_fetch.return_value = entries

        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        mock_get_processed.return_value = set()
        mock_purge.return_value = 5

        # Mock process_article_task results
        mock_process_task.side_effect = [
            {"type": "success", "entry": entries[0], "llm_output": {"urgency_score": 1}, "raw_text": "...", "processing_ms": 100},
            {"type": "success", "entry": entries[1], "llm_output": {"urgency_score": 2}, "raw_text": "...", "processing_ms": 150}
        ]

        # Execute
        with patch("main.get_failed_ids", return_value=set()):
            main.run_cycle()

        # Verify
        mock_fetch.assert_called_once()
        mock_get_db.assert_called_once()
        mock_get_processed.assert_called_once_with(mock_cur, [1, 2])

        assert mock_process_task.call_count == 2
        assert mock_insert.call_count == 2
        assert mock_mark_read.call_count == 2

        mock_purge.assert_called_once_with(mock_cur)
        assert mock_conn.commit.call_count == 3  # two articles + one purge
        mock_conn.close.assert_called_once()

    @patch("main.fetch_unread_entries")
    @patch("main.get_db_connection")
    @patch("main.purge_old_records")
    def test_run_cycle_no_entries(self, mock_purge, mock_get_db, mock_fetch):
        """Test that retention still runs when no entries are available."""
        mock_fetch.return_value = []
        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        mock_purge.return_value = 0

        main.run_cycle()

        mock_fetch.assert_called_once()
        mock_get_db.assert_called_once()
        mock_purge.assert_called_once_with(mock_cur)
        mock_conn.close.assert_called_once()

    @patch("main.fetch_unread_entries")
    @patch("main.get_db_connection")
    @patch("main.purge_old_records")
    def test_run_cycle_miniflux_unreachable(self, mock_purge, mock_get_db, mock_fetch):
        """Test that retention still runs when Miniflux is unavailable."""
        mock_fetch.side_effect = requests.RequestException("Timeout")
        mock_conn = MagicMock()
        mock_get_db.return_value = mock_conn
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        mock_purge.return_value = 0

        main.run_cycle()

        mock_fetch.assert_called_once()
        mock_get_db.assert_called_once()
        mock_purge.assert_called_once_with(mock_cur)
        mock_conn.close.assert_called_once()

    def test_run_cycle_transient_and_permanent_result_handling(self):
        entry = {"id": 1, "title": "Article 1"}

        def run_with_result(result):
            mock_conn = MagicMock()
            mock_cur = MagicMock()
            mock_conn.cursor.return_value.__enter__.return_value = mock_cur
            with patch("main.fetch_unread_entries", return_value=[entry]), \
                 patch("main.get_db_connection", return_value=mock_conn), \
                 patch("main.get_already_processed_ids", return_value=set()), \
                 patch("main.get_failed_ids", return_value=set()), \
                 patch("main.process_article_task", return_value=result), \
                 patch("main.insert_failed_article") as mock_insert_failed, \
                 patch("main.mark_entry_read") as mock_mark_read, \
                 patch("main.purge_old_records", return_value=0):
                main.run_cycle()
            return mock_insert_failed, mock_mark_read

        mock_insert_failed, mock_mark_read = run_with_result({
            "type": "critical", "entry": entry, "error": "try later",
        })
        mock_insert_failed.assert_not_called()
        mock_mark_read.assert_not_called()

        mock_insert_failed, mock_mark_read = run_with_result({
            "type": "failed", "entry": entry, "error": "bad request", "raw_text": "bad",
        })
        mock_insert_failed.assert_called_once()
        mock_mark_read.assert_called_once_with(entry["id"])

class TestHandledEntryReconciliation:
    """Entries already stored in Postgres must not block later Miniflux pages."""

    def _run_cycle(self, entries, processed_ids, failed_ids):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        with patch("main.fetch_unread_entries", return_value=entries), \
             patch("main.get_db_connection", return_value=mock_conn), \
             patch("main.get_already_processed_ids", return_value=processed_ids), \
             patch("main.get_failed_ids", return_value=failed_ids), \
             patch("main.mark_entries_read") as mock_mark_entries, \
             patch("main.process_article_task") as mock_process, \
             patch("main.purge_old_records", return_value=0):
            mock_process.return_value = {
                "type": "critical",
                "entry": entries[-1],
                "error": "retry later",
            }
            main.run_cycle()

        return mock_mark_entries, mock_process

    def test_marks_processed_entries_read(self):
        entries = [{"id": entry_id} for entry_id in range(1, 51)]

        mock_mark_entries, mock_process = self._run_cycle(
            entries, set(range(1, 51)), set()
        )

        mock_mark_entries.assert_called_once_with(list(range(1, 51)))
        mock_process.assert_not_called()

    def test_reconciliation_advances_to_next_page(self):
        entries = [{"id": entry_id} for entry_id in range(1, 52)]
        unread = {entry["id"] for entry in entries}
        processed_ids = set(range(1, 51))
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        def fetch_unread(limit=50):
            return [entry for entry in entries if entry["id"] in unread][:limit]

        def mark_entries(entry_ids):
            unread.difference_update(entry_ids)

        with patch("main.fetch_unread_entries", side_effect=fetch_unread) as mock_fetch, \
             patch("main.get_db_connection", return_value=mock_conn), \
             patch("main.get_already_processed_ids", side_effect=lambda cur, ids: processed_ids.intersection(ids)), \
             patch("main.get_failed_ids", return_value=set()), \
             patch("main.mark_entries_read", side_effect=mark_entries), \
             patch("main.process_article_task", side_effect=lambda entry: {"type": "critical", "entry": entry, "error": "retry"}), \
             patch("main.purge_old_records", return_value=0):
            main.run_cycle()
            main.run_cycle()

        assert unread == {51}
        assert mock_fetch.call_count == 2

    def test_marks_previously_failed_entries_read(self):
        entries = [{"id": 1}, {"id": 2}]

        mock_mark_entries, mock_process = self._run_cycle(entries, set(), {1})

        mock_mark_entries.assert_called_once_with([1])
        mock_process.assert_called_once_with(entries[1])


class TestProcessArticleTask:
    """Tests for the individual article processing task."""
    def setup_method(self, method):
        self.entry = {
            "id": 123,
            "title": "Test Article",
            "content": "Content",
            "feed": {"title": "Test Feed", "category": {"title": "Tech"}}
        }

    @patch("main.call_llm")
    def test_process_article_task_success(self, mock_call_llm):
        """Test successful task execution."""
        valid_llm_output = {
            "summary": "Sum",
            "tags": ["tech"],
            "entities": [],
            "urgency_score": 1
        }
        mock_call_llm.return_value = (valid_llm_output, json.dumps(valid_llm_output))

        result = main.process_article_task(self.entry)

        assert result["type"] == "success"
        assert result["entry"] == self.entry
        assert result["llm_output"] == valid_llm_output
        mock_call_llm.assert_called_once_with("Tech", "Test Article", "Test Feed", "Content")

    @patch("main.call_llm")
    def test_process_article_task_parse_failure(self, mock_call_llm):
        """Test task when LLM returns non-JSON output."""
        mock_call_llm.return_value = (None, "I am not JSON")

        result = main.process_article_task(self.entry)

        assert result["type"] == "failed"
        assert result["error"] == "Failed to parse JSON from LLM response"
        # call_count is MAX_RETRIES + 1 (default 2)
        assert mock_call_llm.call_count == main.MAX_RETRIES + 1

    @patch("main.call_llm")
    def test_process_article_task_non_object_output(self, mock_call_llm):
        mock_call_llm.return_value = ([], "[]")

        result = main.process_article_task(self.entry)

        assert result["type"] == "failed"
        assert "JSON object" in result["error"]

    @patch("main.call_llm")
    def test_process_article_task_unreachable(self, mock_call_llm):
        """Test task when LLM is unreachable."""
        mock_call_llm.side_effect = requests.RequestException("Connection error")

        result = main.process_article_task(self.entry)

        assert result["type"] == "critical"
        assert "LLM unreachable" in result["error"]

    @patch("main.requests.post")
    def test_process_article_task_400_dead_letters(self, mock_post):
        response = MagicMock()
        response.status_code = 400
        response.headers = {}
        response.text = "bad request"
        response.raise_for_status.side_effect = requests.HTTPError("HTTP 400", response=response)
        mock_post.return_value = response

        with patch.object(main, "LLM_URLS", ["http://one", "http://two"]), \
             patch.object(main, "MAX_RETRIES", 3):
            result = main.process_article_task(self.entry)

        assert result["type"] == "failed"
        assert result["raw_text"] == "bad request"
        assert "HTTP 400" in result["error"]
        mock_post.assert_called_once()

    @patch("main._sleep_before_retry", create=True)
    @patch("main.requests.post")
    def test_process_article_task_500_stays_unread_for_retry(self, mock_post, mock_sleep):
        response = MagicMock()
        response.status_code = 500
        response.headers = {}
        response.text = "server error"
        response.raise_for_status.side_effect = requests.HTTPError("HTTP 500", response=response)
        mock_post.return_value = response

        with patch.object(main, "LLM_URLS", ["http://one"]), \
             patch.object(main, "MAX_RETRIES", 1):
            result = main.process_article_task(self.entry)

        assert result["type"] == "critical", result
        assert "HTTP 500" in result["error"]
        assert mock_post.call_count == 2
        mock_sleep.assert_called_once_with(None, 0)

class TestPurgeOldRecords:
    """Tests for the database purge logic."""
    def test_purge_old_records(self):
        """Verify that purge calls use correct intervals and tables."""
        mock_cur = MagicMock()
        mock_cur.rowcount = 5

        # PURGE_INTERVAL_HOURS is 48 in our env setup
        total_deleted = main.purge_old_records(mock_cur)

        assert mock_cur.execute.call_count == 2

        first_call_args = mock_cur.execute.call_args_list[0][0][0]
        first_call_params = mock_cur.execute.call_args_list[0][0][1]
        assert "DELETE FROM processed_articles" in first_call_args
        assert "%s" in first_call_args
        assert first_call_params == ("48",)

        second_call_args = mock_cur.execute.call_args_list[1][0][0]
        second_call_params = mock_cur.execute.call_args_list[1][0][1]
        assert "DELETE FROM failed_articles" in second_call_args
        assert "%s" in second_call_args
        assert second_call_params == ("48",)

        assert total_deleted == 10  # 5 from processed + 5 from failed

class TestHealthServer:
    """Tests for the internal health check server."""
    @classmethod
    def setup_class(cls):
        # Start health server on a dynamic or known port
        main.HEALTH_PORT = 9091
        main.start_health_server()

        # Poll to ensure the server is up
        for _ in range(10):
            try:
                requests.get(f"http://localhost:{main.HEALTH_PORT}/healthz")
                break
            except requests.ConnectionError:
                time.sleep(0.1)

    def test_healthz_endpoint(self):
        """Verify that /healthz returns 200 and correct status info."""
        resp = requests.get(f"http://localhost:{main.HEALTH_PORT}/healthz")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["llm_urls"] == main.LLM_URLS
        assert data["db_url"] == "postgresql://test:***@localhost/test"

    @patch("main._database_connected", return_value=False)
    def test_readyz_returns_503_when_database_is_unavailable(self, mock_db):
        resp = requests.get(f"http://localhost:{main.HEALTH_PORT}/readyz")

        assert resp.status_code == 503
        assert resp.json()["db_connected"] is False
        assert resp.json()["status"] == "not_ready"

    @patch("main._database_connected", return_value=True)
    def test_readyz_returns_200_when_database_is_available(self, mock_db):
        resp = requests.get(f"http://localhost:{main.HEALTH_PORT}/readyz")

        assert resp.status_code == 200
        assert resp.json()["db_connected"] is True
        assert resp.json()["status"] == "ready"

    def test_non_healthz_endpoint(self):
        """Verify that unknown endpoints return 404."""
        resp = requests.get(f"http://localhost:{main.HEALTH_PORT}/other")
        assert resp.status_code == 404
