# -*- coding: utf-8 -*-
"""工作台「日线指标报告」只读适配层单测（共享目录）。

直接按文件路径加载 service 模块，不依赖 wtpy 包初始化/第三方依赖：
  pytest tests/apps/astock/test_daily_indicator_reports.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_module():
    p = (Path(__file__).resolve().parents[3] / "wtpy" / "apps" / "astock" / "service"
         / "daily_indicator_reports.py")
    spec = importlib.util.spec_from_file_location("daily_indicator_reports_under_test", p)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    root = tmp_path / "indicators"
    rep_dir = root / "double_pullback" / "reports"
    rep_dir.mkdir(parents=True)
    rep = {"schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-22",
           "report_revision": "20261223-r2", "indicator_id": "double_pullback",
           "status": "ok", "universe_count": 2,
           "counts": {"new_warnings_today": 87, "observing": 144, "first_rq_total": 7,
                      "first_rq_main": 7, "first_rq_control": 0},
           "density": {"ok": True, "density": 0.086, "new_warnings_5d": 480,
                       "denominator": 5583, "threshold_count": 56},
           "groups": {"first_rq_main": [{"code": "000001.SZ", "name": "平安银行"}],
                      "first_rq_control": [], "new_warnings": [], "observing": [],
                      "invalid_today": [], "expired_today": [], "first_rq_pending": [],
                      "filtered_today": []}}
    (rep_dir / "double_pullback_2026-12-22.json").write_text(
        json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    (rep_dir / "latest.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    (rep_dir / "double_pullback_2026-12-22.md").write_text("# 双回踩日报\n", encoding="utf-8")
    (rep_dir / "latest.md").write_text("# 双回踩日报\n", encoding="utf-8")
    diag = {"schema": "double_pullback_diagnosis_v1", "asof_date": "2026-12-22",
            "report_revision": "20261223-r2", "count": 2, "universe_count": 2,
            "stocks": {
                "000001.SZ": {"name": "平安银行", "stage": "bottom_fail",
                              "failed": ["l0_offset"], "metrics": {"l0": 11.0}},
                "600519.SH": {"name": "贵州茅台", "stage": "conditions_fail",
                              "failed": ["vol_shrink_1_fail"], "metrics": {}},
            }}
    (rep_dir / "diagnosis_2026-12-22.json").write_text(
        json.dumps(diag, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("ASTOCK_DAILY_INDICATOR_DIR", str(root))
    return _load_module()


def test_list_indicators_and_dates(shared):
    out = shared.list_indicators()
    assert out["default"] == "double_pullback"
    assert out["indicators"][0]["latest_date"] == "2026-12-22"
    dates = shared.list_dates()["dates"]
    assert dates == [{"date": "2026-12-22", "slots": 1}]


def test_load_report_matches_shared_json(shared):
    rep = shared.load_report()
    assert rep["asof_date"] == "2026-12-22"
    assert rep["counts"]["new_warnings_today"] == 87
    assert rep["groups"]["first_rq_main"][0]["code"] == "000001.SZ"
    same = shared.load_report("2026-12-22")
    assert same["counts"] == rep["counts"]


def test_bad_date_rejected(shared):
    with pytest.raises(shared.DailyIndicatorError):
        shared.load_report("../2026-12-22")
    with pytest.raises(shared.DailyIndicatorError):
        shared.load_report("2026-13-99")
    with pytest.raises(shared.DailyIndicatorError):
        shared.load_report("2026-02-30")
    with pytest.raises(shared.DailyIndicatorError):
        shared.load_diagnosis("2026-13-99")
    with pytest.raises(shared.DailyIndicatorError):
        shared.report_markdown("2026-13-99")
    with pytest.raises(shared.DailyIndicatorError):
        shared.search_stock("2026-13-99", "000001")


def test_bad_date_is_400_even_when_shared_missing(tmp_path, monkeypatch):
    # 参数错误优先于目录/文件缺失（路由捕获 DailyIndicatorError -> 400，而非 404）
    monkeypatch.setenv("ASTOCK_DAILY_INDICATOR_DIR", str(tmp_path / "nope"))
    mod = _load_module()
    with pytest.raises(mod.DailyIndicatorError):
        mod.load_report("2026-13-99")
    with pytest.raises(mod.DailyIndicatorError):
        mod.report_markdown("2026-13-99")
    with pytest.raises(mod.DailyIndicatorError):
        mod.search_stock("2026-13-99", "000001")


def test_stock_search_code_and_name(shared):
    out = shared.search_stock(None, "000001")
    assert out["match"]["code"] == "000001.SZ"
    assert out["match"]["stage"] == "bottom_fail"
    out2 = shared.search_stock("2026-12-22", "茅台")
    assert [m["code"] for m in out2["matches"]] == ["600519.SH"]
    out3 = shared.search_stock("2026-12-22", "999999")
    assert out3["match"] is None and out3["matches"] == []


def test_markdown_and_missing(shared):
    assert "底部红柱双回踩 2026-12-22" in shared.report_markdown()
    assert "今日新增 B 预警：87 只" in shared.report_markdown()
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.load_report("2026-12-21")
    with pytest.raises(shared.DailyIndicatorError):
        shared.search_stock("2026-12-22", "")


def test_mixed_legacy_files_hidden_and_latest_bound(shared, tmp_path):
    rep_dir = tmp_path / "indicators" / "double_pullback" / "reports"
    good23 = {"schema": "double_pullback_daily_report_v1", "asof_date": "2026-12-23",
              "report_revision": "20261223-r2", "indicator_id": "double_pullback",
              "status": "ok", "universe_count": 2, "rules_version": "v",
              "counts": {"new_warnings_today": 2},
              "density": {"ok": False, "reason": "x"},
              "data_source_note": "note",
              "groups": {"first_rq_main": [], "first_rq_control": [],
                         "new_warnings": [], "observing": [], "invalid_today": [],
                         "expired_today": [], "first_rq_pending": [],
                         "filtered_today": []}}
    (rep_dir / "double_pullback_2026-12-23.json").write_text(
        json.dumps(good23, ensure_ascii=False), encoding="utf-8")
    (rep_dir / "double_pullback_2026-12-23.md").write_text("# NEW23\n", encoding="utf-8")
    # 旧 latest 文件不得覆盖最新有效日报/Markdown
    (rep_dir / "latest.json").write_text(json.dumps(
        {"asof_date": "2026-12-22", "counts": {"new_warnings_today": 87}},
        ensure_ascii=False), encoding="utf-8")
    (rep_dir / "latest.md").write_text("# OLD\n", encoding="utf-8")
    rep = shared.load_report()
    assert rep["asof_date"] == "2026-12-23"
    assert rep["counts"]["new_warnings_today"] == 2
    md = shared.report_markdown()
    assert "底部红柱双回踩 2026-12-23" in md
    assert "今日新增 B 预警：2 只" in md
    assert "OLD" not in md
    # 旧无标记按日报告隐藏，日期列表仅含合格报告
    (rep_dir / "double_pullback_2026-12-22.json").write_text(json.dumps(
        {"asof_date": "2026-12-22", "status": "ok",
         "counts": {"new_warnings_today": 87}}, ensure_ascii=False), encoding="utf-8")
    assert [d["date"] for d in shared.list_dates()["dates"]] == ["2026-12-23"]
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.load_report("2026-12-22")
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.report_markdown("2026-12-22")
    # 旧诊断隐藏
    (rep_dir / "diagnosis_2026-12-22.json").write_text(json.dumps(
        {"asof_date": "2026-12-22", "stocks": {"000001.SZ": {"stage": "invalid"}}},
        ensure_ascii=False), encoding="utf-8")
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.search_stock("2026-12-22", "000001")


def test_stock_requires_paired_valid_report(shared, tmp_path):
    rep_dir = tmp_path / "indicators" / "double_pullback" / "reports"
    rp = rep_dir / "double_pullback_2026-12-22.json"
    backup = rp.read_text(encoding="utf-8")
    rp.unlink()
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.search_stock("2026-12-22", "000001")
    bad = json.loads(backup)
    bad.pop("universe_count", None)
    rp.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.load_report("2026-12-22")
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.search_stock("2026-12-22", "000001")


def test_missing_shared_dir_returns_empty(shared, tmp_path, monkeypatch):
    monkeypatch.setenv("ASTOCK_DAILY_INDICATOR_DIR", str(tmp_path / "nope"))
    assert shared.list_dates()["dates"] == []
    out = shared.list_indicators()
    assert out["indicators"][0]["available"] is False
    with pytest.raises(shared.DailyIndicatorUnavailable):
        shared.load_report()
