# -*- coding: utf-8 -*-
"""工作台 30分钟监控只读适配层测试。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_module():
    p = (Path(__file__).resolve().parents[3] / "wtpy" / "apps" / "astock" / "service"
         / "intraday_monitor_reports.py")
    spec = importlib.util.spec_from_file_location("intraday_monitor_reports_under_test", p)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    root = tmp_path / "indicators"
    rep = root / "double_pullback" / "intraday" / "reports"
    rep.mkdir(parents=True)
    pre = {
        "schema": "double_pullback_intraday_premarket_v1",
        "indicator_id": "double_pullback_intraday",
        "report_revision": "20261223-v2-r1",
        "asof_date": "2026-12-23", "session": "PREMARKET",
        "source_daily_date": "2026-12-22", "status": "ok",
        "rules_version": "20261223-v2", "generated_at_bjt": "x",
        "counts": {"candidates": 1, "monitorable": 1, "no_feasible_price": 0,
                   "no_volume_cap": 0, "data_pending": 0},
        "rows": [{"code": "603089.SH", "name": "正裕工业", "monitorable": True,
                  "warning_date": "2026-12-16", "remaining_days": 1,
                  "price_lower": 8.51, "price_upper": 8.65, "l2": 8.3,
                  "volume_cap_hands": 31543.689}],
    }
    snap = {
        "schema": "double_pullback_intraday_snapshot_v1",
        "indicator_id": "double_pullback_intraday",
        "report_revision": "20261223-v2-r1",
        "asof_date": "2026-12-23", "asof_time": "10:00", "status": "ok",
        "rules_version": "20261223-v2", "generated_at_bjt": "x",
        "counts": {"total": 1, "monitorable": 1, "A": 0, "D": 0, "B": 1,
                   "C": 0, "pending": 0, "E": 0, "grade_changes": 0},
        "rows": [{"code": "603089.SH", "name": "正裕工业", "grade": "B",
                  "grade_change": "首次", "close": 8.56,
                  "price_lower": 8.51, "price_upper": 8.65,
                  "volume_cap_hands": 1000.0, "cum_volume_hands": 100.0,
                  "risk_reasons": [], "missing_items": ["预计全天量待估"],
                  "next_check": "列出缺项，下一根复查"}],
    }
    (rep / "premarket_2026-12-23.json").write_text(
        json.dumps(pre, ensure_ascii=False), encoding="utf-8")
    (rep / "snapshot_2026-12-23_1000.json").write_text(
        json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("ASTOCK_DAILY_INDICATOR_DIR", str(root))
    return _load_module(), pre, snap


def test_dates_slots_load_markdown_search(shared):
    mod, pre, snap = shared
    assert mod.list_dates()["dates"] == [{"date": "2026-12-23", "slots": 2}]
    slots = mod.list_slots("2026-12-23")["slots"]
    assert [x["slot"] for x in slots] == ["PRE", "1000"]
    assert mod.load_report()["asof_time"] == "10:00"
    assert mod.load_report("2026-12-23", "PRE")["counts"]["monitorable"] == 1
    assert mod.report_markdown("2026-12-23", "PRE") == mod._render_premarket(pre)
    assert mod.report_markdown("2026-12-23", "10:00") == mod._render_snapshot(snap)
    out = mod.search_stock("2026-12-23", "1000", "603089")
    assert out["match"]["grade"] == "B"
    out2 = mod.search_stock("2026-12-23", "1000", "正裕")
    assert out2["matches"][0]["code"] == "603089.SH"


def test_bad_date_and_missing_revision(shared):
    mod, _pre, _snap = shared
    with pytest.raises(mod.IntradayError):
        mod.load_report("2026-13-99")
    with pytest.raises(mod.IntradayError):
        mod.search_stock("2026-12-23", "1000", "")
    with pytest.raises(mod.IntradayUnavailable):
        mod.load_report("2026-12-21", "PRE")


def test_old_revision_hidden(shared, tmp_path):
    mod, _pre, snap = shared
    bad = dict(snap)
    bad.pop("report_revision")
    p = tmp_path / "indicators" / "double_pullback" / "intraday" / "reports" / \
        "snapshot_2026-12-23_1000.json"
    p.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    dates = mod.list_dates()["dates"]
    assert dates == [{"date": "2026-12-23", "slots": 1}]
    with pytest.raises(mod.IntradayUnavailable):
        mod.load_report("2026-12-23", "1000")
