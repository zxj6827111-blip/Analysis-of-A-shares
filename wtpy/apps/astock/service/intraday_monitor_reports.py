# -*- coding: utf-8 -*-
"""30分钟监控报告只读适配层（工作台共享目录只读，不重复计算/推送）。"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PREMARKET_RE = re.compile(r"^premarket_(\d{4}-\d{2}-\d{2})\.json$")
SNAPSHOT_RE = re.compile(r"^snapshot_(\d{4}-\d{2}-\d{2})_(\d{4})\.json$")
INDICATOR_ID = "double_pullback_intraday"
INDICATOR_NAME = "底部红柱双回踩·30分钟监控"
REPORT_REVISION = "20261223-v2-r1"
PRE_SLOT = "PRE"
TIMES = ("10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00")
TIME_TO_CODE = {t: t.replace(":", "") for t in TIMES}
CODE_TO_TIME = {v: k for k, v in TIME_TO_CODE.items()}
SCHEMA_PREMARKET = "double_pullback_intraday_premarket_v1"
SCHEMA_SNAPSHOT = "double_pullback_intraday_snapshot_v1"
GRADE_ORDER = {"A": 0, "D": 1, "B": 2, "C": 3, "待核": 4, "E": 5}
INDICATOR_META = {
    "id": INDICATOR_ID, "name": INDICATOR_NAME,
    "frequency": "盘前 + 10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00",
    "description": "盘前价格区间/量上限 + 盘中 A/D/B/C/待核/E 观察意见；不含模拟交易与自动下单",
}


class IntradayError(ValueError):
    """参数/路径错误（400）。"""


class IntradayUnavailable(FileNotFoundError):
    """共享目录或报告不存在（404/503）。"""


def valid_date(s) -> bool:
    s = str(s or "")
    if not DATE_RE.match(s):
        return False
    try:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d") == s
    except ValueError:
        return False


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


def intraday_dir() -> Path:
    env = os.environ.get("ASTOCK_DP_INTRADAY_DIR", "").strip()
    if env:
        return Path(env)
    return indicators_root() / "double_pullback" / "intraday"


def reports_dir() -> Path:
    d = intraday_dir() / "reports"
    if not d.is_dir():
        raise IntradayUnavailable(f"30分钟监控报告目录不存在：{d}")
    return d


def _read_obj(path: Path):
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def report_ok(path: Path, date: Optional[str] = None, slot: Optional[str] = None):
    obj = _read_obj(path)
    if not obj:
        return None
    if str(obj.get("report_revision") or "") != REPORT_REVISION:
        return None
    if str(obj.get("indicator_id") or "") != INDICATOR_ID:
        return None
    if str(obj.get("status") or "") != "ok":
        return None
    d = str(obj.get("asof_date") or "")
    if not valid_date(d):
        return None
    if date is not None and d != date:
        return None
    s = slot or (PRE_SLOT if obj.get("schema") == SCHEMA_PREMARKET else "")
    if s == PRE_SLOT:
        if obj.get("schema") != SCHEMA_PREMARKET or obj.get("session") != "PREMARKET":
            return None
    else:
        tm = CODE_TO_TIME.get(s) or (s if s in TIMES else "")
        if not tm or obj.get("schema") != SCHEMA_SNAPSHOT:
            return None
        if str(obj.get("asof_time") or "") != tm:
            return None
    return obj


def valid_slots(d: Path, date: str) -> List[dict]:
    out = []
    pp = d / f"premarket_{date}.json"
    if pp.is_file() and report_ok(pp, date, PRE_SLOT):
        out.append({"slot": PRE_SLOT, "hhmm": "0000", "session": "PREMARKET",
                    "time": PRE_SLOT, "label": "盘前", "file": pp.name})
    for tm in TIMES:
        code = TIME_TO_CODE[tm]
        sp = d / f"snapshot_{date}_{code}.json"
        if sp.is_file() and report_ok(sp, date, code):
            out.append({"slot": code, "hhmm": code, "session": "INTRADAY",
                        "time": tm, "label": tm, "file": sp.name})
    return out


def valid_dates(d: Path) -> List[str]:
    dates = set()
    for p in d.glob("premarket_????-??-??.json"):
        m = PREMARKET_RE.match(p.name)
        if m and report_ok(p, m.group(1), PRE_SLOT):
            dates.add(m.group(1))
    for p in d.glob("snapshot_????-??-??_????.json"):
        m = SNAPSHOT_RE.match(p.name)
        if m and report_ok(p, m.group(1), m.group(2)):
            dates.add(m.group(1))
    return sorted(dates, reverse=True)


def latest_valid(d: Path):
    dates = valid_dates(d)
    if not dates:
        return None
    date = dates[0]
    for tm in reversed(TIMES):
        code = TIME_TO_CODE[tm]
        p = d / f"snapshot_{date}_{code}.json"
        rep = report_ok(p, date, code)
        if rep:
            return date, code, p, rep
    p = d / f"premarket_{date}.json"
    rep = report_ok(p, date, PRE_SLOT)
    if rep:
        return date, PRE_SLOT, p, rep
    return None


def list_indicators() -> Dict[str, Any]:
    try:
        dates = valid_dates(reports_dir())
    except IntradayUnavailable:
        dates = []
    meta = dict(INDICATOR_META)
    meta["dates_count"] = len(dates)
    meta["latest_date"] = dates[0] if dates else None
    meta["available"] = bool(dates)
    return {"indicator": meta}


def list_dates() -> Dict[str, Any]:
    try:
        d = reports_dir()
    except IntradayUnavailable:
        return {"indicator": INDICATOR_ID, "dates": []}
    out = [{"date": dt, "slots": len(valid_slots(d, dt))} for dt in valid_dates(d)]
    return {"indicator": INDICATOR_ID, "dates": out}


def _slot_arg(slot: str) -> str:
    raw = str(slot or "").strip()
    if not raw:
        return ""
    if raw.upper() == PRE_SLOT:
        return PRE_SLOT
    if raw in TIMES:
        return TIME_TO_CODE[raw]
    if raw in CODE_TO_TIME:
        return raw
    raise IntradayError("slot 需为 PRE 或 10:00/1030 等检查时点")


def list_slots(date: str) -> Dict[str, Any]:
    if not valid_date(date):
        raise IntradayError("date 需为有效日期 YYYY-MM-DD")
    try:
        d = reports_dir()
    except IntradayUnavailable:
        return {"date": date, "indicator": INDICATOR_ID, "slots": []}
    return {"date": date, "indicator": INDICATOR_ID, "slots": valid_slots(d, date)}


def load_report(date: Optional[str] = None, slot: Optional[str] = None) -> Dict[str, Any]:
    if date and not valid_date(date):
        raise IntradayError("date 需为有效日期 YYYY-MM-DD")
    d = reports_dir()
    if not date:
        found = latest_valid(d)
        if not found:
            raise IntradayUnavailable("尚无有效的30分钟监控报告")
        date, s, _p, rep = found
    else:
        s = _slot_arg(slot)
        if not s:
            valid = valid_slots(d, date)
            if not valid:
                raise IntradayUnavailable(f"缺少 {date} 的30分钟监控报告")
            s = valid[-1]["slot"]
        p = (d / f"premarket_{date}.json" if s == PRE_SLOT
             else d / f"snapshot_{date}_{s}.json")
        rep = report_ok(p, date, s)
        if rep is None:
            raise IntradayUnavailable(f"缺少或不合格的30分钟监控报告：{p.name}")
    rep = dict(rep)
    rep["indicator"] = INDICATOR_ID
    rep["slot"] = s
    return rep


def search_stock(date: Optional[str], slot: Optional[str], query: str) -> Dict[str, Any]:
    query = str(query or "").strip()
    if not query:
        raise IntradayError("缺少 code/查询内容")
    rep = load_report(date, slot)
    date = str(rep.get("asof_date") or "")
    s = str(rep.get("slot") or "")
    rows = rep.get("rows") or []
    norm = re.sub(r"\s+", "", query).upper()
    code6 = norm.split(".")[0]
    exact = None
    for r in rows:
        c = str(r.get("code") or "")
        if norm == c.upper() or ("." not in norm and c.split(".")[0] == code6):
            exact = r
            break
    if exact is not None:
        rec = dict(exact)
        rec.update({"date": date, "slot": s})
        return {"ok": True, "indicator": INDICATOR_ID, "date": date, "slot": s,
                "query": query, "match": rec, "matches": []}

    def _nn(x: str) -> str:
        return re.sub(r"[\s*＊]", "", str(x or "")).upper()

    nq = _nn(norm)
    matches = []
    for r in rows:
        c = str(r.get("code") or "")
        nm = str(r.get("name") or "")
        if norm in c.upper() or (nq and nq in _nn(nm)):
            matches.append({"code": c, "name": nm, "grade": r.get("grade"),
                            "grade_change": r.get("grade_change"),
                            "advice": r.get("advice")})
    matches.sort(key=lambda x: x["code"])
    return {"ok": True, "indicator": INDICATOR_ID, "date": date, "slot": s,
            "query": query, "match": None, "matches": matches[:30]}


def _fmt_price(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_vol(v) -> str:
    try:
        return f"{float(v):,.1f}"
    except (TypeError, ValueError):
        return "—"


def _render_premarket(rep: dict) -> str:
    date = rep.get("asof_date") or ""
    c = rep.get("counts") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩·30分钟盘前 {date}", "",
        f"> 目标交易日 {date} · 基于 {rep.get('source_daily_date') or '—'} 收盘 · "
        f"规则版本 {rep.get('rules_version') or ''} · 生成 {rep.get('generated_at_bjt') or ''}", "",
        "## 一、盘前概览", "",
        f"- 昨日收盘后仍有效且未首次触发的日线 B 预警：{c.get('candidates', 0)} 只",
        f"- 无可行收盘价：{c.get('no_feasible_price', 0)} 只；量上限不为正：{c.get('no_volume_cap', 0)} 只",
        f"- 可继续监控：{c.get('monitorable', 0)} 只", "",
        "## 二、可继续监控（盘前区间与全天量上限）", "",
    ]
    rows = [r for r in (rep.get("rows") or []) if r.get("monitorable")]
    if not rows:
        lines.extend(["（无）", ""])
    else:
        lines.append("| 代码 | 简称 | 行业 | B预警日 | 收盘区间（元） | 量上限（手） | L2（元） | 剩余日数 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | ---: |")
        for r in rows:
            lines.append(
                f"| {r.get('code') or ''} | {r.get('name') or ''} | {r.get('industry') or '—'} | "
                f"{r.get('warning_date') or ''} | {_fmt_price(r.get('price_lower'))} 至 "
                f"{_fmt_price(r.get('price_upper'))} | {_fmt_vol(r.get('volume_cap_hands'))} | "
                f"{_fmt_price(r.get('l2'))} | {r.get('remaining_days') or 0} |")
        lines.append("")
    lines.extend([
        "## 三、口径与说明", "",
        "- 价格下限 = max(L2, 1.02 × S19 ÷ 18.98) 向上取至 0.01 元；价格上限 = min(S4 ÷ 4, 前 15 日最高价) 向下取至 0.01 元。",
        "- 全天量上限 = t−12 至 t−3 的日均成交量 × 3 − t−2 成交量 − t−1 成交量（手，保留完整精度）。",
        "- 价格区间已与当日涨跌停可成交范围取交集；剩余日数含拟监控当天。",
        "- 盘中只做观察意见，不提前成交、不改变持仓；收盘仍按日线规则确认失效与首次 RQ。", "",
        "本报告为研究模拟口径，不构成投资建议。", "",
    ])
    return "\n".join(lines)


def _render_snapshot(rep: dict) -> str:
    date = rep.get("asof_date") or ""
    tm = rep.get("asof_time") or ""
    c = rep.get("counts") or {}
    lines = [
        f"# 生存者日报｜底部红柱双回踩·30分钟监控 {date} {tm}", "",
        f"> {date} {tm} · 规则版本 {rep.get('rules_version') or ''} · 生成 {rep.get('generated_at_bjt') or ''}", "",
        "## 一、盘中概览", "",
        f"- 监控对象：{c.get('total', 0)} 只（可继续监控 {c.get('monitorable', 0)} 只）",
        f"- 等级分布：A {c.get('A', 0)} / D {c.get('D', 0)} / B {c.get('B', 0)} / "
        f"C {c.get('C', 0)} / 待核 {c.get('pending', 0)} / E {c.get('E', 0)}",
        f"- 等级变化：{c.get('grade_changes', 0)} 只", "",
        "## 二、明细", "",
    ]
    rows = rep.get("rows") or []
    if not rows:
        lines.extend(["（无）", ""])
    else:
        lines.append("| 等级 | 变化 | 代码 | 简称 | 收盘 | 收盘区间 | 累计量（手） | 量上限（手） | 预计全天（手） | 风险/缺项 | 下次检查 |")
        lines.append("| --- | --- | --- | --- | ---: | --- | ---: | ---: | ---: | --- | --- |")
        for r in sorted(rows, key=lambda x: (GRADE_ORDER.get(x.get("grade"), 9),
                                            -float(x.get("remaining_days") or 0),
                                            str(x.get("code") or ""))):
            issue = "；".join((r.get("risk_reasons") or []) + (r.get("missing_items") or [])) or "—"
            lines.append(
                f"| {r.get('grade') or '—'} | {r.get('grade_change') or '—'} | "
                f"{r.get('code') or ''} | {r.get('name') or ''} | {_fmt_price(r.get('close'))} | "
                f"{_fmt_price(r.get('price_lower'))} 至 {_fmt_price(r.get('price_upper'))} | "
                f"{_fmt_vol(r.get('cum_volume_hands'))} | {_fmt_vol(r.get('volume_cap_hands'))} | "
                f"{_fmt_vol(r.get('estimated_full_day_volume_hands'))} | {issue} | "
                f"{r.get('next_check') or '—'} |")
        lines.append("")
    lines.extend([
        "## 三、口径与说明", "",
        "- 每次只用已完成的 30 分钟线；等级按 E > D > A > B > C 从上到下取首个符合项。",
        "- E：无可行收盘价、量上限不为正，或实际累计量已超过上限；D：本根曾跌破 L2、放量下跌或暂算日线红柱已消失；"
        "A：收盘在区间内、预计全天量不超上限且价格结构/30分钟柱值/分时均价三项同时满足；其余为 B/C。",
        "- 盘中评级只调整观察顺序，不提前成交、不改变持仓；收盘仍按日线规则确认失效与首次 RQ。", "",
        "本报告为研究模拟口径，不构成投资建议。", "",
    ])
    return "\n".join(lines)


def report_markdown(date: Optional[str] = None, slot: Optional[str] = None) -> str:
    rep = load_report(date, slot)
    if rep.get("schema") == SCHEMA_PREMARKET:
        return _render_premarket(rep)
    return _render_snapshot(rep)
