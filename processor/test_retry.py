import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["MINIFLUX_URL"] = "http://miniflux"
os.environ["MINIFLUX_API_KEY"] = "test"
os.environ["OUTPUT_DB_URL"] = "postgres://db"
os.environ["LLM_URL"] = "http://llm"

import main


ENTRY = {
    "id": 123,
    "title": "Stored article",
    "url": "https://example.com/stored",
    "content": "<p>Original Miniflux content</p>",
    "published_at": "2026-12-31T00:00:00Z",
    "feed": {"title": "Feed", "category": {"title": "Tech"}},
}


def _connection(row=None, rows=None):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = row
    cur.fetchall.return_value = rows or []
    return conn, cur


def test_insert_failed_article_stores_complete_entry():
    cur = MagicMock()

    main.insert_failed_article(cur, ENTRY, "bad output", "raw")

    sql, params = cur.execute.call_args.args
    assert "entry_json" in sql
    assert json.loads(params[-1]) == ENTRY


def test_retry_success_uses_stored_entry_without_miniflux_fetch():
    conn, cur = _connection((json.dumps(ENTRY), 1))
    success = {
        "type": "success",
        "entry": ENTRY,
        "llm_output": {"urgency_score": 1},
        "raw_text": "raw",
        "processing_ms": 10,
    }
    with patch("main.get_db_connection", return_value=conn), patch(
        "main.process_article_task", return_value=success
    ) as process, patch("main.insert_processed_article") as insert, patch(
        "main.mark_entry_read"
    ) as mark_read, patch("main.fetch_unread_entries") as fetch:
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "processed"
    process.assert_called_once_with(ENTRY)
    insert.assert_called_once()
    mark_read.assert_called_once_with(123)
    fetch.assert_not_called()
    assert any("DELETE FROM failed_articles" in call.args[0] for call in cur.execute.call_args_list)
    conn.close.assert_called_once()


def test_failed_retry_increments_count_and_preserves_dead_letter():
    conn, cur = _connection((json.dumps(ENTRY), 1))
    failure = {"type": "failed", "entry": ENTRY, "error": "still bad", "raw_text": "new raw"}
    with patch("main.get_db_connection", return_value=conn), patch(
        "main.process_article_task", return_value=failure
    ):
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "failed"
    assert result["retry_count"] == 2
    updates = [call for call in cur.execute.call_args_list if "retry_count = retry_count + 1" in call.args[0]]
    assert len(updates) == 1
    assert updates[0].args[1] == ("still bad", "new raw", 123)
    assert not any("DELETE FROM failed_articles" in call.args[0] for call in cur.execute.call_args_list)
    conn.close.assert_called_once()


def test_critical_retry_preserves_previous_raw_output():
    conn, cur = _connection((json.dumps(ENTRY), 0))
    critical = {"type": "critical", "entry": ENTRY, "error": "LLM unreachable"}
    with patch("main.get_db_connection", return_value=conn), patch(
        "main.process_article_task", return_value=critical
    ):
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "critical"
    update = next(call for call in cur.execute.call_args_list if "retry_count = retry_count + 1" in call.args[0])
    assert update.args[1] == ("LLM unreachable", None, 123)
    assert "COALESCE" in update.args[0]


def test_exhausted_retry_is_not_processed_and_remains_inspectable():
    conn, cur = _connection((json.dumps(ENTRY), 3))
    with patch("main.get_db_connection", return_value=conn), patch(
        "main.process_article_task"
    ) as process:
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "exhausted"
    process.assert_not_called()
    assert not any("UPDATE failed_articles" in call.args[0] for call in cur.execute.call_args_list)
    conn.close.assert_called_once()


def test_legacy_dead_letter_without_entry_fails_clearly():
    conn, _ = _connection((None, 0))
    with patch("main.get_db_connection", return_value=conn), patch(
        "main.process_article_task"
    ) as process:
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "missing_entry"
    process.assert_not_called()


def test_missing_dead_letter_is_reported():
    conn, _ = _connection(None)
    with patch("main.get_db_connection", return_value=conn):
        result = main.retry_failed_article(123, max_retries=3)

    assert result["status"] == "not_found"


def test_list_marks_exhausted_rows():
    conn, _ = _connection(rows=[(123, "Title", "error", 3, "failed", "last", True)])
    with patch("main.get_db_connection", return_value=conn):
        rows = main.list_failed_articles(max_retries=3)

    assert rows[0]["miniflux_id"] == 123
    assert rows[0]["exhausted"] is True
    assert rows[0]["retryable"] is False


def test_cli_retry_uses_requested_limit(capsys):
    with patch("main.retry_failed_article", return_value={"status": "processed"}) as retry:
        assert main.cli(["--retry", "123", "--max-retries", "2"]) == 0

    retry.assert_called_once_with(123, 2)
    assert json.loads(capsys.readouterr().out)["status"] == "processed"


def test_entrypoint_without_arguments_runs_service():
    with patch("main.main") as service, patch("main.cli") as retry_cli:
        assert main.entrypoint([]) == 0

    service.assert_called_once_with()
    retry_cli.assert_not_called()


def test_schema_initialization_adds_retry_metadata():
    conn, cur = _connection()
    with patch("main.get_db_connection", return_value=conn):
        main.initialize_failed_article_schema()

    schema_sql = cur.execute.call_args_list[0].args[0]
    assert "entry_json" in schema_sql
    assert "last_retry_at" in schema_sql
    conn.commit.assert_called_once()
    conn.close.assert_called_once()
