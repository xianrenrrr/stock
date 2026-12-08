"""Tests for the daily operational review packet."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stock import self_review


def test_daily_packet_compares_one_complete_utc_day_to_baseline(
    mem_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(self_review, "REVIEW_DIR", str(tmp_path))
    mem_db.executemany(
        "INSERT INTO llm_calls (model, provider, input_tokens, output_tokens,"
        " cost_usd, duration_ms, caller, created_at)"
        " VALUES ('test', 'test', 0, 0, ?, 0, 'test', ?)",
        [
            (7.0, "2026-11-30T00:00:00+00:00"),
            (1.0, "2026-12-07T00:00:00+00:00"),
            (2.0, "2026-12-08T00:00:00+00:00"),
        ],
    )

    packet = self_review.compile_daily_packet(mem_db, date="2026-12-08")

    assert Path(packet.path).name == "daily_review_2026-12-08.md"
    assert "2026-12-07T00:00:00+00:00 -> 2026-12-08T00:00:00+00:00" in packet.body
    assert "LLM: 1 calls, total $1.0000" in packet.body
    assert "(no notable drift)" in packet.body


def test_daily_packet_attributes_delayed_anomalies_to_bar_date(
    mem_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(self_review, "REVIEW_DIR", str(tmp_path))
    insert_anomaly = (
        "INSERT INTO price_anomalies (ticker, ts, pct_change, volume_ratio, flag_reason,"
        " created_at) VALUES (?, ?, 0.06, 1.0, 'price_move', ?)"
    )
    monday_detection = "2026-12-07T21:35:00+00:00"
    mem_db.executemany(
        insert_anomaly,
        [(f"PRIOR{i}", "2026-12-04", monday_detection) for i in range(7)]
        + [
            ("CURRENT", "2026-12-07", monday_detection),
            ("LATE", "2026-12-07", "2026-12-08T00:00:00+00:00"),
        ],
    )

    packet = self_review.compile_daily_packet(mem_db, date="2026-12-08")

    assert "Anomalies flagged: 1 (by bar date)" in packet.body
    assert "(no notable drift)" in packet.body

    mem_db.executemany(
        insert_anomaly,
        [(ticker, "2026-12-07", monday_detection) for ticker in ("NVDA", "AMD")],
    )
    packet = self_review.compile_daily_packet(mem_db, date="2026-12-08")

    assert "Anomalies flagged: 3 (by bar date)" in packet.body
    assert "Anomaly volume spike: today 3 vs 7-day avg 1.0" in packet.body
