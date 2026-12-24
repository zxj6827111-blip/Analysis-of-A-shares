# -*- coding: utf-8 -*-
"""日线指标报告只读适配层（供 A 股研究工作台「跟踪 → 日线指标报告」页签使用）。

与 AStock_History_Scan 共享同一份已生成产物（survivor_report_v1/indicators/），
本模块只读 JSON/Markdown，**不重复计算、不发送飞书、不写任何文件**。

共享目录解析优先级：
  1. 环境变量 ASTOCK_DAILY_INDICATOR_DIR（指向 indicators 根目录）
  2. 与仓库同级的 AStock_History_Scan/survivor_report_v1/indicators
  3. 本仓库下 survivor_report_v1/indicators（若部署为合并目录）
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def valid_date(s) -> bool:
    """真实日期校验（2026-13-99 之类形状合法但日历非法 → False → 400）。"""
    s = str(s or "")
    if not DATE_RE.match(s):
        return False
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d") == s
    except ValueError:
        return False
DP_FILE_RE = re.compile(r"^double_pullback_(\d{4}-\d{2}-\d{2})\.json$")
INDICATOR_ID = "double_pullback"

INDICATOR_META = {
    "id": INDICATOR_ID,
    "name": "底部红柱双回踩",
    "frequency": "每交易日收盘后",
    "description": "沪深北全部在市 A 股；B 预警、观察、首次 RQ、主组/对照组",
    "source": "AStock_History_Scan（共享目录只读，不重复计算、不重复推送）",
}


class DailyIndicatorError(ValueError):
    """参数/路径错误（400）。"""


class DailyIndicatorUnavailable(FileNotFoundError):
    """共享目录或报告不存在（404/503）。"""


def indicators_root() -> Path:
    env = (os.environ.get("ASTOCK_DAILY_INDICATOR_DIR")
           or os.environ.get("SURVIVOR_INDICATORS_DIR") or "").strip()
    if env:
        return Path(env)
    repo_root = Path(__file__).resolve().parents[4]
    candidates = [
        repo_root.parent / "AStock_History_Scan" / "survivor_report_v1" / "indicators",
        repo_root / "survivor_report_v1" / "indicators",
        Path("/Volumes/workSSD/software development/AStock_History_Scan"
             "/survivor_report_v1/indicators"),
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


DP_REPORT_REVISION = "20261223-r2"
DIAG_FILE_RE = re.compile(r"^diagnosis_(\d{4}-\d{2}-\d{2})\.json$")


def _dp_reports_dir() -> Path:
    d = indicators_root() / INDICATOR_ID / "reports"
    if not d.is_dir():
        raise DailyIndicatorUnavailable(f"共享日线指标目录不存在：{d}")
    return d


def _dp_read_obj(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _dp_report_ok(path: Path, date: Optional[str] = None):
    """逐文件校验日报：修订标记、状态、日期；文件名日期与 asof_date 必须一致。"""
    obj = _dp_read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return None
    if str(obj.get("indicator_id") or "") != INDICATOR_ID:
        return None
    if str(obj.get("status") or "") != "ok":
        return None
    uc = obj.get("universe_count")
    if isinstance(uc, bool) or not isinstance(uc, int) or uc <= 0:
        return None
    d = str(obj.get("asof_date") or "")
    if not valid_date(d):
        return None
    m = DP_FILE_RE.match(path.name)
    if m and m.group(1) != d:
        return None
    if date is not None and d != date:
        return None
    return obj


def _dp_diag_ok(path: Path, date_str: str, expected_universe=None):
    """逐文件校验诊断：修订/日期/必填 count+universe_count/明细数/对应日报在市数。"""
    obj = _dp_read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != DP_REPORT_REVISION:
        return None
    if str(obj.get("asof_date") or "") != date_str:
        return None
    if "count" not in obj or "universe_count" not in obj:
        return None
    stocks = obj.get("stocks")
    if not isinstance(stocks, dict):
        return None
    try:
        declared = int(obj.get("count"))
        universe = int(obj.get("universe_count"))
    except (TypeError, ValueError):
        return None
    if declared != len(stocks) or universe != declared:
        return None
    if expected_universe is not None:
        try:
            if universe != int(expected_universe):
                return None
        except (TypeError, ValueError):
            return None
    return obj


def _dp_report_files(d: Path) -> List[tuple]:
    out = []
    for f in d.glob("double_pullback_????-??-??.json"):
        m = DP_FILE_RE.match(f.name)
        if not m:
            continue
        rep = _dp_report_ok(f, m.group(1))
        if rep is not None:
            out.append((m.group(1), f, rep))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def _dp_latest_valid(d: Path):
    files = _dp_report_files(d)
    return files[0] if files else None


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise DailyIndicatorUnavailable(f"缺少数据文件：{path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DailyIndicatorUnavailable(f"数据文件无法读取：{path.name}") from exc


def list_indicators() -> Dict[str, Any]:
    try:
        dates = [dt for dt, _p, _rep in _dp_report_files(_dp_reports_dir())]
    except DailyIndicatorUnavailable:
        dates = []
    meta = dict(INDICATOR_META)
    meta["dates_count"] = len(dates)
    meta["latest_date"] = dates[0] if dates else None
    meta["available"] = bool(dates)
    return {"indicators": [meta], "default": INDICATOR_ID,
            "root": str(indicators_root())}


def list_dates() -> Dict[str, Any]:
    try:
        d = _dp_reports_dir()
    except DailyIndicatorUnavailable:
        return {"indicator": INDICATOR_ID, "dates": []}
    out = [{"date": dt, "slots": 1} for dt, _p, _rep in _dp_report_files(d)]
    return {"indicator": INDICATOR_ID, "dates": out}


def load_report(date: Optional[str] = None) -> Dict[str, Any]:
    # 参数校验先于目录/文件检查：非法日期在任何情况下都是 400，而不是 404
    if date and not valid_date(date):
        raise DailyIndicatorError("date 需为有效日期 YYYY-MM-DD")
    d = _dp_reports_dir()
    if date:
        p = d / f"double_pullback_{date}.json"
        if not p.is_file():
            raise DailyIndicatorUnavailable(f"缺少数据文件：{p.name}")
        rep = _dp_report_ok(p, date)
        if rep is None:
            raise DailyIndicatorUnavailable("双回踩日报版本过旧或与日期不一致（旧报告已隐藏）")
    else:
        found = _dp_latest_valid(d)
        if not found:
            raise DailyIndicatorUnavailable("双回踩日报版本过旧或尚未发布有效版本（旧报告已隐藏）")
        _date, _p, rep = found
    rep = dict(rep)
    rep.setdefault("indicator", INDICATOR_ID)
    return rep


def load_diagnosis(date: str) -> Optional[Dict[str, Any]]:
    if not valid_date(date):
        raise DailyIndicatorError("date 需为有效日期 YYYY-MM-DD")
    d = _dp_reports_dir()
    rep_path = d / f"double_pullback_{date}.json"
    rep_ok = _dp_report_ok(rep_path, date) if rep_path.is_file() else None
    if rep_ok is None:
        raise DailyIndicatorUnavailable(
            f"{date} 缺少合格日报或在市数，无法校验个股诊断")
    expected_universe = rep_ok.get("universe_count")
    p = d / f"diagnosis_{date}.json"
    if not p.is_file():
        return None
    diag = _dp_diag_ok(p, date, expected_universe)
    return diag if diag is not None else None


def search_stock(date: Optional[str], query: str) -> Dict[str, Any]:
    query = str(query or "").strip()
    if not query:
        raise DailyIndicatorError("缺少 code/查询内容")
    if not date:
        latest = load_report(None)
        date = str(latest.get("asof_date") or "")
        if not valid_date(date):
            raise DailyIndicatorUnavailable("latest.json 缺少 asof_date")
    diag = load_diagnosis(date)
    if diag is None:
        raise DailyIndicatorUnavailable(f"{date} 暂无个股诊断文件（仅保留最近若干交易日）")
    stocks = diag.get("stocks") or {}
    norm = re.sub(r"\s+", "", query).upper()
    code6 = norm.split(".")[0]
    exact = None
    if norm in stocks:
        exact = norm
    elif "." not in norm:
        for c in stocks:
            if c.startswith(code6 + "."):
                exact = c
                break
    if exact:
        rec = dict(stocks[exact] or {})
        rec.update({"code": exact, "date": date})
        return {"ok": True, "indicator": INDICATOR_ID, "date": date,
                "query": query, "match": rec, "matches": []}

    def _nn(s: str) -> str:
        return re.sub(r"[\s*＊]", "", str(s or "")).upper()

    nq = _nn(norm)
    matches = []
    for c, rec in stocks.items():
        nm = str((rec or {}).get("name") or "")
        if norm in c.upper() or (nq and nq in _nn(nm)):
            matches.append({"code": c, "name": nm,
                            "stage": (rec or {}).get("stage"),
                            "group": (rec or {}).get("group"),
                            "failed": (rec or {}).get("failed") or []})
    matches.sort(key=lambda x: x["code"])
    return {"ok": True, "indicator": INDICATOR_ID, "date": date,
            "query": query, "match": None, "matches": matches[:30]}


def _md_price(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _md_pct(v) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _md_ratio(v) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _md_h(v) -> str:
    try:
        return f"{float(v):.4f}"
    except (TypeError, ValueError):
        return "—"


def _render_dp_markdown(rep: Dict[str, Any]) -> str:
    """与主仓 app/double_pullback/report.py 的 render_markdown 逐字节一致。"""
    date = rep.get("asof_date") or ""
    c = rep.get("counts") or {}
    den = rep.get("density") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩 {date}",
        "",
        f"> {date} · 日终 · 规则版本 {rep.get('rules_version') or ''} · "
        f"生成 {rep.get('generated_at_bjt') or ''}",
        "",
        "## 一、全市场概览",
        "",
        f"- 全市场在市 A 股（密度分母）：{rep.get('universe_count', 0):,} 只",
        f"- 今日新增 B 预警：{c.get('new_warnings_today', 0)} 只",
        f"- 持续观察：{c.get('observing', 0)} 只（其中今日新增观察 "
        f"{c.get('observing', 0) - c.get('observing_continued', 0)} 只）",
        f"- 首次 RQ：{c.get('first_rq_total', 0)} 只"
        f"（主组 {c.get('first_rq_main', 0)} / 对照组 {c.get('first_rq_control', 0)}"
        + (f" / 待分组 {c.get('first_rq_pending', 0)}" if c.get("first_rq_pending") else "")
        + "）",
        f"- 今日失效：{c.get('invalid_today', 0)} 只；今日过期：{c.get('expired_today', 0)} 只"
        + (f"；前高剔除：{c.get('filtered_prior_high_today', 0)} 只"
           if c.get("filtered_prior_high_today") else ""),
        "",
        "## 二、五日预警密度",
        "",
    ]
    if den.get("ok"):
        lines.append(
            f"- 五日窗口：{'、'.join(den.get('window') or [])}")
        lines.append(
            f"- 五日新增：{den.get('new_warnings_5d', 0)} 只 / 分母 {den.get('denominator', 0):,} 只"
            f" = **{float(den.get('density') or 0) * 100:.4f}%**"
            f"（阈值 1%，对应 {den.get('threshold_count')} 只）")
    else:
        lines.append(f"- 五日密度：{den.get('reason') or '不可用'}")
    lines.append("")

    def _table(title: str, rows: list):
        lines.append(f"## {title}")
        lines.append("")
        if not rows:
            lines.append("（无）")
            lines.append("")
            return
        headers = ["股票", "代码", "B 预警日", "L2", "第一次回撤", "第二次回撤",
                   "量比1/2", "红柱谷底1→2", "触发依据"]
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in rows:
            lines.append(
                f"| {r.get('name') or ''} | {r.get('code') or ''} | "
                f"{r.get('warning_date') or ''} | {_md_price(r.get('l2'))} | "
                f"{_md_pct(r.get('retrace1'))} | {_md_pct(r.get('retrace2'))} | "
                f"{_md_ratio(r.get('vol_ratio1'))}/{_md_ratio(r.get('vol_ratio2'))} | "
                f"{_md_h(r.get('hist_min1'))}→{_md_h(r.get('hist_min2'))} | "
                f"{r.get('basis') or ''} |")
        lines.append("")

    g = rep.get("groups") or {}
    _table("三、首次 RQ · 主组", g.get("first_rq_main") or [])
    _table("四、首次 RQ · 对照组", g.get("first_rq_control") or [])
    if g.get("first_rq_pending"):
        _table("五、首次 RQ · 待分组（缺数据暂停）", g.get("first_rq_pending") or [])
    _table("六、今日新增 B 预警", g.get("new_warnings") or [])
    _table("七、持续观察名单", g.get("observing") or [])
    _table("八、今日失效", g.get("invalid_today") or [])
    _table("九、今日过期", g.get("expired_today") or [])
    if g.get("filtered_today"):
        _table("十、前高剔除（不计入新增预警/密度）", g.get("filtered_today") or [])
    lines.extend([
        "---",
        "",
        rep.get("data_source_note") or "",
        "",
        "首版仅覆盖 B 预警、观察、首次 RQ 与分组；不包含模拟买卖、资金轮转、收益回测与自动下单。",
        "",
    ])
    return "\n".join(lines)


def report_markdown(date: Optional[str] = None) -> str:
    if date and not valid_date(date):
        raise DailyIndicatorError("date 需为有效日期 YYYY-MM-DD")
    d = _dp_reports_dir()
    if date:
        target_date = date
    else:
        found = _dp_latest_valid(d)
        if not found:
            raise DailyIndicatorUnavailable("双回踩日报版本过旧或尚未发布有效版本（旧报告已隐藏）")
        target_date = found[0]
    rep = _dp_report_ok(d / f"double_pullback_{target_date}.json", target_date)
    if rep is None:
        raise DailyIndicatorUnavailable("双回踩日报版本过旧或与日期不一致（旧报告已隐藏）")
    # 以合格 JSON 为准重新渲染，旧版/被替换的 md 文件不会进入下载
    return _render_dp_markdown(rep)
