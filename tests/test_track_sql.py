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


def test_subscription_upserts_keep_state_toggle() -> None:
    text = SOURCE.read_text(encoding="utf-8")

    assert "subscribe_release = NOT subscribe_release" in text
    assert "subscribe_test = NOT subscribe_test" in text
