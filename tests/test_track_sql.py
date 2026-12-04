"""Track 订阅 UPSERT 的 SQL 语法静态检查。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "track" / "track_ui.py"


def test_subscription_upserts_use_row_alias() -> None:
    text = SOURCE.read_text(encoding="utf-8")

    # MySQL 8.0.19 起 ON DUPLICATE KEY UPDATE 不应再引用 VALUES(column)。
    assert "= VALUES(" not in text
    assert text.count("AS new_row") == 2
    assert text.count("guild_id = new_row.guild_id") == 2


def test_subscription_upserts_qualify_toggled_column() -> None:
    text = SOURCE.read_text(encoding="utf-8")

    # 使用行别名后原表列与 new_row 列同时可见；未限定的列名会触发 MySQL 1052。
    assert "subscribe_release = NOT thread_subscriptions.subscribe_release" in text
    assert "subscribe_test = NOT thread_subscriptions.subscribe_test" in text
    assert "subscribe_release = NOT subscribe_release" not in text
    assert "subscribe_test = NOT subscribe_test" not in text


def test_subscription_upserts_are_executed_from_shared_constants() -> None:
    text = SOURCE.read_text(encoding="utf-8")

    # 集成测试直接复用这两个常量，因此生产执行路径必须引用同一份 SQL。
    assert text.count("_TOGGLE_RELEASE_SQL") == 2
    assert text.count("_TOGGLE_TEST_SQL") == 2
