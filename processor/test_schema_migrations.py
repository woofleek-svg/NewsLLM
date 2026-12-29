from unittest.mock import MagicMock

import schema_migrations


def _connection(current_version):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.side_effect = [("processed_articles",), (current_version,)]
    return conn, cur


def test_legacy_database_gets_baseline_and_applies_prompt_version(tmp_path):
    migration = tmp_path / "002_add_prompt_version.sql"
    migration.write_text("ALTER TABLE processed_articles ADD COLUMN prompt_version VARCHAR(100);")
    conn, cur = _connection(current_version=0)

    schema_migrations.apply_migrations(conn, tmp_path)

    statements = [call.args[0] for call in cur.execute.call_args_list]
    assert any("legacy baseline" in statement for statement in statements)
    assert any("ADD COLUMN prompt_version" in statement for statement in statements)
    assert any("INSERT INTO schema_migrations" in statement and "VALUES (%s, %s)" in statement for statement in statements)
    assert conn.commit.call_count == 2


def test_current_schema_does_not_reapply_migrations(tmp_path):
    migration = tmp_path / "002_add_prompt_version.sql"
    migration.write_text("ALTER TABLE processed_articles ADD COLUMN prompt_version VARCHAR(100);")
    conn, cur = _connection(current_version=2)

    schema_migrations.apply_migrations(conn, tmp_path)

    statements = [call.args[0] for call in cur.execute.call_args_list]
    assert not any("ADD COLUMN prompt_version" in statement for statement in statements)
    conn.commit.assert_called_once()


def test_missing_output_schema_fails_clearly(tmp_path):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = (None,)

    try:
        schema_migrations.apply_migrations(conn, tmp_path)
    except RuntimeError as exc:
        assert "processed_articles" in str(exc)
    else:
        raise AssertionError("missing processed_articles table should stop startup")
    conn.rollback.assert_called_once()
