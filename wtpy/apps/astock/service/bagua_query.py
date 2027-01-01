# -*- coding: utf-8 -*-
"""Single-stock hexagram (卦象) query by code + date + period.

Uses the same OHLC digit-sum algorithm as backtest bagua attach:
  upper = open digit sum mod 8
  lower = close digit sum mod 8
  yao   = (high + low) digit sum mod 6

Price plane selectable:
  - raw / unadjusted: L2 unadjusted OHLC (historical default for this query tool)
  - standard_qfq / qfq: ordinary forward-adjust to snapshot end
  - asof_forward_qfq / asof: 时点动态前复权 anchored at query date (L1 formal)
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time as _bq_time
import uuid as _bq_uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date as _ymd_date, timedelta as _ymd_delta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np

from ..bagua.calculator import BaguaCalculator
from ..bagua.consensus import consensus as gua_consensus
from ..bagua.consensus import gaodao_side as _gaodao_side
from ..bagua.consensus import gua_side as _gua_side
from ..bagua.gaodao import gaodao_index
from ..config import AStockConfig
from ..data.adjustments import build_factor_series
from ..data.data_store import DataStore
from ..data.tdx_reader import DayBar, TdxDayReader
from ..data.universe import to_std_code
from ..study import (
    build_period_bars,
    day_bars_for_signals,
    day_bars_for_signals_affine,
    day_bars_to_standard_qfq,
)
from ..data.affine_adjust import build_affine_series
from .index_etf import (
    INDEX_WATCHLIST,
    classify_symbol,
    display_code as display_index_etf_code,
    list_etf_std_codes,
    load_index_etf_day_bars,
    resolve_index_etf_name,
    to_index_etf_std_code,
)
from .stock_names import display_code_with_name, resolve_stock_name

logger = logging.getLogger(__name__)


def _parse_ymd(value: Union[str, int, None]) -> int:
    if value is None or value == "":
        raise ValueError("date is required (YYYY-MM-DD or YYYYMMDD)")
    if isinstance(value, int):
        d = value
        if d < 19900101 or d > 21001231:
            raise ValueError(f"invalid date: {value}")
        return d
    s = str(value).strip().replace("/", "-")
    if "-" in s:
        parts = s.split("-")
        if len(parts) != 3:
            raise ValueError(f"invalid date: {value}")
        y, m, day = int(parts[0]), int(parts[1]), int(parts[2])
        d = y * 10000 + m * 100 + day
    else:
        digits = "".join(ch for ch in s if ch.isdigit())
        if len(digits) != 8:
            raise ValueError(f"invalid date: {value}")
        d = int(digits)
    if d < 19900101 or d > 21001231:
        raise ValueError(f"invalid date: {value}")
    return d


def _prev_month_end(ymd: int) -> int:
    """上一个月最后一天 (YYYYMMDD int)。用于月卦默认取查询月份的上一个月。"""
    y, m = ymd // 10000, (ymd // 100) % 100
    if m == 1:
        y, m = y - 1, 12
    else:
        m -= 1
    if m in (1, 3, 5, 7, 8, 10, 12):
        d = 31
    elif m in (4, 6, 9, 11):
        d = 30
    else:
        d = 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28
    return y * 10000 + m * 100 + d


# 导出伪周期键：跨月周的第二组月卦。仅用于行管道按组取数，底层聚合
# 经 _agg_period 映射回真实周期名（build_period_bars 只认 DAY/WEEK/MONTH）。
_EXPORT_MONTH2_KEY = "MONTH2"


def _agg_period(per: str) -> str:
    """伪周期键 -> 真实聚合周期；MONTH2 与 MONTH 同为自然月聚合口径。"""
    return "MONTH" if per == _EXPORT_MONTH2_KEY else per


def _parse_open_dates(open_dates: Optional[Sequence[int]]) -> List[int]:
    """规范化交易日历开市日序列（升序去重 int）；空/非法返回 []。"""
    if open_dates is None:
        return []
    try:
        return sorted({int(x) for x in open_dates})
    except (TypeError, ValueError):
        return []


def _next_open_after(open_dates: Optional[Sequence[int]], asof: int) -> Optional[int]:
    """严格晚于查询日的第一个开市日 YYYYMMDD；日历不可判定返回 None。

    覆盖判据：日历首个开市日不晚于查询日——否则可能把只覆盖未来日期的
    缓存（如历史导出时传入前瞻日历）误当成「查询日之后首个开市日」。
    """
    od = _parse_open_dates(open_dates)
    asof_key = int(asof)
    if not od or od[0] > asof_key:
        return None
    for x in od:
        if x > asof_key:
            return x
    return None


def _target_week_monday(
    asof: int, open_dates: Optional[Sequence[int]] = None
) -> _ymd_date:
    """周报目标周的周一。

    有可用交易日历时：目标周 = 查询日之后第一个交易日所在 ISO 周（周报是
    为接下来要交易的日子做准备——周五晚/周日导出看下一交易周，节前最后
    一个交易日导出同样落到下一交易周：如 2026-12-31 周四为当周最后交易日
    （周五 1/1 元旦休市），下一交易日 2027-01-04 属 2027-W01，月卦应进入
    刚收官的 2026-12 月K）。无日历/不可判定时退化为旧的「查询日 + 3 天所在
    ISO 周」（周五晚~周日看下周，周一~周四看当周）。
    """
    nxt = _next_open_after(open_dates, asof)
    if nxt is not None:
        nd = _ymd_date(nxt // 10000, (nxt // 100) % 100, nxt % 100)
        return nd - _ymd_delta(days=nd.isoweekday() - 1)
    y, m, d = asof // 10000, (asof // 100) % 100, asof % 100
    day = _ymd_date(y, m, d) + _ymd_delta(days=3)
    return day - _ymd_delta(days=day.isoweekday() - 1)


def _trading_open_dates_for_week(cfg: Any, asof: int) -> Optional[List[int]]:
    """目标周可用的真实交易日历开市日序列（供 _month_attributions 切段）。

    目标周 = 查询日之后第一个交易日所在 ISO 周（见 ``_target_week_monday``）。
    来源优先级：
      1) ``storage_root/trade_cal_forward.json``：Tushare ``trade_cal`` 前瞻
         缓存（EOD 调度每周刷新，覆盖未来约一年）——周五晚/周末/节前最后
         交易日导出看下一交易周时只有它能知道哪几天休市（如元旦）；
      2) ``cfg.calendar_path``：历史交易日历（历史周导出/回看时用）。

    只返回**单个来源**且完整覆盖目标周（周一~周五）的序列（不跨来源合并，
    避免两份缓存之间有空洞时把「缺失」误当「休市」）；都不可用/不覆盖返回
    None，调用方退化到周一~周五近似（绝不静默停摆）。
    """
    asof_key = int(asof)
    candidates: List[List[int]] = []
    try:
        storage_root = getattr(cfg, "storage_root", None)
        if storage_root:
            from .eod_schedule import load_forward_open_dates

            od = load_forward_open_dates(Path(storage_root))
            if od:
                candidates.append([int(x) for x in od])
    except Exception as e:  # noqa: BLE001 — 日历不可读按未覆盖处理
        logger.debug("前瞻交易日历读取失败: %s", e)
    try:
        cal_path = getattr(cfg, "calendar_path", None)
        if cal_path:
            p = Path(cal_path)
            if p.exists():
                from ..data.calendar import TradeCalendar

                cal = TradeCalendar.load(p)
                if cal.dates:
                    candidates.append([int(x) for x in cal.dates])
    except Exception as e:  # noqa: BLE001
        logger.debug("历史交易日历读取失败: %s", e)
    for od in candidates:
        nxt = _next_open_after(od, asof_key)
        if nxt is None:
            continue
        nd = _ymd_date(nxt // 10000, (nxt // 100) % 100, nxt % 100)
        monday = nd - _ymd_delta(days=nd.isoweekday() - 1)
        friday_key = int((monday + _ymd_delta(days=4)).strftime("%Y%m%d"))
        if od[-1] >= friday_key:
            return od
    return None


def _month_attributions(
    asof: int, open_dates: Optional[Sequence[int]] = None
) -> List[Dict[str, Any]]:
    """周报目标周按自然月切分，返回各段月卦归属。

    目标周锚定：传入 ``open_dates``（真实交易日历开市日，见
    ``_trading_open_dates_for_week``）且可判定时 = 查询日之后第一个交易日所在
    ISO 周；未传/不可判定时退化为旧的「查询日 + 3 天所在 ISO 周」（周五晚~
    周日看下一交易周，周一~周四看当周）。目标周内交易日 D 的月卦 = D 所在
    自然月的上一自然月整月月K所起之卦，即 D 当天最近已收官的月线（跨月交界
    如 8/31 当天 8 月未结束用 2026-07 月卦，9/1 起 8 月K闭合改用 2026-08
    月卦）。切段与适用段只看交易日：日历覆盖目标周时只取历法开市日，节假日
    休市不算交易日（如 2027-01-01 元旦休市，2026-12-25 导出的目标周
    12/28~1/1 只有 12/28~12/31，单组 2026-11）；未传或日历不覆盖目标周时
    退化为旧的周一~周五近似（周末不计）。节前最后交易日导出同样看下一交易周
    （如 2026-12-31 周四导出目标周 2027-01-04~01-08，归属 2026-12 月K，不再
    停留在已结束的本周 2026-11）。月界落在周末/节假日时目标周只有一组月卦。
    每段::

        {"cast_asof": 上一自然月月末 YYYYMMDD,
         "cast_label": "YYYY-MM"（起卦月）,
         "applies_label": "8/31" 或 "9/1-9/4"（目标周内交易日区间）}

    按起卦月升序排列。周末导出时目标周次月的月K尚未收官，该组为按最新
    可得日线计算的临时卦象（meta note 注明）。
    """
    monday = _target_week_monday(asof, open_dates)
    week_last = monday + _ymd_delta(days=4)  # 周一~周五（自然周的交易日候选）
    week_first_key = int(monday.strftime("%Y%m%d"))
    week_last_key = int(week_last.strftime("%Y%m%d"))
    days: Optional[List[Any]] = None
    od = _parse_open_dates(open_dates)
    # 覆盖判据：日历首日不晚于周一、末日不早于周五（候选交易日全在
    # 周一~周五，A 股周末不交易）。不覆盖 → 退化旧口径。
    if od and od[0] <= week_first_key and od[-1] >= week_last_key:
        days = [
            _ymd_date(x // 10000, (x // 100) % 100, x % 100)
            for x in od
            if week_first_key <= x <= week_last_key
        ]
        if not days:
            days = None  # 整周休市：退回旧口径保证仍有归属，不返回空列表
    if days is None:
        days = [monday + _ymd_delta(days=i) for i in range(5)]
    attrs: List[Dict[str, Any]] = []
    i = 0
    while i < len(days):
        seg_start = days[i]
        j = i
        while (
            j + 1 < len(days)
            and days[j + 1].year == seg_start.year
            and days[j + 1].month == seg_start.month
        ):
            j += 1
        seg_end = days[j]
        cast_asof = _prev_month_end(
            seg_start.year * 10000 + seg_start.month * 100 + 1
        )
        if seg_start == seg_end:
            applies = f"{seg_start.month}/{seg_start.day}"
        else:
            applies = f"{seg_start.month}/{seg_start.day}-{seg_end.month}/{seg_end.day}"
        attrs.append(
            {
                "cast_asof": cast_asof,
                "cast_label": f"{cast_asof // 10000:04d}-{(cast_asof // 100) % 100:02d}",
                "applies_label": applies,
            }
        )
        i = j + 1
    return attrs


def normalize_period(period: Optional[str]) -> str:
    p = (period or "DAY").strip().upper()
    if p in ("DAY", "D", "1D", "日", "日线", "按日"):
        return "DAY"
    if p in ("WEEK", "W", "1W", "周", "周线", "按周"):
        return "WEEK"
    if p in ("MONTH", "M", "1M", "月", "月线", "按月"):
        return "MONTH"
    raise ValueError("period must be DAY, WEEK, or MONTH")


def normalize_adjust_mode(mode: Optional[str]) -> str:
    """Return canonical: raw | tdx_front | tushare_qfq | standard_qfq | asof_forward_qfq."""
    m = (mode or "tushare_qfq").strip().lower()
    if m in ("raw", "unadjusted", "none", "未复权", "不复权"):
        return "raw"
    if m in ("tdx_front", "tdxquant_front", "通达信前复权"):
        return "tdx_front"
    if m in ("tushare_qfq", "ts_qfq", "tushare前复权"):
        return "tushare_qfq"
    if m in ("standard_qfq", "qfq", "ordinary_qfq", "forward", "前复权", "普通前复权"):
        return "standard_qfq"
    if m in (
        "asof_forward_qfq",
        "asof",
        "asof_qfq",
        "dynamic_qfq",
        "pit_forward",
        "时点前复权",
        "动态前复权",
    ):
        return "asof_forward_qfq"
    raise ValueError(
        "adjust must be raw | tdx_front (通达信前复权) | tushare_qfq (Tushare前复权) "
        "| standard_qfq (普通前复权) | asof_forward_qfq (时点前复权)"
    )


def normalize_query_code(raw: str) -> str:
    """Accept 600000 / sh600000 / SSE.STK.600000 / BSE.STK.920001 -> WonderTrader std code.

    Index/ETF codes (sh000001 上证指数, sh510300 ETF, sz399001 深证成指,
    sz159915 ETF) map to SSE.IDX.* / SZSE.IDX.* / SSE.ETF.* / SZSE.ETF.*.
    北交所股票（BSE.STK.920001 / bj430047 / 92xxxx）归一 BSE.STK.*。
    """
    t = (raw or "").strip()
    if not t:
        raise ValueError("code is required")
    t = t.split()[0].split("　")[0]
    if t.startswith(("SSE.", "SZSE.", "BSE.")):
        return t
    idx_etf = to_index_etf_std_code(t)
    if idx_etf:
        return idx_etf
    # Stock ts_code form: 600000.SH / 000001.SZ / 920001.BJ (exchange is
    # explicit, so 000001.SZ resolves to the stock, not the index).
    m = re.match(r"^(\d{6})\.(SH|SZ|BJ)$", t, re.IGNORECASE)
    if m:
        return {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}[m.group(2).upper()] + f".STK.{m.group(1)}"
    return to_std_code(t)


def display_code(std_code: str) -> str:
    if std_code.startswith("SSE.STK."):
        return "sh" + std_code.split(".")[-1]
    if std_code.startswith("SZSE.STK."):
        return "sz" + std_code.split(".")[-1]
    if std_code.startswith("BSE.STK."):
        return "bj" + std_code.split(".")[-1]
    return display_index_etf_code(std_code)


def load_day_bars(cfg: AStockConfig, std_code: str) -> List[DayBar]:
    store = DataStore(cfg.storage_root)
    try:
        return store.load_symbol(std_code)
    except FileNotFoundError:
        pass
    reader = TdxDayReader(cfg.tdx_root)
    raw = ("sh" if std_code.startswith("SSE") else "sz") + std_code.split(".")[-1]
    bars, _ = reader.read(raw)
    if not bars:
        raise FileNotFoundError(f"no bars for {std_code}")
    return list(bars)


def _symbol_variants(symbol: str) -> List[str]:
    """SSE.STK.600000 / 600000.SH / sh600000 / 600000 等格式互转。"""
    from ..data.repository import MarketDataRepository

    return MarketDataRepository._symbol_variants(symbol)


class SourceDisabledError(ValueError):
    """A price plane was disabled by the Tushare-only data policy."""


def _source_match_pairs(source_key: str) -> List[Tuple[str, str]]:
    """Map UI adjust key to warehouse (source, adjustment) pairs, priority order.

    Tushare-only policy (tushare_only_v1):
      raw        -> formal L2 (internal/composite_none) first; the latest
                    complete tushare/none is the bootstrap fallback
      tushare_qfq -> formal L1 (internal/composite_tushare_factor_qfq) first;
                     without a formal pair the bootstrap fallback is the
                     read-only native tushare/qfq set; the legacy internal
                     tushare_factor_qfq derived set is no longer readable
      tdx_front  -> DISABLED: explicit requests raise SourceDisabledError
    """
    if source_key == "tdx_front":
        raise SourceDisabledError(
            "tdx_front 已停用：系统已切换为 Tushare-only 数据策略，不再提供"
            "通达信前复权数据面。请使用 tushare_qfq（正式 L1 前复权）或 raw"
            "（正式 L2 未复权）。"
        )
    if source_key == "tushare_qfq":
        # 正式 L1 优先；无正式面对时 bootstrap 只读后备为原生 tushare/qfq
        # （旧 internal/tushare_factor_qfq 派生集已不可读）
        return [
            ("internal", "composite_tushare_factor_qfq"),
            ("tushare", "qfq"),
        ]
    if source_key == "raw":
        # 未复权：与回测 L2 一致，正式 L2 优先，bootstrap 后备为完整 tushare/none
        return [
            ("internal", "composite_none"),
            ("tushare", "none"),
        ]
    raise ValueError(f"unsupported dataset source_key: {source_key}")


def _find_symbol_rec(manifest, std_code: str):
    """Locate symbol record with a readable blob (ok preferred)."""
    variants = set(_symbol_variants(std_code))
    ok_rec = None
    any_rec = None
    for r in manifest.symbols:
        if r.symbol not in variants or not r.blob_sha256:
            continue
        if r.quality == "ok":
            ok_rec = r
            break
        if any_rec is None:
            any_rec = r
    return ok_rec or any_rec


def _bars_from_blob(store, blob_sha256: str) -> List[DayBar]:
    arr = store.load_bars(blob_sha256)
    dates = arr["trade_date"]
    bars: List[DayBar] = []
    for i in range(len(dates)):
        bars.append(
            DayBar(
                date=int(dates[i]),
                open=float(arr["open"][i]),
                high=float(arr["high"][i]),
                low=float(arr["low"][i]),
                close=float(arr["close"][i]),
                amount=float(arr["amount"][i]),
                volume=float(arr["volume"][i]),
            )
        )
    if len(bars) > 1 and bars[0].date > bars[-1].date:
        bars.reverse()
    return bars


def load_day_bars_for_plane(
    cfg: AStockConfig,
    std_code: str,
    plane: str,
    *,
    asof: Optional[int] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    session: Optional["BaguaPlaneSession"] = None,
) -> Tuple[List[DayBar], Dict[str, Any]]:
    """Load day bars for bagua price plane (shared by query + backtest).

    plane: raw | tdx_front | tushare_qfq
    Returns (bars, meta). For raw, prefers warehouse none sets then legacy day files.
    Optional start/end trim the series after load.

    Pass a shared ``BaguaPlaneSession`` from full-universe backtests so
    manifests are listed once (avoids per-symbol full-warehouse scans).
    """
    key = normalize_adjust_mode(plane)
    if key == "tdx_front":
        raise SourceDisabledError(
            "tdx_front 已停用：系统已切换为 Tushare-only 数据策略。"
            "请使用 tushare_qfq 或 raw。"
        )
    if key not in ("raw", "tushare_qfq"):
        raise ValueError(f"unsupported bagua price plane: {plane}")
    try:
        if session is not None:
            bars, meta = session.load_symbol(std_code, asof=asof)
        else:
            bars, meta = _load_dataset_bars(cfg, std_code, key, asof=asof)
    except FileNotFoundError:
        if key != "raw":
            raise
        bars = load_day_bars(cfg, std_code)
        meta = {
            "dataset_id": None,
            "dataset_source": "legacy_tdx_day",
            "dataset_adjustment": "none",
            "dataset_status": "legacy",
            "legacy_fallback": True,
        }
    if start is not None or end is not None:
        lo = int(start) if start is not None else 0
        hi = int(end) if end is not None else 10**9
        bars = [b for b in bars if lo <= int(b.date) <= hi]
    return bars, meta


@dataclass
class BaguaSymbolResolution:
    """单次符号解析的产物（load_symbol 的 resolve 阶段结果）。

    保存选中的 manifest/record 与 asof 相关的覆盖信息。materialize_key
    相同的两个解析（例如同一次导出里 WEEK 与 MONTH 命中同一数据集代次、
    同一符号、同一 blob）可以共享同一份完整 DayBar 物化——多周期导出
    借此把每股 2 次仓库加载降为 1 次；键含 manifest_sha256，consolidation
    换代后新旧代次不会互相串数据（point-in-time 语义保持）。
    """

    manifest: Any
    record: Any
    covers_asof: bool
    effective_first: int
    effective_last: int
    candidate_count: int
    std_code: str = ""

    @property
    def materialize_key(self) -> tuple:
        m = self.manifest
        return (
            m.dataset_id,
            getattr(m, "manifest_sha256", "") or "",
            self.record.symbol,
            getattr(self.record, "blob_sha256", "") or "",
        )


class BaguaPlaneSession:
    """One-shot warehouse index for multi-symbol bagua plane loads.

    Built once per backtest bagua phase: lists matching manifests, builds
    per-manifest symbol indexes, and serves per-code blob loads without
    re-scanning the entire data root for every stock (full-A freeze fix).

    Tushare-only policy: candidates are restricted to the product role's
    dataset families, short-window orphan surfaces are ineligible, and the
    formal L1/L2 product pair is preferred. ``bootstrap_fallback`` in the
    returned meta marks datasets that are NOT the current formal surface
    (quick/read-only fallback only).
    """

    def __init__(self, cfg: AStockConfig, source_key: str):
        from ..data.dataset_store import DatasetStore
        from ..data.repository import MarketDataRepository

        self.source_key = normalize_adjust_mode(source_key)
        if self.source_key == "tdx_front":
            raise SourceDisabledError(
                "tdx_front 已停用：系统已切换为 Tushare-only 数据策略。"
                "请使用 tushare_qfq 或 raw。"
            )
        if self.source_key not in ("raw", "tushare_qfq"):
            raise ValueError(f"unsupported bagua price plane: {source_key}")
        md_root = getattr(cfg, "market_data_root", None)
        if not md_root or not Path(md_root).exists():
            raise FileNotFoundError(f"market data root not found: {md_root}")
        self.store = DatasetStore(md_root)
        self.repo = MarketDataRepository(self.store)
        self.match_pairs = _source_match_pairs(self.source_key)
        self.pair_rank = {pair: idx for idx, pair in enumerate(self.match_pairs)}
        self.status_rank = {"ready": 3, "partial": 2, "building": 1, "failed": 0}
        # list of (manifest, symbol_index dict, pair_priority)
        self._indexed: List[Tuple[Any, Dict[str, Any], int]] = []
        # per-manifest history signals (computed once in _build_index, reused
        # by every _score call — avoids an O(N) scan + np.median per symbol)
        self._manifest_sig: Dict[str, Any] = {}
        self._saw_any_pair = False
        # current formal product surface (Tushare-only), if any
        self.formal_l1_id: Optional[str] = None
        self.formal_l2_id: Optional[str] = None
        try:
            from ..data.tushare_product import resolve_active_tushare_product_pair

            # Read-only resolution: skip manifest deepcopy (100k+ symbol
            # records each) — this session never mutates the manifests.
            pair = resolve_active_tushare_product_pair(self.store, deep_copy=False)
            if pair is not None:
                self.formal_l1_id = pair.l1_dataset_id
                self.formal_l2_id = pair.l2_dataset_id
        except Exception:
            self.formal_l1_id = None
            self.formal_l2_id = None
        self._build_index()

    def _is_index_etf_surface(self, m: Any) -> bool:
        """True when a manifest's blob-bearing symbols are mainly index/ETF.

        Index/ETF symbols are synced into tushare/none surfaces of their own
        (separate from the stock full-market base). Newly listed ETFs
        legitimately start with a short window, so those fallback surfaces
        must not be dropped wholesale by the orphan-window gate.
        """
        syms = [r.symbol for r in m.symbols if r.blob_sha256]
        if not syms:
            return False
        idx_etf = sum(1 for s in syms if ".IDX." in s or ".ETF." in s)
        return idx_etf > 0 and idx_etf * 2 >= len(syms)

    def _build_index(self) -> None:
        from ..data.tushare_product import manifest_history_signals

        for mid in self.store.list_manifests():
            # Read-only indexing: reuse cached manifests (no deepcopy).
            m = self.store.load_manifest(mid, deep_copy=False)
            if m is None:
                continue
            if (m.period or "1d") not in ("1d", "", None):
                continue
            # eligibility: product candidates must be ready (partial/building/
            # failed never enter the selection chain)
            if m.status != "ready":
                continue
            pair = (m.source, m.adjustment)
            if pair not in self.pair_rank:
                continue
            formal_id = (
                self.formal_l2_id
                if self.source_key == "raw"
                else self.formal_l1_id
            )
            if formal_id:
                # Once the atomic product pair exists, only that exact
                # manifest is eligible. Same-date legacy composites or native
                # QFQ datasets must not win through row-count tie breakers.
                if m.dataset_id != formal_id:
                    # Index/ETF symbols are synced into tushare/none, never
                    # into the stock composite product pair; keep the latest
                    # ready tushare/none surface indexed on the raw plane so
                    # index/ETF queries still resolve from the warehouse.
                    if not (
                        self.source_key == "raw"
                        and pair == ("tushare", "none")
                    ):
                        continue
            else:
                # Bootstrap remains Tushare-only. Old internal composites may
                # carry local_vendor/TDX lineage and are therefore ineligible.
                bootstrap_pair = (
                    ("tushare", "none")
                    if self.source_key == "raw"
                    else ("tushare", "qfq")
                )
                if pair != bootstrap_pair:
                    continue
            # quality gate: quality_status must not be explicitly failed
            prov = getattr(m, "provenance", None) or {}
            if prov.get("quality_status") == "failed":
                continue
            sig = manifest_history_signals(m)
            self._manifest_sig[m.dataset_id] = sig
            # short-window orphan surfaces are ineligible as product
            # candidates — except tushare/none index/ETF fallback surfaces
            # (newly listed ETFs legitimately start with a short window and
            # would otherwise drop the whole fallback surface). Ready and
            # quality filters stay in force.
            is_idx_etf_fallback = (
                pair == ("tushare", "none") and self._is_index_etf_surface(m)
            )
            if sig.is_short_window and not is_idx_etf_fallback:
                continue
            self._saw_any_pair = True
            idx: Dict[str, Any] = {}
            for r in m.symbols:
                if (
                    not getattr(r, "blob_sha256", None)
                    and getattr(m, "storage_mode", "") != "overlay_v1"
                ):
                    continue
                # index all variants so lookup is O(1)
                for v in _symbol_variants(r.symbol):
                    prev = idx.get(v)
                    if prev is None:
                        idx[v] = r
                    elif getattr(r, "quality", None) == "ok" and getattr(prev, "quality", None) != "ok":
                        idx[v] = r
            # overlay_v1：把 delta-only 票（consolidation 前的新上市/首批北交所）
            # 合成 record 纳入索引——``view.delta_only_symbols()`` 只出 delta 有
            # 行情、pool 无记录的票；``merged_raw_arrays``/``qfq_arrays`` 对
            # record.blob_sha256 为空的 delta-only 票本就按 delta 行服务。
            if getattr(m, "storage_mode", "") == "overlay_v1":
                try:
                    from ..data.dataset_store import SymbolRecord
                    from ..data.overlay import OverlayView

                    _ov_view = OverlayView.for_manifest(self.store, m)
                    known = {r.symbol for r in m.symbols}
                    for sym in _ov_view.delta_only_symbols():
                        if sym in known:
                            continue
                        synth = SymbolRecord(
                            symbol=sym, blob_sha256="", quality="ok",
                        )
                        known.add(sym)
                        for v in _symbol_variants(sym):
                            idx.setdefault(v, synth)
                except Exception as _eidx:  # noqa: BLE001 — 索引增强失败不降级
                    logger = logging.getLogger(__name__)
                    logger.warning("overlay delta-only 索引扩展失败 %s: %s",
                                   m.dataset_id, _eidx)
            self._indexed.append((m, idx, self.pair_rank[pair]))
        # Scan order does NOT rank by vendor priority: freshness and history
        # depth decide within the product role (plan 8.2).
        self._indexed.sort(
            key=lambda t: (
                self.status_rank.get(t[0].status or "", -1),
                int(t[0].data_cutoff_date or 0),
                int(t[0].symbol_count or 0),
                int(t[0].row_count or 0),
                t[0].created_at or "",
            ),
            reverse=True,
        )

    def load_symbol(
        self,
        std_code: str,
        *,
        asof: Optional[int] = None,
    ) -> Tuple[List[DayBar], Dict[str, Any]]:
        """兼容入口：resolve → materialize → build_meta 三步串联。"""
        res = self.resolve_symbol(std_code, asof=asof)
        bars = self.materialize_symbol(res)
        return bars, self.build_meta(res)

    def resolve_symbol(
        self,
        std_code: str,
        *,
        asof: Optional[int] = None,
    ) -> "BaguaSymbolResolution":
        """解析符号到具体 manifest/record（纯选择，不做任何仓库 I/O 物化）。

        选择语义与拆分前的 load_symbol 完全一致：qualified 变体优先、
        正式产品面锁定、freshness/history 评分、asof 覆盖过滤。
        """
        hits: List[Tuple[Any, Any, int, bool, int, int]] = []
        variants = _symbol_variants(std_code)
        # Variant priority matters: a bare 6-digit code collides across kinds
        # (e.g. SSE.IDX.000001 上证指数 vs SZSE.STK.000001 平安银行 both map to
        # "000001"). Qualified variants (canonical / ts_code / sh-prefix forms)
        # are tried first across every dataset; only when they match nothing do
        # we fall back to the bare code, so sh000001 / 000001.SH /
        # SSE.IDX.000001 resolve to the index and never to the same-coded stock.
        qualified = [v for v in variants if not (len(v) == 6 and v.isdigit())]
        bare = [v for v in variants if len(v) == 6 and v.isdigit()]

        def _scan(variant_list) -> Tuple[List[Tuple[Any, Any, int, bool, int, int]], bool]:
            """Collect (manifest, rec, pair_rank, covers_asof, first, last) hits
            for one variant tier; return (hits, matched_any_record)."""
            found: List[Tuple[Any, Any, int, bool, int, int]] = []
            matched_any = False
            for v in variant_list:
                for m, idx, pr in self._indexed:
                    rec = idx.get(v)
                    if rec is None:
                        continue
                    matched_any = True
                    d0 = int(rec.first_date) if rec.first_date else None
                    d1 = int(rec.last_date) if rec.last_date else None
                    if d0 is not None and d1 is not None:
                        first, last = (d0, d1) if d0 <= d1 else (d1, d0)
                    else:
                        first, last = d0, d1
                    covers_asof = False
                    has_on_or_before = True
                    if asof is not None:
                        if first is not None and last is not None:
                            covers_asof = first <= asof <= last
                            has_on_or_before = first <= asof
                        elif last is not None:
                            covers_asof = last >= asof
                        elif first is not None:
                            has_on_or_before = first <= asof
                    if asof is not None and not has_on_or_before:
                        continue
                    found.append(
                        (m, rec, pr, covers_asof, int(first or 0), int(last or 0))
                    )
                if found:
                    break
            return found, matched_any

        hits, qualified_matched = _scan(qualified)
        if not hits:
            if qualified_matched:
                # The requested symbol exists in its own kind but no bar covers
                # the query date — do NOT fall back to the bare code, which
                # would resolve to a same-coded stock (e.g. 上证指数 queried
                # before its inception would return 平安银行).
                raise FileNotFoundError(
                    f"{std_code} 无 {asof} 当日或之前K线"
                    if asof is not None
                    else f"{std_code} 在 {self.source_key} 全部数据集中均无可用K线"
                )
            if qualified and classify_symbol(std_code) in ("index", "etf"):
                # 指数/ETF 带品种限定形式（SSE.IDX.*/SSE.ETF.*/sh000xxx）却在
                # 本面一条记录都没有：禁止回退到 6 位裸码——SSE.IDX.000001
                # （上证指数）会命中同码的 SZSE.STK.000001（平安银行），把个股
                # 行情当指数行情返回。交给上层走 legacy（通达信 day）/错误行。
                raise FileNotFoundError(
                    f"{std_code} 在 {self.source_key} 全部数据集中均无可用K线"
                )
            hits, _ = _scan(bare)

        if not hits:
            if not self._saw_any_pair:
                raise FileNotFoundError(
                    f"未找到 {self.source_key} 数据集，请先同步 Tushare 前复权数据"
                )
            raise FileNotFoundError(
                f"{std_code} 在 {self.source_key} 全部数据集中均无可用K线"
                + (f"（查询日 {asof}）" if asof else "")
            )

        # Formal product lock for stocks: once the atomic L1/L2 pair exists,
        # stock queries must resolve only from the formal composite. The
        # extra tushare/none surfaces indexed in _build_index exist for
        # index/ETF symbols, which are outside the composite pair.
        formal_id = (
            self.formal_l2_id if self.source_key == "raw" else self.formal_l1_id
        )
        is_index_etf = any(".IDX." in v or ".ETF." in v for v in variants)
        if formal_id and not is_index_etf:
            hits = [h for h in hits if h[0].dataset_id == formal_id]
            if not hits:
                raise FileNotFoundError(
                    f"{std_code} 在 {self.source_key} 全部数据集中均无可用K线"
                    + (f"（查询日 {asof}）" if asof else "")
                )

        def _score(item):
            m, rec, pr, covers, _first, latest = item
            cutoff = int(m.data_cutoff_date or latest or 0)
            rows = int(rec.row_count or 0)
            # history depth: median per-symbol rows (1.0 = ~1000+ rows).
            # Per-manifest signals were computed once in _build_index, so
            # scoring never re-scans the manifest symbol records.
            sig = self._manifest_sig.get(m.dataset_id)
            med = float(sig.median_rows) if sig is not None else float(rows)
            completeness = min(1.0, med / 1000.0)
            if asof is None:
                # "Latest available" queries: freshest real data wins within the
                # product role — no vendor/source priority overrides freshness.
                return (
                    latest,
                    cutoff,
                    completeness,
                    rows,
                    m.created_at or "",
                )
            # Historical asof: the candidate must span the query date; the
            # anchored (cutoff >= asof, nearest) version wins, which keeps the
            # point-in-time semantics of derived QFQ versions. Distances are
            # negated so the NEAREST version sorts first under reverse=True.
            near = -(
                abs(cutoff - asof)
                if cutoff >= asof
                else (asof - cutoff) + 10**9
            )
            return (
                1 if covers else 0,
                1 if cutoff >= asof else 0,
                near,
                latest,
                completeness,
                rows,
                m.created_at or "",
            )

        hits.sort(key=_score, reverse=True)
        manifest, rec, _, covers_asof, effective_first, effective_last = hits[0]
        return BaguaSymbolResolution(
            manifest=manifest,
            record=rec,
            covers_asof=bool(covers_asof),
            effective_first=int(effective_first or 0),
            effective_last=int(effective_last or 0),
            candidate_count=len(hits),
            std_code=str(std_code),
        )

    def materialize_symbol(
        self, resolution: "BaguaSymbolResolution"
    ) -> List[DayBar]:
        """把解析结果物化为完整日线序列（overlay 合并或 blob 直读）。"""
        manifest = resolution.manifest
        rec = resolution.record
        if getattr(manifest, "storage_mode", "") == "overlay_v1":
            # 已持有 manifest/record：走 repo 的 record 直读入口，
            # 跳过 load_bars 内部重复的变体线性扫描
            market_bars = self.repo.load_record_bars(
                manifest=manifest, record=rec
            )
            bars = [
                DayBar(
                    date=int(bar.trade_date),
                    open=float(bar.open),
                    high=float(bar.high),
                    low=float(bar.low),
                    close=float(bar.close),
                    amount=float(bar.amount),
                    volume=float(bar.volume),
                )
                for bar in market_bars
            ]
        else:
            bars = _bars_from_blob(self.store, rec.blob_sha256)
        if not bars:
            raise FileNotFoundError(
                f"{resolution.std_code} 数据集 {manifest.dataset_id} blob 为空"
            )
        return bars

    def build_meta(
        self, resolution: "BaguaSymbolResolution"
    ) -> Dict[str, Any]:
        """构建数据源元信息（字段与拆分前的 load_symbol 完全一致）。"""
        manifest = resolution.manifest
        rec = resolution.record
        formal_id = (
            self.formal_l2_id if self.source_key == "raw" else self.formal_l1_id
        )
        prov = getattr(manifest, "provenance", None) or {}
        return {
            "dataset_id": manifest.dataset_id,
            "dataset_source": manifest.source,
            "dataset_adjustment": manifest.adjustment,
            "dataset_status": manifest.status,
            "dataset_cutoff": manifest.data_cutoff_date,
            "symbol_first_date": rec.first_date,
            "symbol_last_date": rec.last_date,
            "symbol_row_count": rec.row_count,
            "covers_asof": bool(resolution.covers_asof),
            "symbol_effective_first_date": resolution.effective_first,
            "symbol_effective_last_date": resolution.effective_last,
            "candidate_datasets": resolution.candidate_count,
            "session_indexed": True,
            "data_policy": prov.get("data_policy"),
            "expected_formal_l1_id": self.formal_l1_id,
            "expected_formal_l2_id": self.formal_l2_id,
            "bootstrap_fallback": bool(
                formal_id is None or manifest.dataset_id != formal_id
            ),
        }


# Process-wide plane-session reuse. Building the warehouse index is the
# dominant cost of single-shot queries (scan all manifests + per-manifest
# symbol indexes, ~1-2s with 50+ datasets). Sessions are read-only after
# construction, so concurrent reads are safe under a plain TTL cache.
_SESSION_CACHE_TTL = 300.0
_session_cache_lock = threading.Lock()
_session_cache: Dict[Tuple[str, str], Tuple[float, "BaguaPlaneSession"]] = {}


def _get_plane_session(cfg: AStockConfig, source_key: str) -> "BaguaPlaneSession":
    """Return a cached (TTL) BaguaPlaneSession for the given price plane."""
    md_root = getattr(cfg, "market_data_root", None)
    overlay_key = (0, 0, 0, 0, "")
    if md_root is not None:
        try:
            from ..data.delta_store import load_overlay_state

            state = load_overlay_state(md_root)
            if state.enabled:
                overlay_key = (
                    int(state.delta_watermark or 0),
                    int(state.factor_watermark or 0),
                    int(state.delta_commit_seq or 0),
                    int(state.factor_commit_seq or 0),
                    state.delta_store_id,
                )
        except FileNotFoundError:
            pass
    key = (str(md_root), normalize_adjust_mode(source_key), *overlay_key)
    now = _bq_time.time()
    with _session_cache_lock:
        hit = _session_cache.get(key)
        if hit is not None and now - hit[0] < _SESSION_CACHE_TTL:
            return hit[1]
    session = BaguaPlaneSession(cfg, source_key)
    with _session_cache_lock:
        _session_cache[key] = (now, session)
    return session


def _load_dataset_bars(
    cfg: AStockConfig,
    std_code: str,
    source_key: str,
    asof: Optional[int] = None,
) -> Tuple[List[DayBar], Dict[str, Any]]:
    """Load day bars from warehouse for bagua query (cached shared session)."""
    session = _get_plane_session(cfg, source_key)
    return session.load_symbol(std_code, asof=asof)


def _find_day_bar(bars: Sequence[DayBar], asof: int) -> Tuple[DayBar, bool]:
    if not bars:
        raise FileNotFoundError("empty bar series")
    by_date = {int(b.date): b for b in bars}
    if asof in by_date:
        return by_date[asof], True
    candidates = [b for b in bars if int(b.date) <= asof]
    if not candidates:
        first = bars[0]
        raise FileNotFoundError(
            f"no bar on/before {asof}; first available {first.date}"
        )
    return candidates[-1], False


def _find_period_bar(
    day_bars: Sequence[DayBar],
    period: str,
    asof: int,
) -> Tuple[Any, bool]:
    p_bars = build_period_bars(day_bars, period, asof=asof, include_open=True)
    if not p_bars:
        raise FileNotFoundError(f"no {period} bar for {asof}")
    for pb in reversed(p_bars):
        start = int(getattr(pb, "start_date", pb.date))
        end = int(getattr(pb, "end_date", pb.date))
        if start <= asof <= end:
            exact = end == asof or bool(getattr(pb, "closed", True))
            return pb, exact
    before = [pb for pb in p_bars if int(getattr(pb, "end_date", pb.date)) <= asof]
    if not before:
        return p_bars[0], False
    return before[-1], False


def _adjust_day_bars(
    cfg: AStockConfig,
    std_code: str,
    day_raw: Sequence[DayBar],
    adjust: str,
    asof: int,
) -> Tuple[List[DayBar], Dict[str, Any]]:
    """Return (day bars in chosen price plane, meta)."""
    meta: Dict[str, Any] = {
        "adjust": adjust,
        "price_plane": "L2_trade_price" if adjust == "raw" else "L1_signal_price",
    }
    if adjust == "raw" or not day_raw:
        meta["price_format"] = "unadjusted, 2 decimal places"
        return list(day_raw), meta

    dates = [int(b.date) for b in day_raw]

    affine = build_affine_series(std_code, dates, adj_root=cfg.adj_root)
    if affine.quality == "complete" and not affine.is_identity:
        out = day_bars_for_signals_affine(
            day_raw,
            affine,
            research_unadjusted=False,
            signal_adjust=adjust,
            asof_date=asof,
        )
        meta["factor_source"] = affine.source
        meta["factor_quality"] = affine.quality
        meta["factor_manifest_sha"] = affine.sha256
        meta["model"] = "affine"
        if adjust == "standard_qfq":
            meta["price_format"] = "standard_qfq affine (a*raw+b), 2 decimal places"
            meta["signal_adjust"] = "standard_qfq"
        else:
            meta["price_format"] = "asof_forward_qfq affine (a*raw+b), 2 decimal places"
            meta["signal_adjust"] = "asof_forward_qfq"
            meta["asof_date"] = asof
        return out, meta

    from ..data.dataset_store import DatasetStore as _BqDS
    series = build_factor_series(
        std_code, dates, adj_root=cfg.adj_root, prefer_baostock=True,
        store=_BqDS(cfg.market_data_root),
    )
    fac = np.array(series.factors, dtype=float)
    meta["factor_source"] = series.source
    meta["factor_quality"] = series.quality
    meta["factor_manifest_sha"] = series.sha256
    meta["model"] = "multiplicative_fallback"

    if adjust == "standard_qfq":
        out = day_bars_to_standard_qfq(day_raw, fac)
        meta["price_format"] = "standard_qfq (factor_t/snapshot_end), 2 decimal places"
        meta["signal_adjust"] = "standard_qfq"
    else:
        out = day_bars_for_signals(
            day_raw,
            fac,
            research_unadjusted=False,
            signal_adjust="asof_forward_qfq",
            asof_date=asof,
            dates=dates,
        )
        meta["price_format"] = (
            "asof_forward_qfq (factor_t/factor_asof at query date), 2 decimal places"
        )
        meta["signal_adjust"] = "asof_forward_qfq"
        meta["asof_date"] = asof
    return out, meta


def _gaodao_summary_fields(
    cfg: AStockConfig, bagua: Dict[str, Any]
) -> Dict[str, Any]:
    """按 state_id 取《高岛易断》营商断语，供 summary 展示。

    仅解读层：sidecar 缺失或该爻无断语时返回空串，
    前端仍有 market_judgement 兜底，不影响卦象计算与选股。
    """
    sid = str(bagua.get("state_id") or "")
    gi = gaodao_index(cfg)
    return {
        "gaodao_commerce": gi.display(sid),
        "gaodao_category": gi.category(sid),
        # 兜底类别（时运/功名）标志：前端据此决定是否标注出处，
        # 不再各自硬编码营商类别名（避免与 sidecar policy 失步）
        "gaodao_is_fallback": gi.is_fallback(sid),
    }


def _assemble_index_etf_bagua_result(
    cfg: AStockConfig,
    *,
    std: str,
    symbol_type: str,
    asof: int,
    per: str,
    requested_adjust: str,
    calc: BaguaCalculator,
    day_bars: List[DayBar],
    adj_meta: Dict[str, Any],
) -> Dict[str, Any]:
    """指数/ETF 卦象纯组装：输入已加载日线与 adj_meta，输出与
    _query_bagua_index_etf 完全一致的结果字典（多周期单次物化共用）。"""
    if per == "DAY":
        bar, exact = _find_day_bar(day_bars, asof)
        bar_meta = {
            "date": int(bar.date),
            "start_date": int(bar.date),
            "end_date": int(bar.date),
            "n_days": 1,
            "closed": True,
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
        }
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
    else:
        # MONTH2 为导出伪周期键，聚合口径与 MONTH 相同（见 _agg_period）
        pb, exact = _find_period_bar(day_bars, _agg_period(per), asof)
        bar_meta = {
            "date": int(pb.date),
            "start_date": int(getattr(pb, "start_date", pb.date)),
            "end_date": int(getattr(pb, "end_date", pb.date)),
            "n_days": int(getattr(pb, "n_days", 1)),
            "closed": bool(getattr(pb, "closed", True)),
            "open": float(pb.open),
            "high": float(pb.high),
            "low": float(pb.low),
            "close": float(pb.close),
        }
        o, h, l, c = pb.open, pb.high, pb.low, pb.close

    result = calc.calculate(open_price=o, high_price=h, low_price=l, close_price=c)
    bagua = result.to_dict()

    src_desc = (
        "Tushare 数据仓库"
        if adj_meta.get("dataset_source") == "tushare"
        else f"数据仓库({adj_meta.get('dataset_source')}/{adj_meta.get('dataset_adjustment')})"
    )
    if not adj_meta.get("legacy_fallback"):
        notes_head = (
            "算法：开盘定上卦(mod8)、收盘定下卦(mod8)、最高+最低定动爻(mod6)；"
            f"指数/ETF 无复权概念，价格直接读取{src_desc}（未复权、两位小数）。"
        )
    else:
        notes_head = (
            "算法：开盘定上卦(mod8)、收盘定下卦(mod8)、最高+最低定动爻(mod6)；"
            "指数/ETF 无复权概念，价格直接读取通达信本地 day 文件（未复权、两位小数）。"
        )
    notes: List[str] = [notes_head]
    if requested_adjust != "raw":
        notes.append(
            f"请求的复权口径 {requested_adjust} 对指数/ETF 不适用，已按未复权(raw)计算。"
        )
    if not exact and per == "DAY":
        notes.append(f"请求日期 {asof} 非交易日或无日线，已使用最近交易日 {bar_meta['date']}。")
    if per != "DAY" and not bar_meta.get("closed", True):
        notes.append(f"该{('周' if per == 'WEEK' else '月')}K 尚未收官，卦象可能随后续交易日变化。")
    if per == "DAY" and int(bar_meta["date"]) != asof:
        notes.append(f"实际使用日线日期：{bar_meta['date']}。")

    name = resolve_index_etf_name(std)
    disp = display_code(std)

    return {
        "ok": True,
        "code": disp,
        "name": name,
        "display": display_code_with_name(disp, name),
        "std_code": std,
        "symbol_type": symbol_type,
        "query_date": asof,
        "period": per,
        "adjust": "raw",
        "price_plane": adj_meta.get("price_plane"),
        "bar_date_exact": exact if per == "DAY" else (int(bar_meta["end_date"]) == asof),
        "bar": bar_meta,
        "bagua": bagua,
        "algorithm": {
            "open_to_upper": "digit_sum(open) mod 8 (0→8)",
            "close_to_lower": "digit_sum(close) mod 8 (0→8)",
            "hl_to_yao": "digit_sum(high)+digit_sum(low) mod 6 (0→6)",
            "price_format": adj_meta.get("price_format"),
            "adjust": "raw",
        },
        "adjust_meta": adj_meta,
        "notes": notes,
        "summary": _build_query_summary(cfg, bagua),
    }


def _query_bagua_index_etf(
    cfg: AStockConfig,
    *,
    std: str,
    symbol_type: str,
    asof: int,
    per: str,
    requested_adjust: str,
    calc: BaguaCalculator,
) -> Dict[str, Any]:
    """Hexagram for index / ETF symbols (always unadjusted raw prices).

    Indices have no 复权 concept and ETF factor data is not stored in the
    warehouse, so the price plane is always raw regardless of the requested
    adjust mode (a note records the original request).

    Data sources, mirroring stocks: warehouse datasets first (tushare/none
    etc.), falling back to TDX local day files.
    """
    std_id = to_index_etf_std_code(std) or std
    try:
        day_bars, wmeta = _load_dataset_bars(cfg, std_id, "raw", asof=asof)
        ds_source = wmeta.get("dataset_source")
        ds_adjust = wmeta.get("dataset_adjustment")
        ds_status = wmeta.get("dataset_status")
        ds_id = wmeta.get("dataset_id")
        model = "warehouse"
        src_desc = "Tushare 数据仓库" if ds_source == "tushare" else f"数据仓库({ds_source}/{ds_adjust})"
    except FileNotFoundError:
        try:
            day_bars = load_index_etf_day_bars(cfg, std)
        except FileNotFoundError:
            raise FileNotFoundError(f"no market data for {display_code(std)}")
        ds_source, ds_adjust, ds_status, ds_id = "legacy_tdx_day", "none", "legacy", None
        model = "legacy_day_file"
        src_desc = "通达信本地 day 文件"

    adj = "raw"
    adj_meta: Dict[str, Any] = {
        "adjust": adj,
        "price_plane": "L2_trade_price",
        "price_format": f"未复权（指数/ETF 无复权口径，{src_desc}，两位小数）",
        "signal_adjust": adj,
        "model": model,
        "dataset_id": ds_id,
        "dataset_source": ds_source,
        "dataset_adjustment": ds_adjust,
        "dataset_status": ds_status,
        "legacy_fallback": model == "legacy_day_file",
        "requested_adjust": requested_adjust,
    }

    return _assemble_index_etf_bagua_result(
        cfg,
        std=std,
        symbol_type=symbol_type,
        asof=asof,
        per=per,
        requested_adjust=requested_adjust,
        calc=calc,
        day_bars=day_bars,
        adj_meta=adj_meta,
    )


def _warehouse_adj_meta(adj: str, ds_meta: Dict[str, Any]) -> Dict[str, Any]:
    """从仓库数据源元信息构建 adjust_meta（字段与原内联逻辑完全一致）。"""
    if adj == "tdx_front":
        src_label = "通达信前复权数据集"
        price_plane = "L1_signal_price"
    elif adj == "tushare_qfq":
        ds_src = ds_meta.get("dataset_source")
        ds_adj = ds_meta.get("dataset_adjustment")
        if ds_src == "tushare" and ds_adj == "qfq":
            src_label = "Tushare官方前复权数据集"
        elif ds_adj in ("tushare_factor_qfq", "composite_tushare_factor_qfq"):
            src_label = "派生Tushare因子前复权数据集"
        else:
            src_label = "Tushare前复权数据集"
        price_plane = "L1_signal_price"
    else:
        ds_src = ds_meta.get("dataset_source")
        if ds_src == "internal":
            src_label = "正式L2复合数据集" if ds_meta.get("dataset_adjustment") == "composite_none" else "内部未复权数据集"
        elif ds_src == "tushare":
            src_label = "Tushare未复权日线"
        elif ds_src == "legacy_tdx_day":
            src_label = "本地通达信day文件(未复权后备)"
        else:
            src_label = "未复权数据集"
        price_plane = "L2_trade_price"
    return {
        "adjust": adj,
        "price_plane": price_plane,
        "price_format": f"{src_label}（仓库直接读取，两位小数）"
        if not ds_meta.get("legacy_fallback")
        else f"{src_label}（两位小数）",
        "signal_adjust": adj,
        "model": "dataset_precomputed" if not ds_meta.get("legacy_fallback") else "legacy_day_file",
        **ds_meta,
    }


def _assemble_stock_bagua_result(
    cfg: AStockConfig,
    *,
    std: str,
    asof: int,
    per: str,
    adj: str,
    calc: BaguaCalculator,
    day_bars: List[DayBar],
    adj_meta: Dict[str, Any],
) -> Dict[str, Any]:
    """股票卦象纯组装：输入已加载的日线与 adjust_meta，输出与
    query_bagua 完全一致的结果字典（多周期单次物化共用此入口）。"""
    if not day_bars:
        raise FileNotFoundError(f"no market data for {display_code(std)}")

    if per == "DAY":
        bar, exact = _find_day_bar(day_bars, asof)
        bar_meta = {
            "date": int(bar.date),
            "start_date": int(bar.date),
            "end_date": int(bar.date),
            "n_days": 1,
            "closed": True,
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
        }
        o, h, l, c = bar.open, bar.high, bar.low, bar.close
    else:
        # MONTH2 为导出伪周期键，聚合口径与 MONTH 相同（见 _agg_period）
        pb, exact = _find_period_bar(day_bars, _agg_period(per), asof)
        bar_meta = {
            "date": int(pb.date),
            "start_date": int(getattr(pb, "start_date", pb.date)),
            "end_date": int(getattr(pb, "end_date", pb.date)),
            "n_days": int(getattr(pb, "n_days", 1)),
            "closed": bool(getattr(pb, "closed", True)),
            "open": float(pb.open),
            "high": float(pb.high),
            "low": float(pb.low),
            "close": float(pb.close),
        }
        o, h, l, c = pb.open, pb.high, pb.low, pb.close

    result = calc.calculate(open_price=o, high_price=h, low_price=l, close_price=c)
    bagua = result.to_dict()

    notes: List[str] = []
    if adj == "raw":
        ds_id = adj_meta.get("dataset_id") or ""
        ds_pair = f"{adj_meta.get('dataset_source')}/{adj_meta.get('dataset_adjustment')}"
        if adj_meta.get("legacy_fallback"):
            notes.append(
                "算法：开盘定上卦(mod8)、收盘定下卦(mod8)、最高+最低定动爻(mod6)；"
                "价格未复权，来自本地通达信day文件后备路径。"
            )
        else:
            notes.append(
                "算法：开盘定上卦(mod8)、收盘定下卦(mod8)、最高+最低定动爻(mod6)；"
                "价格未复权，直接读取仓库原始数据集"
                + (f"：{ds_pair} @ {ds_id}" if ds_id else "。")
            )
    elif adj == "tdx_front":
        ds_id = adj_meta.get("dataset_id") or ""
        notes.append(
            "算法同未复权；价格直接读取仓库通达信前复权数据集（与通达信软件一致，不做二次因子计算）"
            + (f"：{ds_id}" if ds_id else "。")
        )
    elif adj == "tushare_qfq":
        ds_id = adj_meta.get("dataset_id") or ""
        ds_pair = f"{adj_meta.get('dataset_source')}/{adj_meta.get('dataset_adjustment')}"
        notes.append(
            "算法同未复权；价格直接读取仓库 Tushare 前复权数据（不做二次因子计算）"
            + (f"：{ds_pair} @ {ds_id}" if ds_id else "。")
        )
    elif adj == "standard_qfq":
        notes.append(
            "算法同未复权；价格为普通前复权(standard_qfq，锚点=因子快照末端)，与盘面通达信风格接近。"
        )
    else:
        notes.append(
            "算法同未复权；价格为时点动态前复权(asof_forward_qfq)，锚点=查询日及以前可知因子，与回测 L1 信号默认一致。"
        )
    if not exact and per == "DAY":
        notes.append(f"请求日期 {asof} 非交易日或无日线，已使用最近交易日 {bar_meta['date']}。")
    if per != "DAY" and not bar_meta.get("closed", True):
        notes.append(f"该{('周' if per == 'WEEK' else '月')}K 尚未收官，卦象可能随后续交易日变化。")
    if per == "DAY" and int(bar_meta["date"]) != asof:
        notes.append(f"实际使用日线日期：{bar_meta['date']}。")

    stock_name = resolve_stock_name(cfg, display_code(std), std_code=std)

    return {
        "ok": True,
        "code": display_code(std),
        "name": stock_name,
        "display": display_code_with_name(display_code(std), stock_name),
        "std_code": std,
        "symbol_type": "stock",
        "query_date": asof,
        "period": per,
        "adjust": adj,
        "price_plane": adj_meta.get("price_plane"),
        "bar_date_exact": exact if per == "DAY" else (int(bar_meta["end_date"]) == asof),
        "bar": bar_meta,
        "bagua": bagua,
        "algorithm": {
            "open_to_upper": "digit_sum(open) mod 8 (0→8)",
            "close_to_lower": "digit_sum(close) mod 8 (0→8)",
            "hl_to_yao": "digit_sum(high)+digit_sum(low) mod 6 (0→6)",
            "price_format": adj_meta.get("price_format"),
            "adjust": adj,
        },
        "adjust_meta": adj_meta,
        "notes": notes,
        "summary": _build_query_summary(cfg, bagua),
    }


def query_bagua(
    cfg: AStockConfig,
    *,
    code: str,
    date: Union[str, int],
    period: str = "DAY",
    adjust: str = "raw",
    session: Optional["BaguaPlaneSession"] = None,
    calc: Optional[BaguaCalculator] = None,
) -> Dict[str, Any]:
    """Query hexagram for one stock at a given date and period.

    adjust: raw | tdx_front | tushare_qfq | standard_qfq | asof_forward_qfq

    Optional ``session`` / ``calc`` reuse the warehouse index and knowledge
    base across multi-stock batch / export (avoids per-symbol full scans).
    """
    std = normalize_query_code(code)
    asof = _parse_ymd(date)
    per = normalize_period(period)
    adj = normalize_adjust_mode(adjust)

    if adj == "tdx_front":
        raise SourceDisabledError(
            "tdx_front 已停用：系统已切换为 Tushare-only 数据策略，不再提供"
            "通达信前复权数据面。请使用 tushare_qfq（正式 L1）或 raw（正式 L2）。"
        )

    if calc is None:
        if not cfg.bagua_json:
            raise FileNotFoundError("bagua knowledge json not configured")
        calc = BaguaCalculator.from_json(cfg.bagua_json)

    symbol_type = classify_symbol(code)
    if symbol_type in ("index", "etf"):
        return _query_bagua_index_etf(
            cfg,
            std=std,
            symbol_type=symbol_type,
            asof=asof,
            per=per,
            requested_adjust=adj,
            calc=calc,
        )

    if adj in ("tdx_front", "tushare_qfq", "raw"):
        try:
            if session is not None:
                day_bars, ds_meta = session.load_symbol(std, asof=asof)
            else:
                day_bars, ds_meta = _load_dataset_bars(cfg, std, adj, asof=asof)
        except FileNotFoundError:
            if adj != "raw":
                raise
            # 仓库无未复权集时回退旧 DataStore / 通达信 day 文件
            day_bars = load_day_bars(cfg, std)
            ds_meta = {
                "dataset_id": None,
                "dataset_source": "legacy_tdx_day",
                "dataset_adjustment": "none",
                "dataset_status": "legacy",
                "covers_asof": None,
                "candidate_datasets": 0,
                "legacy_fallback": True,
            }
        adj_meta = _warehouse_adj_meta(adj, ds_meta)
    else:
        day_raw = load_day_bars(cfg, std)
        if not day_raw:
            raise FileNotFoundError(f"no market data for {display_code(std)}")
        day_bars, adj_meta = _adjust_day_bars(cfg, std, day_raw, adj, asof)

    return _assemble_stock_bagua_result(
        cfg,
        std=std,
        asof=asof,
        per=per,
        adj=adj,
        calc=calc,
        day_bars=day_bars,
        adj_meta=adj_meta,
    )


def _resolve_batch_codes(
    cfg: AStockConfig,
    codes: Optional[Sequence[str]] = None,
    *,
    all_stocks: bool = False,
) -> List[str]:
    """Resolve display/std codes for batch query or full-market export."""
    from .backtest_universe import select_universe

    if all_stocks:
        return select_universe(cfg, None)
    raw = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not raw:
        raise ValueError("codes or all_stocks required")
    # De-dupe while preserving order (by std code)
    seen: set = set()
    out: List[str] = []
    for c in raw:
        try:
            std = normalize_query_code(c)
        except ValueError:
            continue
        if std in seen:
            continue
        seen.add(std)
        out.append(c)
    if not out:
        raise ValueError("no valid stock codes")
    return out


def _clean_etf_symbols(manifest) -> List[str]:
    """对 manifest 内带 blob 的 .ETF. 标签记录做品种复验，只留真 ETF。"""
    from ..data.historical_universe import ETF as INSTRUMENT_ETF
    from ..data.historical_universe import classify_instrument

    out: List[str] = []
    for r in manifest.symbols:
        if not r.blob_sha256 or ".ETF." not in r.symbol:
            continue
        parts = r.symbol.split(".")
        if len(parts) != 3:
            continue
        # 品种复验：历史伪 .ETF. 标签（LOF/其他基金，如 SZSE.ETF.150001）
        if classify_instrument(parts[2], parts[0]) != INSTRUMENT_ETF:
            continue
        out.append(r.symbol)
    return sorted(out)


def _load_etf_surface_pointer(md_root) -> dict:
    """读取权威 ETF 面指针（etf_surface_pointer.json），缺失/损坏返回 {}。"""
    import json as _json

    p = Path(md_root) / "etf_surface_pointer.json"
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _enumerate_export_etf_pool(cfg: AStockConfig) -> List[str]:
    """ETF pool for full-market exports: current warehouse surface, TDX fallback.

    The Tushare-only deployment has NO local TDX day files, so enumerating
    ``vipdoc/.../lday`` (list_etf_std_codes) yields an empty (or near-empty)
    ``etf-all`` export sheet. Prefer the ETF symbols present in the CURRENT
    ready tushare/none ETF surface (blob-backed), falling back to TDX day
    files only when the warehouse has none.

    选面优先级：
      1. **权威面指针** `etf_surface_pointer.json`（成功且覆盖达标的完整
         universe 同步由 sync 侧显式发布——full 与生产 EOD 的增量链均会
         发布；仅 --symbol 局部同步不更新）。指针有效时直接采用其面
         ——导出不再自行猜测 manifest。有效性 = sha 必填 + 匹配 manifest
         声明字段 + **匹配磁盘文件实算哈希**（防止"改内容不改声明 sha"
         的篡改/损坏面混入导出）。
      2. 无指针时的启发式（历史闭环三道防线，上游 universe 修复只保证
         **新**同步干净，旧 manifest 里已标成 .ETF. 的 LOF/退市污染必须
         在这里兜住）：
           a. 品种复验：classify_instrument 重新判定，伪标签剔除；
           b. 完整度门槛：干净符号数不足最大面一半的候选视为局部重同步
              残片，不参与选面；
           c. 排序 ``(cutoff, created_at, clean_count)``——数量排在
              created_at 之后：同 cutoff 下"新创建的干净小面"必须胜过
              "更早创建的污染大面"。
         候选 manifest 同样做文件实算哈希自洽校验（声明 sha 与内容
         不一致即被篡改/损坏，不参与选面）。
      所有路径返回前都经过品种复验，退市 ETF 的最终清除依赖重新生成
      干净 manifest 并发布指针（部署后执行一次完整 ETF 同步）。
    """
    try:
        from ..data.dataset_store import validate_manifest_path
        from ..data.repository import MarketDataRepository

        md_root = getattr(cfg, "market_data_root", None)
        if md_root and Path(md_root).exists():
            repo = MarketDataRepository.from_root(md_root)

            def _clean(manifest) -> List[str]:
                return _clean_etf_symbols(manifest)

            def _file_intact(dataset_id: str, expected_sha: str) -> bool:
                """manifest 磁盘文件实算哈希与声明 sha 一致（防篡改/损坏）。"""
                return validate_manifest_path(
                    repo.manifests_dir / f"{dataset_id}.json",
                    expected_sha256=expected_sha,
                )

            # ---- 1) 权威面指针优先（fail-closed：sha 必填且必须匹配）----
            pointer = _load_etf_surface_pointer(md_root)
            pid = str(pointer.get("dataset_id") or "")
            psha = str(pointer.get("manifest_sha256") or "")
            if pid:
                try:
                    pm = repo.get_dataset(pid, deep_copy=False)
                except Exception:
                    pm = None
                if (
                    pm is not None
                    and pm.status == "ready"
                    and psha
                    and getattr(pm, "manifest_sha256", "") == psha
                    and _file_intact(pid, psha)
                ):
                    syms = _clean(pm)
                    if syms:
                        return syms
                print(
                    "  NOTE: ETF surface pointer invalid "
                    f"({pid[:48]}); falling back to surface heuristic"
                )

            # ---- 2) 启发式选面（无指针 / 指针失效）----
            candidates: List[Tuple[Any, List[str]]] = []
            for m in repo.list_datasets(
                source="tushare", adjustment="none", period="1d",
                deep_copy=False,
            ):
                if m.status != "ready":
                    continue
                msha = str(getattr(m, "manifest_sha256", "") or "")
                if not _file_intact(str(m.dataset_id), msha):
                    continue
                clean_syms = _clean(m)
                if clean_syms:
                    candidates.append((m, clean_syms))
            if candidates:
                max_clean = max(len(c[1]) for c in candidates)
                candidates = [
                    c for c in candidates
                    if len(c[1]) * 2 >= max_clean
                ]
                candidates.sort(
                    key=lambda t: (
                        int(t[0].data_cutoff_date or 0),
                        t[0].created_at or "",
                        len(t[1]),
                    ),
                    reverse=True,
                )
                return list(candidates[0][1])
    except Exception:
        pass
    # TDX 兜底(本地有通达信盘后数据时)
    return list_etf_std_codes(cfg)


def batch_query_bagua(
    cfg: AStockConfig,
    *,
    codes: Optional[Sequence[str]] = None,
    all_stocks: bool = False,
    date: Union[str, int],
    period: str = "DAY",
    adjust: str = "tushare_qfq",
    limit: Optional[int] = None,
    on_progress: Optional[Any] = None,
    session: Optional["BaguaPlaneSession"] = None,
) -> Dict[str, Any]:
    """Multi-stock hexagram query (same algorithm as single-stock).

    Uses a shared ``BaguaPlaneSession`` for warehouse planes so full-market
    scans do not re-list manifests per symbol.

    Optional ``on_progress(done, total, ok_count, err_count, code)`` callback.
    Optional ``session`` reuses a caller-built plane session (avoids building
    a second warehouse index when the target query already built one).
    """
    asof = _parse_ymd(date)
    per = normalize_period(period)
    adj = normalize_adjust_mode(adjust)
    code_list = _resolve_batch_codes(cfg, codes, all_stocks=all_stocks)
    if limit is not None:
        code_list = code_list[: int(limit)]

    if not cfg.bagua_json:
        raise FileNotFoundError("bagua knowledge json not configured")
    calc = BaguaCalculator.from_json(cfg.bagua_json)

    if adj in ("tdx_front", "tushare_qfq", "raw"):
        if adj == "tdx_front":
            raise SourceDisabledError(
                "tdx_front 已停用：系统已切换为 Tushare-only 数据策略。"
                "请使用 tushare_qfq 或 raw。"
            )
        if session is None:
            try:
                session = BaguaPlaneSession(cfg, adj)
            except FileNotFoundError:
                session = None

    results: List[Dict[str, Any]] = []
    ok_count = 0
    err_count = 0
    total = len(code_list)
    for idx, raw_code in enumerate(code_list, 1):
        try:
            row = query_bagua(
                cfg,
                code=raw_code,
                date=asof,
                period=per,
                adjust=adj,
                session=session,
                calc=calc,
            )
            results.append(row)
            ok_count += 1
        except Exception as e:
            err_count += 1
            try:
                std = normalize_query_code(raw_code)
                disp = display_code(std)
            except Exception:
                std = ""
                disp = str(raw_code)
            name = ""
            try:
                name = resolve_stock_name(cfg, disp, std_code=std or None) or ""
            except Exception:
                pass
            results.append(
                {
                    "ok": False,
                    "code": disp,
                    "name": name,
                    "display": display_code_with_name(disp, name) if name else disp,
                    "std_code": std,
                    "symbol_type": classify_symbol(raw_code),
                    "query_date": asof,
                    "period": per,
                    "adjust": adj,
                    "error": str(e),
                }
            )
        if on_progress is not None and (idx == total or idx % 25 == 0 or idx == 1):
            try:
                on_progress(idx, total, ok_count, err_count, raw_code)
            except Exception:
                pass

    return {
        "ok": True,
        "query_date": asof,
        "period": per,
        "adjust": adj,
        "all_stocks": bool(all_stocks),
        "requested": len(code_list),
        "count": len(results),
        "ok_count": ok_count,
        "error_count": err_count,
        "results": results,
    }


def _bagua_match_target(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact projection of the target stock for same-hexagram matching."""
    if not row or row.get("error"):
        return {}
    b = row.get("bagua") or {}
    s = row.get("summary") or {}
    return {
        "code": row.get("code"),
        "name": row.get("name"),
        "display": row.get("display") or row.get("code") or "",
        "std_code": row.get("std_code"),
        "state_id": s.get("state_id") or b.get("state_id") or "",
        "full_name": s.get("full_name") or b.get("full_name") or "",
        "yao_name": s.get("yao_name") or b.get("yao_name") or "",
        "yao_order": s.get("yao_order")
        if s.get("yao_order") is not None
        else b.get("yao_order"),
    }


def _bagua_match_row(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact projection of one matched stock for same-hexagram matching."""
    if not row or row.get("error"):
        return {"ok": False}
    b = row.get("bagua") or {}
    s = row.get("summary") or {}
    bar = row.get("bar") or {}
    return {
        "ok": True,
        "code": row.get("code"),
        "name": row.get("name"),
        "display": row.get("display") or row.get("code") or "",
        "std_code": row.get("std_code"),
        "state_id": s.get("state_id") or b.get("state_id") or "",
        "full_name": s.get("full_name") or b.get("full_name") or "",
        "gua_name": b.get("gua_name") or "",
        "yao_name": s.get("yao_name") or b.get("yao_name") or "",
        "yao_order": s.get("yao_order")
        if s.get("yao_order") is not None
        else b.get("yao_order"),
        "action_signal": s.get("action_signal") or b.get("action_signal") or "",
        "market_judgement": s.get("market_judgement")
        or b.get("market_judgement")
        or "",
        "bar": {
            "date": bar.get("date"),
            "start_date": bar.get("start_date"),
            "end_date": bar.get("end_date"),
            "open": bar.get("open"),
            "high": bar.get("high"),
            "low": bar.get("low"),
            "close": bar.get("close"),
        },
    }


def find_same_bagua(
    cfg: AStockConfig,
    *,
    code: str,
    date: Union[str, int],
    period: str = "DAY",
    adjust: str = "raw",
    scope: Optional[Sequence[str]] = None,
    limit: Optional[int] = None,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Find other stocks with the exact same hexagram state (主卦+动爻, 384态).

    Computes the target stock's ``state_id`` (``gua_order-yao_order``) at the
    given date/period/adjust, scans the whole market (or ``scope`` codes) with
    the same parameters, and returns every stock whose ``state_id`` matches.

    A shared ``BaguaPlaneSession`` covers both the target query and the batch
    scan so the warehouse index is built only once.
    """
    std = normalize_query_code(code)
    asof = _parse_ymd(date)
    per = normalize_period(period)
    adj = normalize_adjust_mode(adjust)
    if adj == "tdx_front":
        raise SourceDisabledError(
            "tdx_front 已停用：系统已切换为 Tushare-only 数据策略。"
            "请使用 tushare_qfq 或 raw。"
        )

    session: Optional[BaguaPlaneSession] = None
    if adj in ("raw", "tushare_qfq"):
        try:
            session = BaguaPlaneSession(cfg, adj)
        except FileNotFoundError:
            session = None

    target = query_bagua(
        cfg,
        code=code,
        date=asof,
        period=per,
        adjust=adj,
        session=session,
    )
    if target.get("error") or not target.get("ok", True):
        raise ValueError(f"目标股票卦象查询失败: {target.get('error')}")
    target_state = _bagua_match_target(target).get("state_id") or ""
    if not target_state:
        raise ValueError("目标股票未计算出卦象 state_id")

    use_all = scope is None
    batch = batch_query_bagua(
        cfg,
        codes=scope,
        all_stocks=use_all,
        date=asof,
        period=per,
        adjust=adj,
        limit=None,
        on_progress=on_progress,
        session=session,
    )

    results: List[Dict[str, Any]] = []
    for row in batch.get("results") or []:
        if not row or row.get("error") or row.get("ok") is False:
            continue
        if row.get("std_code") == std:
            continue
        proj = _bagua_match_row(row)
        if proj.get("state_id") != target_state:
            continue
        results.append(proj)
        if limit is not None and len(results) >= int(limit):
            break

    return {
        "ok": True,
        "mode": "bagua",
        "target": _bagua_match_target(target),
        "match_key": target_state,
        "query_date": asof,
        "period": per,
        "adjust": adj,
        "all_stocks": use_all,
        "scanned": batch.get("requested")
        or batch.get("count")
        or len(batch.get("results") or []),
        "count": len(results),
        "results": results,
    }


def find_same_rizhu(
    cfg: AStockConfig,
    *,
    code: str,
    rizhu_path: Optional[Path] = None,
    scope: Optional[Sequence[str]] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Find other stocks sharing the target's static 日柱 (code6 -> 日柱 Excel).

    日柱 is a per-stock static attribute loaded from the Desktop
    ``股票+卦象/日柱(1).xlsx`` map (``load_rizhu_map``). No market data or date
    is involved — the whole universe (or ``scope``) is grouped by that value.
    """
    std = normalize_query_code(code)
    rizhu_map = load_rizhu_map(rizhu_path)
    rizhu_src = _RIZHU_CACHE.get("path") or ""
    target_c6 = _code6_from_any(std)
    target_rizhu = (rizhu_map.get(target_c6) or "").strip()

    disp = display_code(std)
    target_name = resolve_stock_name(cfg, disp, std_code=std)

    if not target_rizhu:
        return {
            "ok": False,
            "mode": "rizhu",
            "error": (
                f"未在日柱表中找到 {disp}（code6={target_c6}）的日柱；"
                "请确认桌面「股票+卦象/日柱(1).xlsx」存在且包含该股票。"
            ),
            "target": {
                "code": disp,
                "name": target_name,
                "display": display_code_with_name(disp, target_name),
                "std_code": std,
                "code6": target_c6,
                "rizhu": "",
            },
            "match_key": "",
            "rizhu_source": rizhu_src,
            "scanned": 0,
            "count": 0,
            "results": [],
        }

    universe = _resolve_batch_codes(cfg, scope, all_stocks=scope is None)

    results: List[Dict[str, Any]] = []
    for raw_code in universe:
        try:
            cur_std = normalize_query_code(raw_code)
        except ValueError:
            continue
        if cur_std == std:
            continue
        cur_c6 = _code6_from_any(cur_std)
        if not cur_c6:
            continue
        if (rizhu_map.get(cur_c6) or "").strip() != target_rizhu:
            continue
        cur_disp = display_code(cur_std)
        name = resolve_stock_name(cfg, cur_disp, std_code=cur_std)
        results.append(
            {
                "ok": True,
                "code": cur_disp,
                "name": name,
                "display": display_code_with_name(cur_disp, name),
                "std_code": cur_std,
                "code6": cur_c6,
                "rizhu": target_rizhu,
            }
        )
        if limit is not None and len(results) >= int(limit):
            break

    return {
        "ok": True,
        "mode": "rizhu",
        "target": {
            "code": disp,
            "name": target_name,
            "display": display_code_with_name(disp, target_name),
            "std_code": std,
            "code6": target_c6,
            "rizhu": target_rizhu,
        },
        "match_key": target_rizhu,
        "rizhu_source": rizhu_src,
        "scanned": len(universe),
        "count": len(results),
        "results": results,
    }


def _yao_prefix_digit(yao_order: Any) -> str:
    """Weekly 变卦 prefix: 1..5 = 初..五, 0 = 上爻 (yao_order 6)."""
    try:
        n = int(yao_order)
    except (TypeError, ValueError):
        return ""
    if n == 6:
        return "0"
    if 1 <= n <= 5:
        return str(n)
    return str(n)


_BIANGUA_FULLNAME_CACHE: Dict[str, Any] = {}


def _load_biangua_fullname_map() -> Dict[str, str]:
    """Build short-name → full_name (with 卦符) lookup from bagua_384.json."""
    global _BIANGUA_FULLNAME_CACHE
    if _BIANGUA_FULLNAME_CACHE.get("map"):
        return _BIANGUA_FULLNAME_CACHE["map"]
    import json

    from ..config import get_default_config

    cfg = get_default_config()
    path = cfg.bagua_json
    out: Dict[str, str] = {}
    if path and Path(path).exists():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for e in data.get("entries") or []:
            go = e.get("gua_order")
            fn = str(e.get("full_name") or "").strip()
            gn = str(e.get("gua_name") or "").strip()
            if not fn:
                continue
            if go is not None:
                out[f"__order_{go}"] = fn
            if gn:
                out[gn] = fn
                # short name: 乾为天→乾, 天火同人→同人
                if "为" in gn:
                    out[gn.split("为")[0]] = fn
                else:
                    elements = "天地水火雷风山泽"
                    if len(gn) >= 3 and gn[0] in elements and gn[1] in elements:
                        out[gn[2:]] = fn
    _BIANGUA_FULLNAME_CACHE["map"] = out
    return out


def _resolve_biangua_fullname(b: Dict[str, Any]) -> str:
    """Resolve biangua short name to full name with 卦符 (e.g. 坤→䷁坤为地)."""
    # Prefer changed_hexagram_id → full name
    cid = b.get("changed_hexagram_id")
    if cid is not None:
        m = _load_biangua_fullname_map()
        fn = m.get(f"__order_{cid}")
        if fn:
            return fn
    # Fallback: biangua_full_name field (set by fill_missing_biangua)
    fn = b.get("biangua_full_name") or ""
    if fn:
        return str(fn).strip()
    # Fallback: resolve short name via map
    short = str(b.get("biangua") or b.get("changed_hexagram_name") or "").strip()
    if not short:
        return ""
    m = _load_biangua_fullname_map()
    return m.get(short, short)


def _strip_gua_symbols(s: Any) -> str:
    """去掉卦象符号字符（U+4DC0–U+4DFF），导出表不再包含卦符。"""
    if not s:
        return ""
    return re.sub(r"[\u4dc0-\u4dff]", "", str(s)).strip()


def _bagua_combo(row: Optional[Dict[str, Any]]) -> str:
    """Build ``本卦|N-变卦`` like weekly_analysis 组合 column (no 卦符)."""
    if not row or row.get("error") or not row.get("ok", True):
        return ""
    s = row.get("summary") or {}
    b = row.get("bagua") or {}
    ben = (
        s.get("full_name")
        or b.get("full_name")
        or b.get("gua_name")
        or b.get("main_hexagram_name")
        or ""
    )
    ben = str(ben).strip()
    bian = _resolve_biangua_fullname(b)
    yo = s.get("yao_order")
    if yo is None:
        yo = b.get("yao_order")
    prefix = _yao_prefix_digit(yo)
    if not ben and not bian:
        return ""
    if bian and prefix != "":
        right = f"{prefix}-{bian}"
    elif bian:
        right = bian
    else:
        right = ""
    if ben and right:
        out = f"{ben}|{right}"
    else:
        out = ben or right
    return _strip_gua_symbols(out)


def _bagua_yao_explain(row: Optional[Dict[str, Any]]) -> str:
    if not row or row.get("error") or not row.get("ok", True):
        return ""
    s = row.get("summary") or {}
    b = row.get("bagua") or {}
    return _strip_gua_symbols(
        str(
            s.get("market_judgement")
            or b.get("market_judgement")
            or b.get("market_summary")
            or b.get("yao_ci")
            or b.get("line_text")
            or ""
        )
    )


def _bagua_gaodao_explain(row: Optional[Dict[str, Any]]) -> str:
    """导出列取值：《高岛易断》营商断语。

    summary.gaodao_commerce 已由 GaodaoIndex.display() 处理过兜底类别后缀，
    这里只做与其它列一致的卦符清理。原书无该爻占断（384 中 5 爻）时返回空串。
    """
    if not row or row.get("error") or not row.get("ok", True):
        return ""
    s = row.get("summary") or {}
    return _strip_gua_symbols(str(s.get("gaodao_commerce") or ""))


def _bagua_consensus_label(row: Optional[Dict[str, Any]]) -> str:
    """导出列取值：卦象操作信号与高岛断语的共识倾向（▲双好 / ▼双差 / 分歧 / 空）。

    两套解读同源于 384 爻但解读对象不同（现代仓位 vs 清末实体商业），
    实测约 13% 的行方向对立，故只在一致时给出结论，分歧显式标出交回人工。
    仅作阅读辅助，不参与选股与回测。
    """
    if not row or row.get("error") or not row.get("ok", True):
        return ""
    s = row.get("summary") or {}
    b = row.get("bagua") or {}
    signal = s.get("action_signal") or b.get("action_signal") or ""
    text = s.get("gaodao_commerce") or ""
    return gua_consensus(signal, text)


def _consensus_summary_fields(
    bagua: Dict[str, Any], gaodao_fields: Dict[str, Any]
) -> Dict[str, Any]:
    """查询响应的共识倾向（与导出 Excel「倾向」列同源同词表，前端着色标注）。

    ▲双好=卦象操作信号与高岛断语都看好（前端红色）、▼双差=都看差（绿色）、
    分歧=方向对立（琥珀色）、空=一方中性或高岛语气不明（前端显示中性「一般」
    徽章并给出两方立场明细，不再留空——用户需要每行都有颜色反馈）。
    仅作阅读辅助，不参与选股与回测。
    """
    signal = str(bagua.get("action_signal") or "")
    text = str(gaodao_fields.get("gaodao_commerce") or "")
    return {
        "consensus": gua_consensus(signal, text),
        # 两方立场明细：让「分歧/一般」的成因透明（好=红、差=绿、中/不明=灰）
        "gua_side": _gua_side(signal),
        "gaodao_side": _gaodao_side(text),
    }


def _build_query_summary(cfg: AStockConfig, bagua: Dict[str, Any]) -> Dict[str, Any]:
    """查询响应的 summary（股票与指数/ETF 路径共用）。

    高岛断语字段只解析一次，展示与共识倾向判定复用同一份，避免批量查询
    路径重复构建索引；consensus 与导出「倾向」列同源同词表（仅展示）。
    """
    gaodao = _gaodao_summary_fields(cfg, bagua)
    return {
        "full_name": bagua.get("full_name") or bagua.get("gua_name") or "",
        "yao_name": bagua.get("yao_name") or bagua.get("line_name") or "",
        "state_id": bagua.get("state_id") or "",
        "action_signal": bagua.get("action_signal") or "",
        "market_judgement": bagua.get("market_judgement")
        or bagua.get("market_summary")
        or "",
        "upper": f"{bagua.get('upper_alias') or bagua.get('upper_name') or ''}"
        f"({bagua.get('upper_id')})",
        "lower": f"{bagua.get('lower_alias') or bagua.get('lower_name') or ''}"
        f"({bagua.get('lower_id')})",
        "yao_order": bagua.get("yao_order"),
        **gaodao,
        **_consensus_summary_fields(bagua, gaodao),
    }


def _fmt_ymd_dash(ymd: Any) -> str:
    try:
        n = int(ymd)
    except (TypeError, ValueError):
        s = str(ymd or "").strip()
        if len(s) == 8 and s.isdigit():
            n = int(s)
        else:
            return s
    return f"{n // 10000:04d}-{(n // 100) % 100:02d}-{n % 100:02d}"


def _week_iso_label(ymd: Any) -> str:
    """bar 结束日 -> ISO 周标签，如 2026-08-14 -> '2026-W33'；解析失败返回 ''。"""
    s = _fmt_ymd_dash(ymd)
    try:
        y, m, d = (int(p) for p in s.split("-"))
        iso = _ymd_date(y, m, d).isocalendar()
    except Exception:
        return ""
    return f"{iso.year}-W{iso.week:02d}"


def _month_label(ymd: Any) -> str:
    """bar 结束日 -> 月份标签，如 2026-07-31 -> '2026-07'；解析失败返回 ''。"""
    s = _fmt_ymd_dash(ymd)
    try:
        y, m, _d = (int(p) for p in s.split("-"))
    except Exception:
        return ""
    return f"{y}-{m:02d}"


def _code6_from_any(code: Any) -> str:
    s = str(code or "").strip().upper()
    if not s:
        return ""
    # 000001.SZ / SH600000 / SSE.STK.600000 / sh600000 / 600000
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 6:
        return digits[-6:]
    return digits


_RIZHU_CACHE: Dict[str, Any] = {"path": None, "mtime": None, "map": {}}


def _rizhu_disk_cache_path() -> Path:
    """Persistent json cache for the 28MB 日柱 Excel (cold parse ~20s)."""
    return Path(__file__).resolve().parents[4] / "storage" / "astock" / "rizhu_cache.json"


def _default_rizhu_path() -> Optional[Path]:
    """Locate 日柱(1).xlsx under Desktop/股票+卦象 (or common fallbacks)."""
    home = Path.home()
    candidates = [
        home / "Desktop" / "股票+卦象",
        home / "桌面" / "股票+卦象",
        Path(r"C:\Users") / Path.home().name / "Desktop" / "股票+卦象",
    ]
    for folder in candidates:
        if not folder.exists():
            continue
        # Prefer name containing 日柱
        named = sorted(
            [p for p in folder.glob("*.xlsx") if "日柱" in p.name],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if named:
            return named[0]
        # Fallback: largest xlsx in folder (日柱 table is ~30MB)
        big = sorted(
            folder.glob("*.xlsx"),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if big and big[0].stat().st_size > 5_000_000:
            return big[0]
    return None


def _read_rizhu_excel(p: Path) -> Dict[str, str]:
    """Parse code6 -> 日柱 from the Excel workbook (总表/SH/SZ/BJ)."""
    import openpyxl

    out: Dict[str, str] = {}
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    try:
        for sn in wb.sheetnames:
            ws = wb[sn]
            it = ws.iter_rows(values_only=True)
            headers = next(it, None)
            if not headers:
                continue
            hlist = [str(h).strip() if h is not None else "" for h in headers]
            # Find code + 日柱 columns
            code_i = None
            rizhu_i = None
            for i, h in enumerate(hlist):
                if not h:
                    continue
                if code_i is None and (
                    h in ("股票代码", "code", "证券代码", "代码") or "代码" in h
                ):
                    code_i = i
                if rizhu_i is None and (h == "日柱" or h.endswith("日柱")):
                    rizhu_i = i
            if code_i is None:
                continue
            # If no explicit 日柱 header, try common position (col index 8 in sample)
            if rizhu_i is None:
                for i, h in enumerate(hlist):
                    if h and ("日柱" in h or h in ("日干支", "干支")):
                        rizhu_i = i
                        break
            if rizhu_i is None and len(hlist) > 8:
                rizhu_i = 8
            if rizhu_i is None:
                continue
            for row in it:
                if not row or code_i >= len(row):
                    continue
                c6 = _code6_from_any(row[code_i])
                if not c6:
                    continue
                val = row[rizhu_i] if rizhu_i < len(row) else None
                if val is None or str(val).strip() == "":
                    continue
                # Prefer first non-empty; 总表 first usually
                if c6 not in out:
                    out[c6] = str(val).strip()
    finally:
        wb.close()
    return out


def load_rizhu_map(path: Optional[Path] = None) -> Dict[str, str]:
    """Load code6 -> 日柱 string from 日柱 Excel (总表/SH/SZ/BJ).

    The workbook is ~28MB and cold parses in ~20s, so the result is cached
    in memory (per process) and persisted to a json file under storage/ so a
    backend restart does not re-parse it.
    """
    import json

    p = Path(path) if path else _default_rizhu_path()
    if p is None or not p.exists():
        return {}
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    if (
        _RIZHU_CACHE.get("path") == str(p)
        and _RIZHU_CACHE.get("mtime") == mtime
        and _RIZHU_CACHE.get("map")
    ):
        return dict(_RIZHU_CACHE["map"])

    disk = _rizhu_disk_cache_path()
    if str(p) != _RIZHU_CACHE.get("path") or _RIZHU_CACHE.get("mtime") != mtime:
        # try disk cache first
        try:
            if disk.exists():
                j = json.loads(disk.read_text(encoding="utf-8"))
                if (
                    isinstance(j, dict)
                    and j.get("path") == str(p)
                    and j.get("mtime") == mtime
                    and isinstance(j.get("map"), dict)
                ):
                    _RIZHU_CACHE["path"] = str(p)
                    _RIZHU_CACHE["mtime"] = mtime
                    _RIZHU_CACHE["map"] = j["map"]
                    return dict(j["map"])
        except Exception:
            pass

    out = _read_rizhu_excel(p)

    _RIZHU_CACHE["path"] = str(p)
    _RIZHU_CACHE["mtime"] = mtime
    _RIZHU_CACHE["map"] = out
    # persist for future processes
    try:
        disk.parent.mkdir(parents=True, exist_ok=True)
        disk.write_text(
            json.dumps(
                {"path": str(p), "mtime": mtime, "map": out},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass
    return dict(out)


# ---- 日柱补齐：Excel 表外的次新股 / ETF 按上市日期推算 60 甲子 ----

_GAN = "甲乙丙丁戊己庚辛壬癸"
_ZHI = "子丑寅卯辰巳午未申酉戌亥"
_RIZHU_ANCHOR = _ymd_date(1899, 12, 22)  # 甲子日


def _rizhu_from_list_date(ymd: int) -> str:
    """上市日期 → 日干支（60 甲子），口径与 日柱(1).xlsx 一致（上市日当天干支）。"""
    d = _ymd_date(ymd // 10000, (ymd // 100) % 100, ymd % 100)
    n = (d - _RIZHU_ANCHOR).days % 60
    return _GAN[n % 10] + _ZHI[n % 12]


def _rizhu_list_dates_cache_path() -> Path:
    return Path(__file__).resolve().parents[4] / "storage" / "astock" / "rizhu_list_dates.json"


# 元数据缓存：code6 -> (上市日期, 名称)，股票与 ETF 分开。list_date 用于日柱推算，
# name 用于补齐 Tushare-only 部署（缺 universe.json/TDX/forecast 快照）下全空的 name 列。
_SYMBOL_META_CACHE: Dict[str, Any] = {}


def _empty_meta() -> Tuple[Dict[str, int], Dict[str, int], Dict[str, str], Dict[str, str]]:
    return {}, {}, {}, {}


def _load_symbol_meta_cache() -> Tuple[Dict[str, int], Dict[str, int], Dict[str, str], Dict[str, str]]:
    """读 code6 -> (list_date | name) 的股票/ETF 缓存（rizhu_list_dates.json）。

    兼容旧版 schema：旧文件只存 stocks/etfs 的 list_date，无 stock_names/etf_names，
    缺失时按空 dict 处理。
    """
    cached = _SYMBOL_META_CACHE.get("data")
    if cached is not None:
        return cached
    import json as _json

    try:
        j = _json.loads(_rizhu_list_dates_cache_path().read_text(encoding="utf-8"))
        stocks = {str(k): int(v) for k, v in j.get("stocks", {}).items()}
        etfs = {str(k): int(v) for k, v in j.get("etfs", {}).items()}
        stock_names = {str(k): str(v) for k, v in j.get("stock_names", {}).items()}
        etf_names = {str(k): str(v) for k, v in j.get("etf_names", {}).items()}
        _SYMBOL_META_CACHE["data"] = (stocks, etfs, stock_names, etf_names)
        # per-code 时效：schema v3 显式记录；v2 只有整体 fetched_at，视为全部同一天；
        # v1 无 fetched_at，全部视为未知（空）。
        ages = _SYMBOL_META_CACHE.get("ages")
        if ages is None:
            pcf = {str(k): str(v) for k, v in (j.get("per_code_fetched") or {}).items()}
            if pcf:
                ages = pcf
            else:
                overall = str(j.get("fetched_at") or "")
                names = set(stock_names) | set(etf_names)
                ages = {c: overall for c in names} if overall else {}
            _SYMBOL_META_CACHE["ages"] = ages
        return stocks, etfs, stock_names, etf_names
    except Exception:
        return _empty_meta()


def _load_symbol_meta_ages() -> Dict[str, str]:
    """code -> 最近一次由 Tushare 全量拉取确认的日期（YYYY-MM-DD，可空）。

    schema v3 显式 per-code；v2 退化整体 fetched_at；v1 全空（视为过期）。
    """
    _load_symbol_meta_cache()
    return dict(_SYMBOL_META_CACHE.get("ages") or {})


def _save_symbol_meta_cache(
    stocks: Dict[str, int],
    etfs: Dict[str, int],
    stock_names: Dict[str, str],
    etf_names: Dict[str, str],
    per_code_fetched: Optional[Dict[str, str]] = None,
) -> None:
    import json as _json

    # per_code_fetched：code -> 最近一次由 Tushare 全量拉取确认的日期。
    # 刷新合并 {**old, **fresh} 时，仅 fresh 覆盖的代码续期，未覆盖的旧记录
    # 沿用原日期——整体 fetched_at 更新不代表所有旧记录变新（GPT6 复核约束）。
    if per_code_fetched is None:
        all_codes = set(stocks) | set(etfs) | set(stock_names) | set(etf_names)
        per_code_fetched = {c: _bq_time.strftime("%Y-%m-%d") for c in all_codes}
    try:
        p = _rizhu_list_dates_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            _json.dumps(
                {
                    "schema_version": 3,
                    "fetched_at": _bq_time.strftime("%Y-%m-%d"),
                    "stocks": stocks,
                    "etfs": etfs,
                    "stock_names": stock_names,
                    "etf_names": etf_names,
                    "per_code_fetched": per_code_fetched,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _SYMBOL_META_CACHE["data"] = (stocks, etfs, stock_names, etf_names)
        _SYMBOL_META_CACHE["ages"] = dict(per_code_fetched)
    except Exception:
        pass


def _code6_from_entry(entry: Any, kind: Optional[str] = None) -> Optional[str]:
    """从 UniverseEntry.symbol（SSE.STK.600000 / SSE.ETF.510300）取 6 位数字码。

    股票/ETF 与指数的代码段存在重叠（000001 同时是上证指数与平安银行），
    因此按 kind 过滤，绝不把指数当作股票/ETF。
    """
    sym = str(getattr(entry, "symbol", "") or "")
    parts = sym.split(".")
    if len(parts) != 3:
        return None
    if kind and parts[1] != kind:
        return None
    code = parts[2]
    return code if code.isdigit() and len(code) == 6 else None


def _fetch_symbol_meta_from_tushare(
    cfg: AStockConfig,
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, str], Dict[str, str]]:
    """全量拉取 A 股与 ETF 的上市日期 + 名称（stock_basic / fund_basic）。

    复用 TushareProvider 的限流/重试/类型化异常；token 取环境变量，
    未配置时由 provider 回退 ts.get_token()。指数被 _code6_from_entry 过滤。
    返回 (stocks, etfs, stock_names, etf_names)。
    """
    import os as _os

    from ..data.providers.base import ProviderUnavailable
    from ..data.providers.tushare import TushareProvider

    token = _os.environ.get("TUSHARE_TOKEN") or _os.environ.get("TS_TOKEN") or None
    try:
        provider = TushareProvider(token=token)
        stocks: Dict[str, int] = {}
        etfs: Dict[str, int] = {}
        stock_names: Dict[str, str] = {}
        etf_names: Dict[str, str] = {}
        # 含北交所：名称/上市日期元数据缓存与数据面（EOD 链 --include-bse）
        # 同口径——否则北交所票日柱/名称列整列空，只能靠 Excel 日柱表凑。
        for e in provider.fetch_universe(include_bse=True):
            c6 = _code6_from_entry(e, "STK")
            if not c6:
                continue
            if getattr(e, "list_date", None):
                stocks[c6] = int(e.list_date)
            nm = str(getattr(e, "name", "") or "").strip()
            if nm:
                stock_names[c6] = nm
        for e in provider.fetch_index_etf_universe():
            c6 = _code6_from_entry(e, "ETF")
            if not c6:
                continue
            if getattr(e, "list_date", None):
                etfs[c6] = int(e.list_date)
            nm = str(getattr(e, "name", "") or "").strip()
            if nm:
                etf_names[c6] = nm
        return stocks, etfs, stock_names, etf_names
    except Exception as exc:
        raise ProviderUnavailable(f"tushare symbol-meta fetch failed: {exc}") from exc


def _ensure_symbol_meta(
    cfg: AStockConfig,
    needed: set,
    *,
    kind: str,
) -> Tuple[Dict[str, int], Dict[str, int], Dict[str, str], Dict[str, str]]:
    """返回股票/ETF 元数据，确保 needed 中代码的指定维度已覆盖（必要时拉 Tushare 并落盘）。

    kind="dates" 时按上市日期覆盖判定，kind="names" 时按名称覆盖判定——两者分开，
    避免旧 schema v1 缓存（只有 list_date、无 name）时 name 补齐不触发拉取。
    list_date 与 name 同源（同一次 stock_basic/fund_basic），拉取一次两者都缓存，
    日柱补齐与 name 补齐不会重复触网。Tushare 不可用时返回已有缓存，静默降级。
    """
    stocks, etfs, stock_names, etf_names = _load_symbol_meta_cache()
    known = (set(stocks) | set(etfs)) if kind == "dates" else (
        set(stock_names) | set(etf_names)
    )
    missing = needed - known
    if not missing:
        return stocks, etfs, stock_names, etf_names
    try:
        f_stocks, f_etfs, f_snames, f_enames = _fetch_symbol_meta_from_tushare(cfg)
    except Exception:
        return stocks, etfs, stock_names, etf_names
    merged_stocks = {**stocks, **f_stocks}
    merged_etfs = {**etfs, **f_etfs}
    merged_snames = {**stock_names, **f_snames}
    merged_enames = {**etf_names, **f_enames}
    # per-code 时效续期：仅本次 fresh 覆盖的代码续到今天，未覆盖的旧记录沿用原日期
    # （整体 fetched_at 不代表旧记录变新，避免过期名称被统一续期后参与计算）。
    ages = _load_symbol_meta_ages()
    today = _bq_time.strftime("%Y-%m-%d")
    fresh_codes = set(f_stocks) | set(f_etfs) | set(f_snames) | set(f_enames)
    for c in fresh_codes:
        ages[c] = today
    _save_symbol_meta_cache(
        merged_stocks, merged_etfs, merged_snames, merged_enames,
        per_code_fetched=ages,
    )
    return merged_stocks, merged_etfs, merged_snames, merged_enames


def ensure_rizhu_coverage(
    cfg: AStockConfig,
    needed_codes: Sequence[str],
    existing: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """用上市日期推算补齐 code6 -> 日柱（Excel 表外的次新股 / ETF）。

    只处理 needed_codes 中尚未有日柱的代码（existing 里的 code6 跳过）；
    优先命中本地上市日期缓存，未命中才调 Tushare 全量刷新并落盘；
    Tushare 不可用时静默降级返回 {}，导出结果与不补齐时一致，
    不因网络问题中断导出。
    """
    base = existing or {}
    missing = {_code6_from_any(c) for c in needed_codes}
    missing = {c6 for c6 in missing if c6 and c6 not in base}
    if not missing:
        return {}
    stocks, etfs, _sn, _en = _ensure_symbol_meta(cfg, missing, kind="dates")
    out: Dict[str, str] = {}
    for c6 in sorted(missing):
        ld = stocks.get(c6) or etfs.get(c6)
        if ld:
            out[c6] = _rizhu_from_list_date(ld)
    return out


def ensure_name_coverage(
    cfg: AStockConfig,
    needed_codes: Sequence[str],
    existing: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """补齐 code6 -> 名称（Tushare-only 部署缺 universe.json/TDX/forecast 快照时 name 全空）。

    与 ensure_rizhu_coverage 共用同一份元数据缓存；只处理 needed_codes 中
    尚未有名称的代码，Tushare 不可用时静默降级返回 {}。
    """
    base = existing or {}
    missing = {_code6_from_any(c) for c in needed_codes}
    missing = {c6 for c6 in missing if c6 and c6 not in base}
    if not missing:
        return {}
    _s, _e, stock_names, etf_names = _ensure_symbol_meta(cfg, missing, kind="names")
    out: Dict[str, str] = {}
    for c6 in sorted(missing):
        nm = stock_names.get(c6) or etf_names.get(c6)
        if nm:
            out[c6] = nm
    return out


# NAMELIKE 名称快照的强制刷新节流：同一进程内最小间隔（秒）。
_LAST_FORCE_NAME_REFRESH_TS = 0.0
_NAME_REFRESH_MIN_INTERVAL_SEC = 3600.0


def ensure_fresh_symbol_names(
    cfg: AStockConfig,
    needed_codes: Sequence[str],
    *,
    max_age_days: int = 7,
    force_refresh: bool = False,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """NAMELIKE 计算用名称快照：返回 (新鲜名称, 全部年龄)，且仅含时效内名称。

    与 ensure_name_coverage 的区别：后者只在「代码缺失」时拉取、已有旧名
    永不刷新；本函数按 per-code fetched 日期判定时效，存在缺失或过期时
    **强制**全量刷新一次（进程级节流），刷新失败时过期名称**不参与返回**
    ——调用方对缺失代码按缺名称策略报错可见，不静默使用过期名（GPT6 约束）。

    返回的 ages 供快照描述/展示用（复核 note 标名称快照日期）。
    """
    global _LAST_FORCE_NAME_REFRESH_TS

    stocks, etfs, stock_names, etf_names = _load_symbol_meta_cache()
    names = {**stock_names, **etf_names}
    ages = _load_symbol_meta_ages()
    needed = {_code6_from_any(c) for c in needed_codes}
    needed = {c6 for c6 in needed if c6}

    def _fresh(c6: str) -> bool:
        d = (ages or {}).get(c6) or ""
        if not d:
            return False
        try:
            from datetime import datetime as _dt

            age_days = (
                _dt.strptime(_bq_time.strftime("%Y-%m-%d"), "%Y-%m-%d").date()
                - _dt.strptime(d, "%Y-%m-%d").date()
            ).days
        except ValueError:
            return False
        return age_days <= max_age_days

    stale = {c6 for c6 in needed if (c6 not in names) or not _fresh(c6)}
    if stale:
        import time as _time

        now_ts = _time.time()
        if force_refresh or (now_ts - _LAST_FORCE_NAME_REFRESH_TS) >= _NAME_REFRESH_MIN_INTERVAL_SEC:
            _LAST_FORCE_NAME_REFRESH_TS = now_ts
            try:
                f_stocks, f_etfs, f_snames, f_enames = _fetch_symbol_meta_from_tushare(cfg)
                merged_stocks = {**stocks, **f_stocks}
                merged_etfs = {**etfs, **f_etfs}
                merged_snames = {**stock_names, **f_snames}
                merged_enames = {**etf_names, **f_enames}
                today = _bq_time.strftime("%Y-%m-%d")
                fresh_codes = set(f_stocks) | set(f_etfs) | set(f_snames) | set(f_enames)
                new_ages = dict(ages)
                for c in fresh_codes:
                    new_ages[c] = today
                _save_symbol_meta_cache(
                    merged_stocks, merged_etfs, merged_snames, merged_enames,
                    per_code_fetched=new_ages,
                )
                names = {**merged_snames, **merged_enames}
                ages = new_ages
            except Exception:
                # 刷新失败：仍使用旧缓存，但过期名称不会通过下方时效过滤
                pass

    fresh_names: Dict[str, str] = {}
    for c6 in needed:
        if c6 in names and _fresh(c6):
            fresh_names[c6] = names[c6]
    return fresh_names, dict(ages)


def _weekly_style_row(
    *,
    week_row: Optional[Dict[str, Any]],
    month_rows: Sequence[Optional[Dict[str, Any]]],
    rizhu: str = "",
    fallback_code: str = "",
    note: str = "",
) -> List[Any]:
    """One stock row in weekly_analysis stock-all layout (周卦列在前、月卦列在后).

    列布局（17 + 4×(月组数-1) 列；非跨月周即 17 列）::

        0 code, 1 name, 2 week_end, 3 open, 4 high, 5 low, 6 close, 7 日柱,
        8 周卦组合, 9 爻辞解释, 10 周·高岛易断, 11 周·倾向,
        12+4k 月卦组合, 13+4k 爻辞解释, 14+4k 月·高岛易断, 15+4k 月·倾向
        （k = 0..月组数-1），末列 数据状态

    「倾向」列为卦象操作信号与高岛断语的共识（▲双好 / ▼双差 / 分歧 / 空），
    周月各自独立判定（同一只股票周卦与月卦结论常不同，不可合并）。

    ``month_rows``：月卦行列表，按起卦月升序（非跨月周 1 组、跨月周 2 组）；
    OHLC 等基础字段的回退取第一组月卦行。

    ``note``：失败行的结构化原因（data_status/error_reason），写入末尾
    "数据状态" 列；正常行保持空串，避免无行情时留下难以解释的空白。
    """
    month_any = next((m for m in month_rows if m), None)
    base = week_row if (week_row and not week_row.get("error")) else month_any
    bar = (week_row or {}).get("bar") or (base or {}).get("bar") or {}
    code = (
        (week_row or {}).get("code")
        or (month_any or {}).get("code")
        or fallback_code
        or ""
    )
    # Prefer 6-digit code like weekly file
    c6 = _code6_from_any(code) or str(code).replace("sh", "").replace("sz", "").replace("bj", "")
    name = (
        (week_row or {}).get("name")
        or (month_any or {}).get("name")
        or ""
    )
    week_end = bar.get("end_date") or bar.get("date") or (week_row or {}).get("query_date")
    row: List[Any] = [
        c6,
        name,
        _fmt_ymd_dash(week_end) if week_end else "",
        bar.get("open") if bar else "",
        bar.get("high") if bar else "",
        bar.get("low") if bar else "",
        bar.get("close") if bar else "",
        rizhu or "",
        _bagua_combo(week_row),
        _bagua_yao_explain(week_row),
        _bagua_gaodao_explain(week_row),
        _bagua_consensus_label(week_row),
    ]
    # 每组月卦固定输出 4 列（组合/爻辞解释/月·高岛易断/月·倾向），组数决定总列数
    for month_row in month_rows:
        row += [
            _bagua_combo(month_row),
            _bagua_yao_explain(month_row),
            _bagua_gaodao_explain(month_row),
            _bagua_consensus_label(month_row),
        ]
    row.append(note)
    return row


def export_bagua_xlsx(
    cfg: AStockConfig,
    *,
    date: Union[str, int],
    period: str = "DAY",
    adjust: str = "tushare_qfq",
    codes: Optional[Sequence[str]] = None,
    all_stocks: bool = True,
    limit: Optional[int] = None,
    path: Optional[Path] = None,
) -> Path:
    """Export multi-stock / full-market hexagrams to xlsx (single period).

    Default is full-market (``all_stocks=True``). Returns the written path.
    """
    return export_bagua_multi_period_xlsx(
        cfg,
        date=date,
        periods=[period],
        adjust=adjust,
        codes=codes,
        all_stocks=all_stocks,
        limit=limit,
        path=path,
    )


def _try_multiperiod_shared_materialize(
    cfg: AStockConfig,
    *,
    code: str,
    asof: int,
    periods: Sequence[str],
    adjust: str,
    session: Optional["BaguaPlaneSession"],
    calc: Optional[BaguaCalculator],
    asof_map: Optional[Dict[str, int]],
) -> Optional[Dict[str, Dict[str, Any]]]:
    """多周期快路径：物化键相同的周期只做一次仓库加载。

    返回 None 表示不适用或中途失败，调用方应回退到逐周期 query_bagua
    原路径（legacy TDX 后备、standard_qfq、错误行语义都在那条路上）。
    """
    if session is None or calc is None:
        return None
    try:
        adj = normalize_adjust_mode(adjust)
    except ValueError:
        return None
    if adj not in ("raw", "tushare_qfq"):
        return None  # standard_qfq / asof_forward_qfq 保持逐周期路径
    try:
        std = normalize_query_code(code)
    except ValueError:
        return None
    try:
        symbol_type = classify_symbol(code)
        if symbol_type in ("index", "etf"):
            # 指数/ETF 固定走 raw 面（与单周期入口一致）
            return _multiperiod_index_etf_shared(
                cfg,
                std=std,
                symbol_type=symbol_type,
                asof=asof,
                periods=periods,
                requested_adjust=adj,
                calc=calc,
                asof_map=asof_map,
            )

        resolutions: Dict[str, Tuple[int, "BaguaSymbolResolution"]] = {}
        for per in periods:
            per_asof = asof_map.get(per, asof) if asof_map else asof
            resolutions[per] = (
                per_asof,
                session.resolve_symbol(std, asof=per_asof),
            )
        bars_by_key: Dict[tuple, List[DayBar]] = {}
        out: Dict[str, Dict[str, Any]] = {}
        for per in periods:
            per_asof, res = resolutions[per]
            key = res.materialize_key
            if key not in bars_by_key:
                bars_by_key[key] = session.materialize_symbol(res)
            adj_meta = _warehouse_adj_meta(adj, session.build_meta(res))
            out[per] = _assemble_stock_bagua_result(
                cfg,
                std=std,
                asof=per_asof,
                per=per,
                adj=adj,
                calc=calc,
                day_bars=bars_by_key[key],
                adj_meta=adj_meta,
            )
        return out
    except Exception as e:
        # 回退到逐周期路径是正确行为（那条路是唯一权威实现），但快路径
        # 自身若出 bug 不应无声无息——debug 级别留痕，不干扰正常回退。
        logger.debug(
            "multiperiod fast path fallback for %s: %s: %s",
            code, type(e).__name__, e,
        )
        return None


def _etf_warehouse_adj_meta(
    wmeta: Dict[str, Any], requested_adjust: str
) -> Dict[str, Any]:
    """指数/ETF 仓库数据面的 adj_meta（字段与单周期入口完全一致）。"""
    ds_source = wmeta.get("dataset_source")
    ds_adjust = wmeta.get("dataset_adjustment")
    src_desc = (
        "Tushare 数据仓库"
        if ds_source == "tushare"
        else f"数据仓库({ds_source}/{ds_adjust})"
    )
    return {
        "adjust": "raw",
        "price_plane": "L2_trade_price",
        "price_format": f"未复权（指数/ETF 无复权口径，{src_desc}，两位小数）",
        "signal_adjust": "raw",
        "model": "warehouse",
        "dataset_id": wmeta.get("dataset_id"),
        "dataset_source": ds_source,
        "dataset_adjustment": ds_adjust,
        "dataset_status": wmeta.get("dataset_status"),
        "legacy_fallback": False,
        "requested_adjust": requested_adjust,
    }


def _etf_legacy_adj_meta(requested_adjust: str) -> Dict[str, Any]:
    """指数/ETF 通达信 day 文件后备面的 adj_meta（镜像单周期入口 legacy 分支）。"""
    return {
        "adjust": "raw",
        "price_plane": "L2_trade_price",
        "price_format": "未复权（指数/ETF 无复权口径，通达信本地 day 文件，两位小数）",
        "signal_adjust": "raw",
        "model": "legacy_day_file",
        "dataset_id": None,
        "dataset_source": "legacy_tdx_day",
        "dataset_adjustment": "none",
        "dataset_status": "legacy",
        "legacy_fallback": True,
        "requested_adjust": requested_adjust,
    }


def _multiperiod_index_etf_shared(
    cfg: AStockConfig,
    *,
    std: str,
    symbol_type: str,
    asof: int,
    periods: Sequence[str],
    requested_adjust: str,
    calc: BaguaCalculator,
    asof_map: Optional[Dict[str, int]],
) -> Dict[str, Dict[str, Any]]:
    """指数/ETF 多周期共享物化。

    与股票路径被正式产品面锁定不同，指数/ETF 在仓库中可能存在多个快照
    代次；逐周期独立解析会按"最近 cutoff"点时语义选中不同代次（如 WEEK
    落在新快照、MONTH 因锚点更近落在旧快照），导致同一 ETF 物化两次。
    因此这里先做**锚点面钉定**：以最晚查询日解析一次，若该面覆盖全部
    周期查询日（first <= min(asofs)），则全部周期共享同一份物化——与
    股票路径的"同一 manifest 单次物化"对齐。代价是非锚点周期的数据集
    溯源字段（adjust_meta.dataset_id 等）可能与旧逐周期导出不同（价格与
    卦象完全一致：快照为追加式，历史行内容相同）。

    锚点面不覆盖更早周期时（如新上市 ETF 晚于上月末），退回逐周期独立
    解析；无法解析的周期共享**一次**通达信 day 文件（legacy）加载组装，
    避免逐周期各加载一次。legacy 也失败时抛 FileNotFoundError，由上层
    回退到单周期入口的错误行语义（与旧行为一致）。
    """
    std_id = to_index_etf_std_code(std) or std
    raw_session = _get_plane_session(cfg, "raw")
    per_asofs: Dict[str, int] = {
        per: (asof_map.get(per, asof) if asof_map else asof)
        for per in periods
    }

    # ---- 锚点面钉定：一次解析 + 覆盖校验 + 全周期共享 ----
    anchor_asof = max(per_asofs.values())
    try:
        anchor = raw_session.resolve_symbol(std_id, asof=anchor_asof)
    except FileNotFoundError:
        anchor = None
    if anchor is not None:
        rec_first = int(anchor.record.first_date or 0)
        if rec_first <= min(per_asofs.values()):
            bars = raw_session.materialize_symbol(anchor)
            adj_meta = _etf_warehouse_adj_meta(
                raw_session.build_meta(anchor), requested_adjust
            )
            return {
                per: _assemble_index_etf_bagua_result(
                    cfg,
                    std=std,
                    symbol_type=symbol_type,
                    asof=per_asofs[per],
                    per=per,
                    requested_adjust=requested_adjust,
                    calc=calc,
                    day_bars=bars,
                    adj_meta=adj_meta,
                )
                for per in periods
            }

    # ---- 混合路径：仓库面逐周期独立解析 + 未覆盖周期共享一次 legacy 加载 ----
    resolved: Dict[str, Tuple[int, "BaguaSymbolResolution"]] = {}
    unresolved_asofs: List[int] = []
    for per in periods:
        per_asof = per_asofs[per]
        try:
            resolved[per] = (
                per_asof,
                raw_session.resolve_symbol(std_id, asof=per_asof),
            )
        except FileNotFoundError:
            if per_asof not in unresolved_asofs:
                unresolved_asofs.append(per_asof)
    legacy_bars: Optional[List[DayBar]] = None
    if unresolved_asofs:
        legacy_bars = load_index_etf_day_bars(cfg, std)

    bars_by_key: Dict[tuple, List[DayBar]] = {}
    out: Dict[str, Dict[str, Any]] = {}
    for per in periods:
        per_asof = per_asofs[per]
        if per in resolved:
            _, res = resolved[per]
            key = res.materialize_key
            if key not in bars_by_key:
                bars_by_key[key] = raw_session.materialize_symbol(res)
            adj_meta = _etf_warehouse_adj_meta(
                raw_session.build_meta(res), requested_adjust
            )
            bars = bars_by_key[key]
        else:
            adj_meta = _etf_legacy_adj_meta(requested_adjust)
            bars = legacy_bars
        out[per] = _assemble_index_etf_bagua_result(
            cfg,
            std=std,
            symbol_type=symbol_type,
            asof=per_asof,
            per=per,
            requested_adjust=requested_adjust,
            calc=calc,
            day_bars=bars,
            adj_meta=adj_meta,
        )
    return out


def _query_bagua_periods_for_code(
    cfg: AStockConfig,
    *,
    code: str,
    asof: int,
    periods: Sequence[str],
    adjust: str,
    session: Optional["BaguaPlaneSession"] = None,
    calc: Optional[BaguaCalculator] = None,
    asof_map: Optional[Dict[str, int]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Compute bagua for one code across multiple periods.

    默认尝试快路径（WEEK/MONTH 共享一次物化）；不适用的口径或快路径
    失败时回退到逐周期 query_bagua——该循环同时是 legacy/标准前复权/
    错误行的唯一权威实现。
    """
    fast = _try_multiperiod_shared_materialize(
        cfg,
        code=code,
        asof=asof,
        periods=periods,
        adjust=adjust,
        session=session,
        calc=calc,
        asof_map=asof_map,
    )
    if fast is not None:
        return fast
    out: Dict[str, Dict[str, Any]] = {}
    for per in periods:
        per_asof = asof_map.get(per, asof) if asof_map else asof
        try:
            # 伪周期键（MONTH2）映射回真实聚合周期；错误行的 period 字段
            # 保留伪键，导出"数据状态"列可区分是哪一组月卦失败
            out[per] = query_bagua(
                cfg,
                code=code,
                date=per_asof,
                period=_agg_period(per),
                adjust=adjust,
                session=session,
                calc=calc,
            )
        except Exception as e:
            try:
                std = normalize_query_code(code)
                disp = display_code(std)
            except Exception:
                std = ""
                disp = str(code)
            name = ""
            try:
                name = resolve_stock_name(cfg, disp, std_code=std or None) or ""
            except Exception:
                pass
            # 结构化失败原因：导出行据此展示，避免无行情时只留空白
            if isinstance(e, FileNotFoundError):
                data_status = "no_data"
            elif isinstance(e, SourceDisabledError):
                data_status = "source_disabled"
            else:
                data_status = "error"
            out[per] = {
                "ok": False,
                "code": disp,
                "name": name,
                "display": display_code_with_name(disp, name) if name else disp,
                "std_code": std,
                "symbol_type": classify_symbol(code),
                "query_date": per_asof,
                "period": per,
                "adjust": adjust,
                "data_status": data_status,
                "error_reason": str(e),
                "error": str(e),
            }
    return out


# ---------------------------------------------------------------------------
# 跟踪页周/月卦展示信息（结果缓存 + 状态语义）
# ---------------------------------------------------------------------------
#
# 背景（2026-09-16 性能整改）：L2 周明细接口原先在返回前逐票现算周卦+月卦，
# 实测 739 行的一周 26.7s 里 99.7% 花在这里，整张列表（连同只有价格与收益
# 的字段）都被挡在卦象计算后面。除了把卦象拆到列表之后补齐，还需要一个
# 「重复进入 / 多规则命中同一票 / 反复切周」可复用的结果缓存。
#
# 缓存失效边界（用户明确要求「缓存随数据版本失效」）：
#   键含两个价格面各自解析出的 **materialize_key**（虚拟 manifest 的
#   dataset_id + manifest_sha256 + blob_sha256）。overlay_v1 下 dataset_id 内嵌
#   delta watermark 与提交序号，每次行情更新都会换代 → 旧卦象自然失效；
#   知识库（bagua_384.json）按 路径+大小+mtime 指纹入键，语料更新同样失效。
#   两个面都解析不出符号时不写缓存（无行情/测试环境走原路径，不产出脏条目）。
_BAGUA_INFO_CACHE_MAX = 4096
_bagua_info_cache: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
_bagua_info_cache_lock = threading.Lock()
_bagua_info_cache_stats: Dict[str, int] = {"hit": 0, "miss": 0}

# 知识库计算器缓存：bagua_384.json 约 500KB，进程内不必按请求/按股票重复解析
_CALC_CACHE: Dict[str, BaguaCalculator] = {}
_CALC_CACHE_MAX = 4

#: 跟踪页周/月卦的价格口径尝试顺序（正式 L1 前复权优先，缺数据回退正式 L2）
BAGUA_INFO_ADJUST_ATTEMPTS: Tuple[str, ...] = ("tushare_qfq", "raw")


def _file_fingerprint(path: Any) -> str:
    """文件指纹（大小 + mtime 秒）：语料替换后缓存必须失效。"""
    try:
        st = Path(path).stat()
    except (OSError, TypeError, ValueError):
        return f"{path}:missing"
    return f"{path}:{st.st_size}:{int(st.st_mtime)}"


def get_bagua_calculator(cfg: AStockConfig) -> Optional[BaguaCalculator]:
    """知识库计算器（按文件指纹缓存）；未配置知识库返回 None。

    语料损坏/缺失时 fail-soft 返回 None（记 warning）：调用方据此把该票标成
    「计算失败」，而不是让整张明细页 500。知识库本身在导入/同步环节校验。
    """
    path = getattr(cfg, "bagua_json", None)
    if not path:
        return None
    fp = _file_fingerprint(path)
    hit = _CALC_CACHE.get(fp)
    if hit is not None:
        return hit
    try:
        calc = BaguaCalculator.from_json(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("bagua knowledge base unreadable (%s): %s", path, e)
        return None
    if len(_CALC_CACHE) >= _CALC_CACHE_MAX:
        _CALC_CACHE.clear()
    _CALC_CACHE[fp] = calc
    return calc


def bagua_period_asof_map(
    asof: int,
    cfg: Optional[Any] = None,
    *,
    open_dates: Optional[Sequence[int]] = None,
) -> Dict[str, int]:
    """周/月卦各自的起卦锚点（月卦 = 目标周所在自然月的上一自然月月末）。

    传 ``cfg``（或显式 ``open_dates``）时按真实交易日历切段，节假日休市
    不计（见 ``_month_attributions``）；都不传时退化为周一~周五近似。
    """
    a = int(asof)
    if open_dates is None and cfg is not None:
        open_dates = _trading_open_dates_for_week(cfg, a)
    attrs = _month_attributions(a, open_dates=open_dates)
    return {"WEEK": a, "MONTH": int(attrs[0]["cast_asof"]) if attrs else a}


def _plane_version_keys(
    cfg: AStockConfig, std_code: str, asof_map: Dict[str, int]
) -> Optional[Tuple[tuple, ...]]:
    """两个价格面 × 各周期锚点解析出的数据版本键。

    返回 None = 无法确定版本（面不可用/符号不可解析）：此时不读也不写缓存，
    宁可多算一次，也不能让版本不明的结果进缓存并在行情更新后继续被复用。
    """
    keys: list = []
    for plane in BAGUA_INFO_ADJUST_ATTEMPTS:
        try:
            session = _get_plane_session(cfg, plane)
        except Exception:  # noqa: BLE001 — 面无该符号/无可读仓库 → 不缓存
            return None
        for per in ("WEEK", "MONTH"):
            per_asof = int(asof_map.get(per, asof_map.get("WEEK") or 0))
            try:
                res = session.resolve_symbol(std_code, asof=per_asof)
            except FileNotFoundError:
                # 该面没有这只票（新上市/退市/停牌）——是确定的版本事实，
                # 记进键里：将来这个面补齐了数据，键会变，缓存自然失效。
                keys.append((plane, per, "no_symbol"))
                continue
            except Exception:  # noqa: BLE001
                return None
            keys.append((plane, per) + tuple(res.materialize_key))
    return tuple(keys)


def _period_state_and_combo(row: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """单周期行的状态与卦象组合：``(ok|empty|error, combo)``。

    - ``error``：行缺失/查询抛错（``data_status`` 非 no_data），如实标失败；
    - ``empty``：数据面正常但该锚点算不出卦（no_data、缺语料条目）；
    - ``ok``   ：拿到非空组合。
    """
    if not row or not row.get("ok"):
        if row is None or row.get("data_status") != "no_data":
            return "error", ""
        return "empty", ""
    combo = _bagua_combo(row)
    return ("ok", combo) if combo else ("empty", "")


def _bagua_week_month_info_uncached(
    cfg: AStockConfig,
    *,
    code: str,
    asof: int,
    asof_map: Dict[str, int],
    calc: Optional[BaguaCalculator],
) -> Dict[str, Any]:
    """逐口径尝试计算周卦+月卦（缓存未命中时的唯一计算入口）。

    state 语义（前端据此区分「加载中/无数据/失败」，绝不含糊）：
    - ``ok``    拿到周卦组合，bagua 有周/月面板数据；
    - ``empty`` 数据面正常但算不出周卦（该锚点无 K 线/新上市/长期停牌）；
    - ``error`` 口径查询本身抛错（数据缺失或查询失败），如实标失败而非无数据。

    **周与月各自记账**（用户 2026-09-16 复核）：``week_state`` / ``month_state``
    独立返回，月卦查询失败时不得把整体标成 ok——那会把「只拿到周卦」当成完整
    成功并写进缓存，用户重试也只能看到同一个残缺结论。周卦成功、月卦失败时：
    state=ok（周卦是真的）、month_state=error（前端的月卦面板如实标失败），
    且调用方不得缓存（见 ``bagua_week_month_info``）。
    """
    info: Dict[str, Any] = {
        "week_gua": "",
        "bagua": None,
        "state": "empty",
        "week_state": "empty",
        "month_state": "empty",
        "adjust": "",
    }
    saw_week_error = False
    saw_month_error = False
    fallback_month = None  # 周卦没算出来、但月卦成功的兜底（如实展示月卦）
    for adj in BAGUA_INFO_ADJUST_ATTEMPTS:
        try:
            session = _get_plane_session(cfg, adj)
        except Exception:  # noqa: BLE001 — 该价格面不可用，换下一口径
            saw_week_error = True
            saw_month_error = True
            continue
        try:
            res = _query_bagua_periods_for_code(
                cfg,
                code=code,
                asof=asof,
                periods=["WEEK", "MONTH"],
                adjust=adj,
                session=session,
                calc=calc,
                asof_map=asof_map,
            )
        except Exception:  # noqa: BLE001
            saw_week_error = True
            saw_month_error = True
            continue
        m = res.get("MONTH")
        month_state, month_combo = _period_state_and_combo(m)
        if month_state == "error":
            saw_month_error = True
        week_state, week_combo = _period_state_and_combo(res.get("WEEK"))
        if week_state == "error":
            saw_week_error = True
        if week_state != "ok" or not week_combo:
            # 周卦这次没出来：月卦若成功先留底（不因周卦缺失就丢掉真实拿到的月卦）
            if month_state == "ok" and month_combo and fallback_month is None:
                fallback_month = (adj, m, month_combo)
            continue
        info["week_gua"] = week_combo
        info["adjust"] = adj
        info["week_state"] = "ok"
        info["month_state"] = month_state
        info["bagua"] = {
            "week": {
                "combo": week_combo,
                "yao_explain": _bagua_yao_explain(res.get("WEEK")),
                "gaodao": _bagua_gaodao_explain(res.get("WEEK")),
                "consensus": _bagua_consensus_label(res.get("WEEK")) or "一般",
                "action_signal": str(
                    (res["WEEK"].get("bagua") or {}).get("action_signal") or ""
                ),
            },
            "month": (
                {
                    "combo": month_combo,
                    "yao_explain": _bagua_yao_explain(m),
                    "gaodao": _bagua_gaodao_explain(m),
                    "consensus": _bagua_consensus_label(m) or "一般",
                    "action_signal": str((m.get("bagua") or {}).get("action_signal") or ""),
                }
                if month_combo
                else None
            ),
        }
        info["state"] = "ok"
        return info
    info["week_state"] = "error" if saw_week_error else "empty"
    info["state"] = info["week_state"]
    info["month_state"] = "error" if saw_month_error else "empty"
    if fallback_month is not None:
        fb_adj, m, month_combo = fallback_month
        info["month_state"] = "ok"
        info["adjust"] = fb_adj
        info["bagua"] = {
            "week": None,
            "month": {
                "combo": month_combo,
                "yao_explain": _bagua_yao_explain(m),
                "gaodao": _bagua_gaodao_explain(m),
                "consensus": _bagua_consensus_label(m) or "一般",
                "action_signal": str((m.get("bagua") or {}).get("action_signal") or ""),
            },
        }
    return info


def bagua_week_month_info(
    cfg: AStockConfig,
    *,
    code: str,
    asof: int,
    asof_map: Optional[Dict[str, int]] = None,
    calc: Optional[BaguaCalculator] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """单票在 asof 锚点下的周卦/月卦展示信息（跟踪页与批量补齐接口唯一实现）。

    与每周导出 Excel 同源口径：正式 L1（tushare_qfq）优先，无数据回退正式 L2
    （raw）；周卦与月卦共享一次物化（``_query_bagua_periods_for_code`` 快路径）。

    返回 dict：``{"week_gua", "bagua", "state", "adjust", "cached"}``。
    指数/ETF 走各自的价格面解析（锚点钉定），不参与本缓存。
    """
    a = int(asof)
    amap = (
        asof_map if asof_map is not None else bagua_period_asof_map(a, cfg=cfg)
    )
    calc = calc if calc is not None else get_bagua_calculator(cfg)

    std = ""
    cache_key: Optional[tuple] = None
    if use_cache:
        try:
            std = normalize_query_code(code)
            if classify_symbol(code) not in ("index", "etf"):
                version_keys = _plane_version_keys(cfg, std, amap)
                if version_keys is not None:
                    cache_key = (
                        std,
                        a,
                        int(amap.get("MONTH", a)),
                        version_keys,
                        _file_fingerprint(getattr(cfg, "bagua_json", "")),
                    )
        except Exception:  # noqa: BLE001 — 键不可确定则退化为不缓存
            cache_key = None

    if cache_key is not None:
        with _bagua_info_cache_lock:
            hit = _bagua_info_cache.get(cache_key)
            if hit is not None:
                _bagua_info_cache.move_to_end(cache_key)
                _bagua_info_cache_stats["hit"] += 1
        if hit is not None:
            out = dict(hit)
            out["cached"] = True
            out["bagua"] = copy.deepcopy(hit.get("bagua"))
            return out

    info = _bagua_week_month_info_uncached(
        cfg, code=code, asof=a, asof_map=amap, calc=calc
    )
    info["cached"] = False
    # 失败结果不入缓存：否则前端「重试」只是回放同一个失败结论，而失败多半是
    # 瞬时 IO/数据面问题（无数据 empty 是版本确定的事实，可以缓存）。
    # 月卦失败同样算失败——只拿到周卦不能缓存成「完整成功」，否则月卦永远
    # 不会被重算（用户 2026-09-16 复核指出的问题）。
    cacheable = info.get("state") != "error" and info.get("month_state") != "error"
    if cache_key is not None and cacheable:
        with _bagua_info_cache_lock:
            _bagua_info_cache_stats["miss"] += 1
            _bagua_info_cache[cache_key] = copy.deepcopy(info)
            _bagua_info_cache.move_to_end(cache_key)
            while len(_bagua_info_cache) > _BAGUA_INFO_CACHE_MAX:
                _bagua_info_cache.popitem(last=False)
    return info


def clear_bagua_info_cache() -> None:
    """清空周/月卦结果缓存与知识库计算器缓存（测试与手工排查用）。"""
    with _bagua_info_cache_lock:
        _bagua_info_cache.clear()
        _bagua_info_cache_stats["hit"] = 0
        _bagua_info_cache_stats["miss"] = 0
    _CALC_CACHE.clear()


def bagua_info_cache_stats() -> Dict[str, int]:
    """缓存命中/未命中计数（供排查与计时接口透出）。"""
    with _bagua_info_cache_lock:
        return dict(_bagua_info_cache_stats)


def _note_reason(text: Any, limit: int = 80) -> str:
    """把异常/失败原因压缩为 meta note 安全的单行文本。

    换行与半角/全角分号会破坏 ``；``/``;`` 拼接的 note 与
    ``indicator_review_placeholders`` 键值对，统一替换为全角逗号并截断。"""
    s = " ".join(str(text or "").split())
    s = s.replace(";", "，").replace("；", "，")
    return s[:limit]


_EXCEL_FORMULA_LEAD = ("=", "+", "-", "@")

# openpyxl / XML 1.0 不允许的字符：C0（保留 \t\n\r）、\x7f、C1、U+FFFE/U+FFFF
# 与孤立代理（UTF-8 编码必炸）。单元格清洗后再套公式前缀。
_EXCEL_ILLEGAL_CHARS = frozenset(
    [chr(c) for c in range(0x00, 0x09)]
    + [chr(c) for c in range(0x0B, 0x0D)]
    + [chr(c) for c in range(0x0E, 0x20)]
    + [chr(c) for c in range(0x7F, 0xA0)]
    + ["\ufffe", "\uffff"]
) | frozenset(chr(c) for c in range(0xD800, 0xE000))

_EXCEL_MAX_CELL_LEN = 32767


def _excel_safe_cell(value: Any) -> Any:
    """清洗 + 防 Excel 公式注入。

    字符串先移除/替换 Excel 与 XML 非法的控制字符/非字符/孤立代理；以
    ``=+-@`` 开头的先截到 32766 再加前缀单引号（保证含前缀后不超 32767），
    其余截到 32767，使 openpyxl 落成普通文本（data_type='s'）而非公式。
    数值/日期/None 原样返回。
    """
    if isinstance(value, str):
        if any(ch in _EXCEL_ILLEGAL_CHARS for ch in value):
            value = "".join(
                "_" if ch in _EXCEL_ILLEGAL_CHARS else ch for ch in value
            )
        if value[:1] in _EXCEL_FORMULA_LEAD:
            value = "'" + value[:_EXCEL_MAX_CELL_LEN - 1]
        elif len(value) > _EXCEL_MAX_CELL_LEN:
            value = value[:_EXCEL_MAX_CELL_LEN]
    return value


def _display_width(value: Any) -> float:
    """Approx cell width: CJK / full-width chars count as 2 units."""
    s = "" if value is None else str(value)
    w = 0.0
    for ch in s:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
            or 0x2E80 <= code <= 0x4DBF
        ):
            w += 2.0
        else:
            w += 1.0
    return w


def _autofit_columns(
    ws: Any, *, max_width: float = 90.0, min_width: float = 8.0, min_row: int = 1
) -> None:
    """Set column widths to fit content (combo columns get generous room).

    ``min_row`` 让规则 sheet 跳过表头上方的规则说明区：说明文本很长，
    算进列宽会把 name 列撑到上限，而它在右侧空单元格上自然溢出即可。
    """
    from openpyxl.utils import get_column_letter

    max_col = ws.max_column
    for col_idx in range(1, max_col + 1):
        letter = get_column_letter(col_idx)
        best = min_width
        for row in ws.iter_rows(
            min_row=min_row, min_col=col_idx, max_col=col_idx, values_only=True
        ):
            val = row[0] if row else None
            w = _display_width(val) + 2
            if w > best:
                best = w
        ws.column_dimensions[letter].width = min(max(best, min_width), max_width)


def _export_sheet_rows(
    cfg: AStockConfig,
    *,
    pool: Sequence[str],
    asof: int,
    query_pers: Sequence[str],
    adjust: str,
    session: Optional["BaguaPlaneSession"],
    calc: BaguaCalculator,
    asof_map: Dict[str, int],
    rizhu_map: Dict[str, str],
    on_progress: Optional[Any],
    base_idx: int,
    total: int,
    totals: Dict[str, int],
    resolve_names: bool = False,
    name_map: Optional[Dict[str, str]] = None,
) -> Tuple[List[List[Any]], Optional[Dict[str, Any]], List[Optional[Dict[str, Any]]]]:
    """Query bagua for one code pool and build weekly-style sheet rows.

    Returns (rows, first_week_row, first_month_rows)。``first_month_rows``
    按月组（起卦月升序，非跨月周 1 组、跨月周 2 组）记录各组首个成功行，
    与表头的月组列一一对应。``base_idx`` offsets this
    pool inside the combined progress bar and ``total`` is the combined pool
    size. ``resolve_names`` fills empty name cells via ``resolve_stock_name``
    (used for ETF rows, where display names are sparse). ``name_map`` is a
    code6 -> 中文名 fallback (Tushare stock_basic/fund_basic)，用于 Tushare-only
    部署下 name 列全空时的兜底补齐（股票与 ETF 均适用）。
    """
    sheet_rows: List[List[Any]] = []
    first_week_row: Optional[Dict[str, Any]] = None
    month_keys = [p for p in query_pers if p.startswith("MONTH")]
    first_month_rows: List[Optional[Dict[str, Any]]] = [None] * len(month_keys)
    for k, raw_code in enumerate(pool, 1):
        idx = base_idx + k
        per_rows = _query_bagua_periods_for_code(
            cfg,
            code=raw_code,
            asof=asof,
            periods=query_pers,
            adjust=adjust,
            session=session,
            calc=calc,
            asof_map=asof_map,
        )
        week_row = per_rows.get("WEEK")
        month_rows = [per_rows.get(key) for key in month_keys]
        if first_week_row is None and week_row and not week_row.get("error"):
            first_week_row = week_row
        for gi, month_row in enumerate(month_rows):
            if (
                first_month_rows[gi] is None
                and month_row
                and not month_row.get("error")
            ):
                first_month_rows[gi] = month_row
        month_any = next((m for m in month_rows if m), None)
        # 指数行不查 code6 日柱/名称表：000001（上证指数）等与个股撞码，会把
        # 个股日柱/名称写到指数行上；指数名称由指数查询路径自带（白名单）。
        is_index = classify_symbol(str(raw_code)) == "index"
        c6 = _code6_from_any(
            (week_row or {}).get("code")
            or (month_any or {}).get("code")
            or raw_code
        )
        rizhu = "" if is_index else (rizhu_map.get(c6, "") if c6 else "")
        if rizhu:
            totals["rizhu_hit"] += 1
        ok_w = bool(week_row and week_row.get("ok") and not week_row.get("error"))
        ok_m = any(
            bool(m and m.get("ok") and not m.get("error")) for m in month_rows
        )
        if ok_w or ok_m:
            totals["ok"] += 1
        else:
            totals["error"] += 1
        # 失败行的结构化原因（data_status/error_reason），写入"数据状态"列
        note_parts: List[str] = []
        for failed in (week_row, *month_rows):
            if failed and failed.get("error"):
                note_parts.append(
                    "{}[{}]: {}".format(
                        failed.get("period") or "?",
                        failed.get("data_status") or "error",
                        (failed.get("error_reason") or failed.get("error") or "")[:80],
                    )
                )
        row = _weekly_style_row(
            week_row=week_row,
            month_rows=month_rows,
            rizhu=rizhu,
            fallback_code=raw_code,
            note="；".join(note_parts),
        )
        if resolve_names and c6 and not row[1] and ".ETF." in str(raw_code):
            try:
                row[1] = resolve_stock_name(cfg, c6) or ""
            except Exception:
                pass
        if name_map and c6 and not row[1] and not is_index:
            row[1] = name_map.get(c6) or ""
        sheet_rows.append(row)
        if on_progress is not None and (idx == total or idx % 25 == 0 or idx == 1):
            try:
                on_progress(
                    {
                        "phase": "query",
                        "period": "WEEK+MONTH",
                        "period_index": 1,
                        "period_count": 1,
                        "done": idx,
                        "total": total,
                        "ok_count": totals["ok"],
                        "error_count": totals["error"],
                        "code": raw_code,
                    }
                )
            except Exception:
                pass
    return sheet_rows, first_week_row, first_month_rows


def _snapshot_rules_to_review_form(snap: Dict[str, Any]) -> Dict[str, Any]:
    """把契约快照结构转换成导出链路的「review 形态」。

    为什么需要这层转换（阶段 1e 双路径分离，评审第 7 条）：导出侧
    _append_rule_sheet / covered 判定的既有输入是 review_{asof}.json 的
    规则 dict（rule_id / sheet / matched[{code, close}]），快照的逐规则
    结构与之同构但多了 status / failed_codes 字段。写适配层而不是改
    _append_rule_sheet 的签名，是为了让「review JSON 兼容层」一条路径
    保持字节级不动（其他调用方在用），快照只通过本函数进入导出链路——
    两条路径最终汇到同一个交集计算（matched ∩ stock_pool），不引入
    第二种命中语义（契约验收口径：导出与筛选接口同快照同规则必然一致）。

    status=error 的规则不进入转换结果：快照里它是「规则级失败」而非
    「零命中」，端出会冒充完整空结果（screen_snapshots.snapshot_covers
    同口径——缺规则/失败规则必须走现算，不得静默丢 sheet 也不得顶替）。

    status=partial 的规则保留但**携带标注字段**（审查 C-1）：partial =
    部分票评估失败，命中集合非全量——导出侧绝不能静默端出，让用户以为
    名单完整。下游 _append_rule_sheet / meta 需要能看到该状态。
    """
    rules = []
    for r in snap.get("rules") or []:
        if str(r.get("status")) == "error":
            continue
        failed_n = len(r.get("failed_codes") or [])
        rules.append(
            {
                "rule_id": str(r.get("rule_id") or ""),
                "sheet": r.get("sheet", ""),
                "count": int(r.get("count") or 0),
                "matched": [
                    {"code": str(m.get("code")), "close": m.get("close")}
                    for m in (r.get("matched") or [])
                ],
                # partial 标注（审查 C-1）：failed 数量透传，下游可据此在
                # sheet 说明区/meta 标注"命中非全量"
                "snapshot_status": str(r.get("status") or "ok"),
                "snapshot_failed_count": failed_n,
            }
        )
    return {
        "asof": int(snap.get("asof") or 0),
        "generated_at": snap.get("generated_at"),
        "status": str(snap.get("status") or ""),
        "rules": rules,
    }


def _snapshot_covers_export_request(
    snap: Dict[str, Any],
    rule_ids: Sequence[str],
    *,
    current_rule_fps: Optional[Dict[str, str]],
) -> Dict[str, Any]:
    """导出侧快照覆盖判定：直接委托 screen_snapshots.snapshot_covers。

    为什么不自己写判定：覆盖语义（缺规则 / status=error / 指纹不符 →
    不可用）必须与筛选接口的 cache-first 路由完全一致，两个实现会漂移。
    指纹参数 current_rule_fps 由调用方从 screening._current_rule_fingerprints
    取（当前注册表的唯一指纹来源）；这里只做纯函数转发，便于导出单测。
    """
    from . import screen_snapshots as ss

    return ss.snapshot_covers(
        snap, [str(x) for x in rule_ids], current_rule_fps=current_rule_fps
    )


def _load_export_snapshot_for_week(
    cfg: AStockConfig, asof: int
) -> Optional[Dict[str, Any]]:
    """导出侧读取「信号周已发布快照」，带健全性预检。

    为什么预检而不是直接用：契约 §0 统计/读取只认 published 指针，但指针
    指向的文件也可能 status 非 ok（发布门槛历史上未过/手工修复中途）或
    week_id 与信号日不符——这些都不是导出侧的错误，按「当作无快照」落回
    旧路径（review JSON 兼容层），导出绝不因此失败。
    """
    from . import screen_snapshots as ss

    try:
        snap = ss.load_published_snapshot_for_week(cfg, int(asof))
    except Exception:  # noqa: BLE001  快照读不出来 = 没有快照，不阻断导出
        return None
    if snap is None:
        return None
    if str(snap.get("status") or "") != "ok":
        return None
    try:
        if int(snap.get("asof") or 0) != int(asof):
            return None
        if int(snap.get("week_id") or 0) != int(asof):
            return None
    except (TypeError, ValueError):
        return None
    return snap


def _compute_rules_for_export(
    cfg: AStockConfig,
    asof: int,
    rule_ids: Sequence[str],
    *,
    codes: Optional[Sequence[str]] = None,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """导出侧即时计算信号规则命中（勾选了周五链未预计算的规则时）。

    包装 run_weekly_review：persist=False（绝不读写 review_{asof}.json，
    防污染周五链产物）；异常不外抛，降级为带 error_note 的 dict——
    调用方据此跳过对应 sheet 并记 meta，导出不因此失败。
    codes 传导出票池（全市场导出为 None 即全市场口径；「导出输入的
    股票」只扫输入票，秒级）。
    """
    from .indicator_review import run_weekly_review

    def _prog(info: Dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                {
                    # 导出 job 进度格式：period 文本标注阶段 + done/total
                    "period": "信号计算",
                    "period_index": 1,
                    "period_count": 1,
                    "done": info.get("done") or 0,
                    "total": info.get("total") or 0,
                    "ok_count": info.get("done") or 0,
                    "error_count": 0,
                    "message": info.get("message") or "",
                }
            )
        except Exception:  # noqa: BLE001
            pass

    try:
        return run_weekly_review(
            cfg,
            asof,
            rule_ids=rule_ids,
            codes=codes,
            persist=False,
            on_progress=_prog if on_progress is not None else None,
        )
    except Exception as e:  # noqa: BLE001
        return {
            "asof": int(asof),
            "status": "error",
            "error_note": f"即时计算失败（规则 {'、'.join(rule_ids)}）: {e}",
            "rules": [],
        }


_RULE_SOURCE_CN = {
    "user": "用户规则",
    "builtin": "内置规则",
    "system": "系统规则",
}
_RULE_ASOF_LABEL = {
    "precomputed": "周五链预计算复核日",
    "computed": "导出时即时计算日",
    "snapshot": "已发布快照信号日",
    "placeholder": "占位空表（无命中数据）",
}


def _preset_index_pool() -> List[str]:
    """大盘指数基线池（INDEX_WATCHLIST → 标准代码，去重）。

    指数单独成表：没有复权概念、也没有上市日期，不参与 ``limit`` 裁剪
    （主表被裁时指数仍在），也不并入 ``ensure_rizhu_coverage``——指数
    code6（000001/399001 等）与股票撞码，按股票元数据推算会把个股日柱
    写到指数行上。
    """
    out: List[str] = []
    seen: set = set()
    for item in INDEX_WATCHLIST:
        std = to_index_etf_std_code(str(item.get("code") or ""))
        if std and std not in seen:
            seen.add(std)
            out.append(std)
    return out


def _brief_text(value: Any, limit: int) -> str:
    """说明区文本：压成单行再截断（单元格内换行会打乱 key/value 区块的读法）。"""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text


def _version_label(version: Any) -> str:
    """规则版本显示：TN6 导入规则的 version 是内容哈希（``source:xxxx`` /
    ``content:xxxx``），按「来源文件哈希 xxxx」呈现，避免出现读不通的
    ``vsource:xxxx``；普通版本号才加 ``v`` 前缀。"""
    v = str(version or "").strip()
    if not v:
        return ""
    if ":" in v:
        kind, _, digest = v.partition(":")
        kind_cn = {"source": "来源文件哈希", "content": "内容哈希"}.get(kind, kind)
        return f"{kind_cn} {digest}".strip()
    return f"v{v}"


def _rule_brief_meta(cfg: AStockConfig, rule_id: str) -> Dict[str, Any]:
    """规则说明区的规则元数据；规则被删除/解析失败时返回空 dict（不阻断导出）。

    内置 TN6 规则的 description 常为空，此时回退到公式原文开头——否则说明区
    只剩 ID 与日期，达不到「看懂为什么选中」的目的。``include_formula=True``
    只为取公式原文，写入前截断，不整段附公式。
    """
    rid = str(rule_id or "").strip()
    if not rid:
        return {}
    try:
        from .rules import RuleService

        pub = RuleService(cfg).get_rule(rid, include_formula=True)
    except Exception:  # noqa: BLE001
        return {}
    description = _brief_text(pub.get("description"), 300)
    return {
        "name": _brief_text(pub.get("name"), 60),
        "source": str(pub.get("source") or ""),
        "category": _brief_text(pub.get("category"), 20),
        "version": _brief_text(pub.get("version"), 20),
        "description": description,
        "formula_note": "" if description else _brief_text(pub.get("formula_text"), 400),
    }


def _rule_brief_rows(cfg: AStockConfig, brief: Dict[str, Any]) -> List[Tuple[str, str]]:
    """规则 sheet 顶部说明区：解释该表股票按哪条规则、哪个基准日选出来。"""
    rid = str(brief.get("rule_id") or "").strip()
    meta = _rule_brief_meta(cfg, rid)
    source_kind = str(brief.get("source_kind") or "")
    rows: List[Tuple[str, str]] = [
        ("规则名称", meta.get("name") or rid or "（未命名规则）"),
    ]
    ident = " · ".join(
        part
        for part in (
            rid,
            _RULE_SOURCE_CN.get(meta.get("source", ""), meta.get("source", "")),
            meta.get("category", ""),
            _version_label(meta.get("version")),
        )
        if part
    )
    rows.append(("规则ID / 来源", ident or rid or "—"))
    asof = brief.get("asof")
    label = _RULE_ASOF_LABEL.get(source_kind, source_kind)
    rows.append(("信号基准日", f"{asof}（{label}）" if asof else (label or "—")))
    count = int(brief.get("count") or 0)
    raw_count = int(brief.get("raw_count") or 0)
    count_text = f"{count} 只"
    if raw_count and raw_count != count:
        count_text += f"（规则当日全市场命中 {raw_count} 只，本表按导出票池取 {count} 只）"
    rows.append(("命中只数", count_text))
    if brief.get("placeholder"):
        rows.append(("占位原因", str(brief["placeholder"])))
    # 快照 partial 规则的完整性警示（审查 C-1）：命中非全量必须在
    # sheet 说明区可见，不能只藏在 meta 的 source 后缀里
    if brief.get("note"):
        rows.append(("完整性提示", str(brief["note"])))
    if meta.get("description"):
        rows.append(("规则说明", meta["description"]))
    elif meta.get("formula_note"):
        rows.append(("规则说明", f"规则中心未填描述，附公式开头：{meta['formula_note']}"))
    else:
        rows.append(("规则说明", "规则中心未填写描述（可在「规则」栏补充）"))
    return rows


def export_bagua_multi_period_xlsx(
    cfg: AStockConfig,
    *,
    date: Union[str, int],
    periods: Optional[Sequence[str]] = None,
    adjust: str = "tushare_qfq",
    codes: Optional[Sequence[str]] = None,
    all_stocks: bool = True,
    limit: Optional[int] = None,
    path: Optional[Path] = None,
    on_progress: Optional[Any] = None,
    rizhu_path: Optional[Path] = None,
    review_rules: Optional[Sequence[str]] = None,
    info_out: Optional[Dict[str, Any]] = None,
) -> Path:
    """Export bagua in weekly_analysis stock-all layout, one sheet per pool.

    Full-market export (``all_stocks=True``) writes three sheets into the same
    workbook:
      - ``stock-all``: A-share universe rows
      - ``index-all``: the built-in major index watchlist (上证指数/深证成指/
        沪深300/上证50/中证500/中证1000/创业板指/科创50 等 9 个)
      - ``etf-all``   : every ETF enumerated from the TDX local day files
    ``index-all`` is attached to EVERY export (full-market or manual codes) and
    is exempt from ``limit``; manual index codes are merged into it instead of
    being mixed into ``etf-all``. Index rows keep 日柱 empty (indices have no
    listing date and their 6-digit codes collide with stocks, e.g. 000001).
    When the Friday EOD chain's indicator review
    (``storage/astock/indicator_review/review_{asof}.json``) is available,
    extra same-layout sheets are appended — default ``735`` / ``5日外`` —
    each holding the stocks whose TDX formula XG fired on the review date
    (intersected with the stock pool). Missing / no_go / stale review files
    skip these sheets and record the reason in meta (``indicator_review_*``).
    ``review_rules`` customizes which signal rules are exported: ``None``
    keeps the legacy behavior (all rules in the review JSON), ``[]`` exports
    no signal sheets, and a list of rule ids selects sheets — ids missing
    from the precomputed JSON are computed on the fly (never persisted, so
    the Friday chain's review JSON is never overwritten).
    Signal sheets clamp the review asof to the real data surface (request
    beyond data coverage falls back to the last available day); rows, week /
    month headers and month groups are generated from that same review asof,
    while stock-all / etf-all keep the requested date. ``info_out`` (optional,
    updated in place) receives ``query_date`` / ``review_asof_used`` /
    ``review_fallback`` / ``review_note``.
    Manual ``codes`` are split by symbol type — stocks stay in ``stock-all``,
    index codes join ``index-all``, ETF codes go to ``etf-all``.

    Each signal sheet carries a rule brief above its header row (rule name, id,
    source, category, version, the asof that sheet was computed on, hit count
    and the rule description; the description falls back to a formula excerpt
    for built-in TN6 formula rules that have none) so the workbook explains why
    those stocks were selected.

    ``limit`` is a total row cap applied as stock-first: stocks fill the cap
    before ETFs are included (a cap ≤ stock count yields no etf-all sheet);
    ``index-all`` never counts against it. Manual codes that cannot be
    recognized are silently dropped.

    Columns:
      code, name, week_end, open, high, low, close, 日柱,
      周卦周线-组合(周标签), 爻辞解释, 周·高岛易断, 周·倾向,
      月卦月线-组合(月标签[,适用日期段]), 爻辞解释, 月·高岛易断, 月·倾向,
      [跨月周追加第二组月卦 4 列（列名同上）,]
      数据状态

    周卦在前、月卦在后；表头标注周卦所在周（ISO 周）与月卦所在月份。
    「高岛易断」列为《高岛易断》问营商断语（覆盖 379/384 爻，仅供解读，
    不参与选股与回测）；原书无该爻占断时留空。
    「倾向」列为卦象操作信号与高岛断语的共识：两者都看好=▲双好（红），
    都看差=▼双差（绿），方向对立=分歧，一方中性或语气不明=留空；
    周月各自独立判定，同一只股票两列结论常不同。同样仅供解读。
    月卦按周报目标周（有交易日历时 = 查询日之后第一个交易日所在 ISO 周：周五晚~
    周日及节前最后交易日导出为下一交易周，其余为当周；日历缺失/不覆盖时退化为
    「查询日+3天所在 ISO 周」旧口径）的真实交易日（优先用前瞻交易日历开市日，
    节假日休市不计，如 2027-01-01 元旦不算交易日；日历缺失时退化为周一~周五）
    归属上一已完成月份：目标周内交易日 D 的月卦 = D 所在自然月的上一自然月整月
    月K所起之卦（D 当天最近已收官的月线）。非跨月周整周一组（如 2026-12-31 导出
    目标周 2027-01-04~01-08 取 2026-12 月卦）；跨月周（如 2026-08-31 所在周）
    输出两组月卦列（8/31 用 2026-07 月卦、9/1-9/4 用 2026-08 月卦），列头以
    「,适用日期段」标注各自生效的交易日区间；周末导出时次月月K尚未收官，该组为
    按最新可得日线计算的临时卦象（meta note 注明）。周卦取查询日期所在周。
    Always computes WEEK +
    MONTH (DAY is ignored for this layout). 日柱 is joined from Desktop
    ``股票+卦象/日柱(1).xlsx`` when available. 导出卦象组合已去除卦符字符
    （U+4DC0–U+4DFF）。
    """
    import time

    import openpyxl
    from openpyxl.styles import Font, PatternFill

    from ..bagua.consensus import consensus_style

    # Layout always needs week + month combos; keep periods only for meta.
    raw_pers = list(periods or ["WEEK", "MONTH"])
    pers: List[str] = []
    seen_p: set = set()
    for p in raw_pers:
        try:
            np = normalize_period(p)
        except ValueError:
            continue
        if np not in seen_p:
            seen_p.add(np)
            pers.append(np)
    # Force week+month for weekly-style sheet
    need = ["WEEK", "MONTH"]
    for n in need:
        if n not in seen_p:
            pers.append(n)
            seen_p.add(n)

    asof = _parse_ymd(date)
    # 月卦按查询日所在周的自然日归属上一已完成月份（非跨月周 1 组、跨月周 2 组）；
    # 切段交易日优先用真实交易日历（排除节假日休市），日历不可用时退化周一~周五。
    month_attrs = _month_attributions(
        asof, open_dates=_trading_open_dates_for_week(cfg, asof)
    )
    month_groups = month_attrs  # 请求口径（meta 既有字段；信号 sheet 用 review_asof）
    month_asof = month_attrs[0]["cast_asof"]  # 主组（兼容 meta 既有字段）
    adj = normalize_adjust_mode(adjust)
    use_all = bool(all_stocks)
    stock_pool: List[str] = []
    etf_pool: List[str] = []
    # 大盘指数基线池：每次导出都单独成表；手动输入的指数去重后并入
    index_pool: List[str] = _preset_index_pool()
    if use_all:
        stock_pool = _resolve_batch_codes(cfg, None, all_stocks=True)
        etf_pool = _enumerate_export_etf_pool(cfg)
    else:
        stock_raw: List[str] = []
        etf_raw: List[str] = []
        index_raw: List[str] = []
        for c in (codes or []):
            c = str(c).strip()
            if not c:
                continue
            st = classify_symbol(c)
            if st == "index":
                index_raw.append(c)
            elif st == "etf":
                etf_raw.append(c)
            else:
                try:
                    normalize_query_code(c)
                except ValueError:
                    continue  # 无法识别的代码静默丢弃（与全量列表行为一致）
                stock_raw.append(c)
        if stock_raw:
            stock_pool = _resolve_batch_codes(cfg, stock_raw, all_stocks=False)
        seen_etf: set = set()
        for c in etf_raw:
            std = to_index_etf_std_code(c)
            if std and std not in seen_etf:
                seen_etf.add(std)
                etf_pool.append(std)
        # 手动指数并入基线池（内置指数在前，重复代码只保留一次）
        seen_index = set(index_pool)
        for c in index_raw:
            std = to_index_etf_std_code(c)
            if std and std not in seen_index:
                seen_index.add(std)
                index_pool.append(std)
        if not stock_pool and not etf_pool and not index_raw:
            raise ValueError("codes or all_stocks required")
    if limit is not None:
        lim = int(limit)
        stock_pool = stock_pool[:lim]
        etf_pool = etf_pool[: max(0, lim - len(stock_pool))]
    if not stock_pool and not etf_pool and not index_pool:
        raise ValueError("codes or all_stocks required")

    if not cfg.bagua_json:
        raise FileNotFoundError("bagua knowledge json not configured")
    calc = BaguaCalculator.from_json(cfg.bagua_json)
    session: Optional[BaguaPlaneSession] = None
    if adj in ("tdx_front", "tushare_qfq", "raw"):
        if adj == "tdx_front":
            raise SourceDisabledError(
                "tdx_front 已停用：系统已切换为 Tushare-only 数据策略。"
                "请使用 tushare_qfq 或 raw。"
            )
        try:
            session = BaguaPlaneSession(cfg, adj)
        except FileNotFoundError:
            session = None

    rizhu_map = load_rizhu_map(rizhu_path)
    rizhu_src = _RIZHU_CACHE.get("path") or ""
    # Excel 表外的次新股 / ETF 按上市日期推算补齐日柱，保证导出列完整
    # （ensure 在前，Excel 表值优先，不被推算结果覆盖）
    rizhu_map = {
        **ensure_rizhu_coverage(cfg, [*stock_pool, *etf_pool], rizhu_map),
        **rizhu_map,
    }
    # Tushare-only 部署下缺 universe.json/TDX/forecast 快照，resolve_stock_name 全空；
    # 用同一份 Tushare 元数据补齐 name 列（list_date 与 name 同源，不额外触网）。
    name_map = ensure_name_coverage(cfg, [*stock_pool, *etf_pool])

    export_root = Path(cfg.storage_root) / "bagua_exports"
    export_root.mkdir(parents=True, exist_ok=True)
    # 时间戳 + 短 uuid：同条件并发导出（同 asof/口径落在同一秒）不覆盖彼此的文件
    stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + _bq_uuid.uuid4().hex[:6]
    scope = "all" if use_all else "batch"
    out = Path(
        path
        or (export_root / f"bagua_weekly_{scope}_{asof}_{adj}_{stamp}.xlsx")
    )
    out.parent.mkdir(parents=True, exist_ok=True)

    pools: List[Tuple[str, List[str], bool, int]] = []
    if stock_pool:
        pools.append(("stock-all", stock_pool, False, asof))
    if index_pool:
        # 指数表固定附在股票表之后、ETF 表之前；limit 不裁剪指数
        pools.append(("index-all", index_pool, True, asof))
    if etf_pool:
        pools.append(("etf-all", etf_pool, True, asof))

    # 指标复核 sheet（「735」「5日外」等）：读取周五链产出的 review_{asof}.json，
    # 票池 = 当日命中 ∩ stock_pool（保持 universe 顺序）。文件缺失/no_go/过期
    # 时不加 sheet，原因写入 meta（indicator_review_note），导出不因此失败。
    #
    # review_rules（卦象查询页勾选）：
    # - None（未传）= 现状行为：读 JSON 全量追加其内所有规则（CLI/旧调用兼容）
    # - [] = 明确不加任何信号 sheet
    # - 非空 = 逐条合并：JSON 已预计算的规则直接用 matched（零计算成本）；
    #   JSON 缺失的规则即时计算（_compute_rules_for_export，persist=False
    #   绝不写 review_{asof}.json，防污染周五链产物）。即时计算失败（规则
    #   不存在/编译失败/数据面 no_go）只跳过该规则并记入 meta，导出不失败。
    review_sheets: List[str] = []
    review_asof_used: Optional[int] = None
    review_note = ""
    review_fallback = False
    review_rules_selected: Optional[List[str]] = None
    # 快照路径（阶段 1e 双路径分离）专用：用了已发布快照时记录其身份，
    # meta 的 indicator_review_snapshot_id 行与各规则 source=snapshot:{asof}
    # 都从这里取；None = 本次导出没有可用的发布快照。
    review_snapshot_id: Optional[str] = None
    review_rule_sources: Dict[str, str] = {}  # rule_id -> precomputed:{asof} / computed:{asof}
    review_placeholders: Dict[str, str] = {}  # sheet -> 占位原因（error/no_go 兜底）
    review_rule_briefs: Dict[str, Dict[str, Any]] = {}  # sheet -> 说明区内容
    review_sheets_done: set = set()  # 已产出真实/占位 sheet 的 rule_id（防重复补表）
    _reserved_sheets = {"meta", "stock-all", "index-all", "etf-all"}
    _used_sheets = set(_reserved_sheets) | {name for name, _p, _rn, _a in pools}
    # Excel sheet 名大小写不敏感：冲突判定必须按小写镜像集，否则两条仅大小写
    # 不同的规则名（如 "TestX"/"testx"）会各产一张表，Excel 打开判文件损坏
    _used_sheets_ci = {str(n).lower() for n in _used_sheets}
    _ILLEGAL_SHEET_CHARS = set('[]:*?/\\')

    def _unique_sheet_name(name: str, rule_id: str) -> str:
        """规则 sheet 名冲突消解：显示名 sanitize/31 字符截断后可能撞车，
        冲突时追加可读后缀（~规则ID，再退化 ~2、~3...），总长 ≤31 且合法；
        保留名（meta/stock-all/index-all/etf-all）不参与生成；
        所有冲突判定按小写镜像集（Excel 大小写不敏感）。"""

        def _take(cand: str) -> str:
            _used_sheets.add(cand)
            _used_sheets_ci.add(cand.lower())
            return cand

        if name.lower() not in _used_sheets_ci:
            return _take(name)
        seed = "".join(
            ch for ch in str(rule_id or "") if ch not in _ILLEGAL_SHEET_CHARS
        ).strip()[:12]
        if seed:
            cand = name[: max(0, 31 - len(seed) - 1)] + "~" + seed
            if cand.lower() not in _used_sheets_ci:
                return _take(cand)
        i = 2
        while True:
            suffix = "~%d" % i
            cand = name[: max(0, 31 - len(suffix))] + suffix
            if cand.lower() not in _used_sheets_ci:
                return _take(cand)
            i += 1

    def _append_rule_sheet(rule: Dict[str, Any], source: str, src_asof: Any) -> None:
        rid = str(rule.get("rule_id") or "")
        sheet = str(rule.get("sheet") or rid or "")
        if not sheet or sheet in _reserved_sheets:
            return
        # 预计算 JSON 可能来自旧版本（sheet 名未 sanitize）：统一过一遍
        try:
            from .indicator_review import _sanitize_sheet_name

            sheet = _sanitize_sheet_name(sheet, rid)
        except Exception:  # noqa: BLE001
            pass
        if not sheet or sheet in _reserved_sheets:
            return
        sheet = _unique_sheet_name(sheet, rid)
        hit = {str(m.get("code")) for m in (rule.get("matched") or [])}
        rv_pool = [c for c in stock_pool if c in hit]
        # 该 sheet 的日期口径 = 命中数据源的实际基准日（预计算=复核文件日，
        # 即时计算=计算返回日），保证成员日期与行内卦象/列头一致。
        sheet_asof = int(src_asof) if src_asof else asof
        pools.append((sheet, rv_pool, False, sheet_asof))
        review_sheets.append(sheet)
        review_rule_sources[rid or sheet] = f"{source}:{src_asof}"
        # 说明区内容（写完 sheet 后由 _rule_brief_rows 渲染到表头上方）
        review_rule_briefs[sheet] = {
            "rule_id": rid,
            "source_kind": source,
            "asof": sheet_asof,
            "count": len(rv_pool),
            "raw_count": len(hit),
            "placeholder": "",
        }
        # 快照 partial 规则的非全量性必须可见（审查 C-1）：命中集合缺
        # failed_codes 里的票，绝不能静默端出让人误以为名单完整
        snap_status = str(rule.get("snapshot_status") or "")
        failed_n = int(rule.get("snapshot_failed_count") or 0)
        if snap_status == "partial" and failed_n > 0:
            review_rule_briefs[sheet]["note"] = (
                f"注意：该规则本次评估有 {failed_n} 只股票未完成（失败/缺数据），"
                "命中名单非全量，详见指标复核日志"
            )
            # 来源标注加 partial 后缀：meta 逐 sheet 来源可分辨
            review_rule_sources[rid or sheet] = (
                f"{source}:{src_asof}:partial"
            )
        if rid:
            review_sheets_done.add(rid)

    def _append_placeholder_sheets(
        rule_ids: Sequence[str], *, reason: str, src_asof: Any
    ) -> None:
        """error/no_go 兜底：勾选但最终无 sheet 的规则补空表（仅表头）。

        保持 review_sheets/review_rule_sources 与真实 sheet 一致（source
        用 placeholder），note 追加 placeholder:规则ID(原因)。原因先压成
        单行并截断（≤80），避免分隔符 ``;``/换行把 meta 键值对截断。
        """
        nonlocal review_note
        if not rule_ids:
            return
        try:
            from .indicator_review import _sanitize_sheet_name, resolve_rule_sheet_names

            names = resolve_rule_sheet_names(cfg, list(rule_ids))
        except Exception:  # noqa: BLE001
            _sanitize_sheet_name = None  # type: ignore[assignment]
            names = {}
        safe_reason = _note_reason(reason)
        base_asof = int(src_asof) if src_asof else asof
        parts: List[str] = []
        seen_parts = set()
        for rid in rule_ids:
            if rid in review_sheets_done:
                continue
            raw_name = str(names.get(rid) or rid)
            if _sanitize_sheet_name is not None:
                try:
                    raw_name = _sanitize_sheet_name(raw_name, rid)
                except Exception:  # noqa: BLE001
                    pass
            sheet = _unique_sheet_name(raw_name, rid)
            if not sheet or sheet in _reserved_sheets:
                continue
            pools.append((sheet, [], False, base_asof))
            review_sheets.append(sheet)
            review_rule_sources[rid] = f"placeholder:{base_asof}"
            review_placeholders[sheet] = safe_reason
            review_rule_briefs[sheet] = {
                "rule_id": rid,
                "source_kind": "placeholder",
                "asof": base_asof,
                "count": 0,
                "raw_count": 0,
                "placeholder": safe_reason,
            }
            review_sheets_done.add(rid)
            part = f"placeholder:{rid}({safe_reason})"
            if part not in seen_parts:
                seen_parts.add(part)
                parts.append(part)
        if parts:
            review_note = (review_note + "；" + "；".join(parts)).strip("；")

    try:
        from .indicator_review import load_review_for_export, resolve_review_asof

        select_ids: Optional[List[str]] = None
        if review_rules is not None:
            select_ids = list(
                dict.fromkeys(
                    str(r).strip() for r in review_rules if str(r).strip()
                )
            )
            review_rules_selected = list(select_ids)

        if select_ids == []:
            # 明确不导出信号 sheet：不解析数据面、不读复核、不做即时计算
            review_note = "select:未勾选任何信号规则"
        else:
            # 信号基准日先收敛到真实数据面（请求日超出数据覆盖时回退到
            # 最后可用日）；主表/文件名仍按请求 asof，只有信号 sheet 回退。
            resolved_asof, rv_fallback_note = resolve_review_asof(cfg, asof)
            # ---------------------------------------------------------
            # 双路径分离（阶段 1e，评审第 7 条）：
            # 显式勾选规则（review_rules 非 None）的请求，先尝试「已发布
            # 快照」（契约 §0：统计/读取只认 published 指针）。covered 部分
            # 直接从快照出 sheet（零计算），uncovered/stale 部分合并到
            # missing_ids 走既有即时计算，**绝不**因快照缺规则而失败或
            # 静默丢 sheet；快照完全不可用/一个规则都没覆盖时才落回下面的
            # 旧路径（review JSON 全量/7 天回看，兼容层一行不改）。
            # review_rules=None（CLI/旧调用）不进快照路径——语义是「读
            # 周五链 review JSON 全量」，改走快照会改变其输出规则集。
            # ---------------------------------------------------------
            snap_used_ids: List[str] = []
            snap_missing_ids: List[str] = list(select_ids or [])
            if select_ids is not None:
                snap = _load_export_snapshot_for_week(cfg, resolved_asof)
                if snap is not None:
                    try:
                        from .screening import _current_rule_fingerprints

                        cur_fps = _current_rule_fingerprints(cfg, select_ids)
                    except Exception:  # noqa: BLE001
                        cur_fps = None  # 指纹不可验证 → fail-closed 全部现算
                    cov = _snapshot_covers_export_request(
                        snap, select_ids, current_rule_fps=cur_fps
                    )
                    snap_used_ids = list(cov["covered"])
                    snap_missing_ids = list(
                        dict.fromkeys([*cov["uncovered"], *cov["stale"]])
                    )
                    if snap_used_ids:
                        # covered 规则全部来自快照：经 _snapshot_rules_to_review_form
                        # 转成 review 形态后复用 _append_rule_sheet（命中 ∩
                        # 票池的交集语义与筛选接口同一实现），meta 逐规则标
                        # source=snapshot。
                        review_snapshot_id = str(snap.get("snapshot_id") or "")
                        review_asof_used = int(snap.get("asof") or 0) or resolved_asof
                        snap_review = _snapshot_rules_to_review_form(snap)
                        snap_ids_set = set(snap_used_ids)
                        for _rule in snap_review.get("rules", []):
                            _rid = str(_rule.get("rule_id") or "")
                            if _rid and _rid not in snap_ids_set:
                                continue  # 覆盖判定之外的快照规则不出 sheet
                            _append_rule_sheet(_rule, "snapshot", review_asof_used)
                        review_note = (
                            f"snapshot:已发布快照 {review_snapshot_id}"
                            f"（asof={review_asof_used}，覆盖 "
                            f"{len(snap_used_ids)}/{len(select_ids)} 条勾选规则）"
                        )
            if select_ids is not None and snap_used_ids:
                # 快照命中至少一条：缺失部分即时计算补齐，不再读 review
                # JSON（避免同一次导出三路混叠口径）。note 与旧路径一致
                # 追加说明，方便人工核对每张 sheet 的来源。
                review, review_ok = None, False
                missing_ids = list(snap_missing_ids)
                if snap_missing_ids:
                    review_note = (
                        f"{review_note}；快照未覆盖 {len(snap_missing_ids)} 条"
                        "（缺失/规则已更新），走即时计算"
                    ).strip("；")
            else:
                # 旧路径完全保留（review_rules=None 的兼容层 / 无快照或快照
                # 未覆盖任何勾选规则的显式请求）：读 review_{asof}.json。
                review, rv_note = load_review_for_export(cfg, resolved_asof)
                review_ok = review is not None and review.get("status") == "ok"
                if review_ok:
                    review_asof_used = int(review.get("asof") or 0) or resolved_asof
                    review_note = rv_note or "ok"
                    known_ids = {str(r.get("rule_id")) for r in review.get("rules") or []}
                    for _rule in review.get("rules", []):
                        _rid = str(_rule.get("rule_id") or "")
                        if select_ids is not None and _rid not in select_ids:
                            continue  # JSON 有但未勾选
                        _append_rule_sheet(_rule, "precomputed", review_asof_used)
                    missing_ids = [rid for rid in (select_ids or []) if rid not in known_ids]
                else:
                    # 复核文件缺失/no_go/过期：仍先记下收敛后的基准日，供即时
                    # 计算与 meta 使用（修复即时计算时 indicator_review_asof 为空）
                    review_asof_used = resolved_asof
                    review_note = rv_note or "missing"
                    missing_ids = list(select_ids or [])
            missing_ids = list(dict.fromkeys(missing_ids))
            if missing_ids and stock_pool:
                computed = _compute_rules_for_export(
                    cfg, resolved_asof, missing_ids, codes=stock_pool,
                    on_progress=on_progress,
                )
                if computed.get("status") == "ok":
                    comp_asof = computed.get("asof")
                    for _rule in computed.get("rules", []):
                        _append_rule_sheet(_rule, "computed", comp_asof)
                    if not review_ok and not review_snapshot_id:
                        # 快照路径下 review_asof_used 已锚定快照信号日（主导
                        # 来源），不被即时计算日覆盖；只有旧路径完全无预
                        # 计算时才用计算日补 meta。
                        review_asof_used = int(comp_asof or resolved_asof)
                    # 整体 ok 但某已选规则未产 sheet（缺行/名字被跳过等）：
                    # 同样补占位空表，保证「勾了就有一张表」。
                    _missing_after = [
                        rid for rid in missing_ids if rid not in review_sheets_done
                    ]
                    if _missing_after:
                        _append_placeholder_sheets(
                            _missing_after,
                            reason="computed_ok_no_sheet",
                            src_asof=comp_asof or resolved_asof,
                        )
                    # 口径注明：预计算/快照命中按其基准日，即时计算按导出日；
                    # 两者不同天时明确写出，防跨日误读
                    if review_ok and review_asof_used is not None and comp_asof != review_asof_used:
                        review_note = (
                            f"{review_note}；预计算规则按复核日 {review_asof_used}，"
                            f"即时计算规则按导出日 {comp_asof}"
                        )
                    elif (
                        review_snapshot_id
                        and review_asof_used is not None
                        and int(comp_asof or 0) != int(review_asof_used)
                    ):
                        review_note = (
                            f"{review_note}；快照规则按信号日 {review_asof_used}，"
                            f"即时计算规则按导出日 {comp_asof}"
                        )
                    else:
                        review_note = (
                            f"{review_note}；未预计算的勾选规则已即时计算（asof={comp_asof}）"
                        )
                else:
                    status = str(computed.get("status") or "")
                    extra = _note_reason(computed.get("error_note") or "")
                    if not extra and status == "no_go":
                        extra = f"no_go:{_note_reason(computed.get('no_go_reason') or 'unknown')}"
                    if extra:
                        review_note = (review_note + "；" + extra).strip("；")
                    if status in ("error", "no_go"):
                        # 规则解析/整体计算失败：勾选规则补占位空 sheet
                        # （仅表头），保证「勾了就有一张表」的用户语义。
                        _ph_asof = (
                            review_asof_used
                            if review_asof_used is not None
                            else resolved_asof
                        )
                        _append_placeholder_sheets(
                            missing_ids,
                            reason=computed.get("error_note")
                            or computed.get("no_go_reason")
                            or status,
                            src_asof=_ph_asof,
                        )
            elif missing_ids:
                # 导出票池为空（如只输入 ETF/指数）：_resolve_codes 会把空列表
                # 当"未传"而回退全市场扫描，必须显式跳过即时计算。
                review_note = (
                    f"{review_note}；skip:导出票池为空，信号规则未计算"
                ).strip("；")
            # 回退说明追加在既有 note 之后（不覆盖 missing/fallback/no_go 前缀）
            if rv_fallback_note:
                review_fallback = True
                review_note = f"{review_note}；{rv_fallback_note}"
            # 复核文件按回看窗口命中更早日期（周末导出场景）也算回退；
            # 快照路径同口径：快照信号日 ≠ 请求日（如请求日被收敛到数据面
            # 最后交易日）时也如实标注 fallback，meta 不谎称「当日快照」。
            if (
                review_ok or review_snapshot_id
            ) and review_asof_used and int(review_asof_used) != int(asof):
                review_fallback = True
    except Exception as _re:  # noqa: BLE001
        review_note = f"error:{_re}"

    totals = {
        "requested": len(stock_pool) + len(index_pool) + len(etf_pool),
        "ok": 0,
        "error": 0,
        "rizhu_hit": 0,
    }
    # 进度分母含复核 sheet 的重复行（命中票在 stock-all 之外再算一遍卦象）
    total = sum(len(p) for _n, p, _r, _a in pools)

    # 每张 sheet 独立的日期口径（主表=请求 asof；信号 sheet=review_asof）。
    # 一张 sheet 内「查询日/月卦归属/周月列头」必须来自同一 spec。
    _sheet_specs: Dict[int, Dict[str, Any]] = {}

    def _sheet_spec(sheet_asof: int) -> Dict[str, Any]:
        key = int(sheet_asof)
        spec = _sheet_specs.get(key)
        if spec is None:
            attrs = _month_attributions(
                key, open_dates=_trading_open_dates_for_week(cfg, key)
            )
            qps = ["WEEK", "MONTH"]
            amap: Dict[str, int] = {"WEEK": key, "MONTH": attrs[0]["cast_asof"]}
            # 跨月周的第二组月卦始终列出：周末（周五晚~周日）导出时其次月
            # 起卦月尚未收官，按最新可得日线计算临时卦象——周报本就前瞻，
            # 口径由 meta note 注明，不再自动省略（用户语义：导出为接下来
            # 要交易的日子做准备）
            if len(attrs) == 2:
                qps.append(_EXPORT_MONTH2_KEY)
                amap[_EXPORT_MONTH2_KEY] = attrs[1]["cast_asof"]
            spec = {
                "asof": key,
                "month_groups": attrs,
                "month_asof": attrs[0]["cast_asof"],
                "query_pers": qps,
                "asof_map": amap,
            }
            _sheet_specs[key] = spec
        return spec

    sheet_rows_by_name: Dict[str, List[List[Any]]] = {}
    first_rows: Dict[
        str, Tuple[Optional[Dict[str, Any]], List[Optional[Dict[str, Any]]]]
    ] = {}
    base_idx = 0
    for sheet_name, pool, resolve_names, sheet_asof in pools:
        spec = _sheet_spec(sheet_asof)
        rows, fw, fms = _export_sheet_rows(
            cfg,
            pool=pool,
            asof=sheet_asof,
            query_pers=spec["query_pers"],
            adjust=adj,
            session=session,
            calc=calc,
            asof_map=spec["asof_map"],
            rizhu_map=rizhu_map,
            on_progress=on_progress,
            base_idx=base_idx,
            total=total,
            totals=totals,
            resolve_names=resolve_names,
            name_map=name_map,
        )
        base_idx += len(pool)
        sheet_rows_by_name[sheet_name] = rows
        first_rows[sheet_name] = (fw, fms)

    wb = openpyxl.Workbook()
    from openpyxl.utils import get_column_letter

    for si, (sheet_name, _pool, _rn, sheet_asof) in enumerate(pools):
        sheet_month_groups = _sheet_spec(sheet_asof)["month_groups"]
        dual_month = len(sheet_month_groups) == 2
        rows = sheet_rows_by_name[sheet_name]
        fw, fms = first_rows[sheet_name]
        ws = wb.active if si == 0 else wb.create_sheet(sheet_name)
        ws.title = sheet_name
        # 无成员行的信号 sheet 也要用该 sheet 的 review_asof 生成列头，
        # 不能用请求 asof（否则空表的周列头会指到请求周）
        week_label = _week_iso_label(
            ((fw or {}).get("bar") or {}).get("end_date") or sheet_asof
        )
        headers = [
            "code",
            "name",
            "week_end",
            "open",
            "high",
            "low",
            "close",
            "日柱",
            f"周卦周线-组合({week_label})",
            "爻辞解释",
            "周·高岛易断",
            "周·倾向",
        ]
        for gi, grp in enumerate(sheet_month_groups):
            fm = fms[gi] if gi < len(fms) else None
            month_label = _month_label(
                ((fm or {}).get("bar") or {}).get("end_date") or grp["cast_asof"]
            )
            title = f"月卦月线-组合({month_label}"
            if dual_month:
                # 跨月周：列头标注该组月卦适用的自然日区间（含周末）
                title += f",适用{grp['applies_label']}"
            title += ")"
            headers += [title, "爻辞解释", "月·高岛易断", "月·倾向"]
        headers.append("数据状态")
        # 规则 sheet：表头之上先写规则说明区（名称/ID/来源/基准日/命中数/描述），
        # 使用者不必回规则中心也能看懂这批股票为什么被选中。
        brief_rows = (
            _rule_brief_rows(cfg, review_rule_briefs[sheet_name])
            if sheet_name in review_rule_briefs
            else []
        )
        row_idx = 1
        for key, val in brief_rows:
            ws.cell(row_idx, 1, _excel_safe_cell(key)).font = Font(bold=True)
            ws.cell(row_idx, 2, _excel_safe_cell(val))
            row_idx += 1
        if brief_rows:
            row_idx += 1  # 说明区与数据表头之间留一空行
        header_row = row_idx
        for ci, h in enumerate(headers, 1):
            ws.cell(header_row, ci, _excel_safe_cell(h)).font = Font(bold=True)
        row_idx += 1
        # 倾向列与其对应的卦象组合列：双好标红、双差标绿（A股习惯），其余不标。
        # (倾向列索引, 组合列索引) —— 1-based，供 openpyxl 使用；周组固定，
        # 月组按组数动态（每组 4 列：组合/爻辞/高岛/倾向）
        CONSENSUS_COLS = [(12, 9)]
        for gi in range(len(sheet_month_groups)):
            combo_idx = 13 + 4 * gi
            CONSENSUS_COLS.append((combo_idx + 3, combo_idx))
        for row in rows:
            for ci, v in enumerate(row, 1):
                ws.cell(row_idx, ci, _excel_safe_cell(v))
            for ci_label, ci_combo in CONSENSUS_COLS:
                label = row[ci_label - 1] if len(row) >= ci_label else ""
                font_color, fill_color = consensus_style(str(label or ""))
                if not font_color:
                    continue
                c_label = ws.cell(row_idx, ci_label)
                c_label.font = Font(color=font_color, bold=True)
                c_label.fill = PatternFill(
                    fill_type="solid", start_color=fill_color, end_color=fill_color
                )
                # 组合列同色（不加底色），便于横向扫读时定位是哪个卦
                ws.cell(row_idx, ci_combo).font = Font(color=font_color)
            row_idx += 1
        # 说明区不参与列宽计算：长描述会把 name 列撑到上限；说明文本靠右侧
        # 空单元格自然溢出显示即可
        _autofit_columns(ws, min_row=header_row)
        # combo columns (周卦周线-组合 / 月卦月线-组合) need extra room；
        # 高岛易断为整句古文断语，比组合列更长，单独放宽
        for i, hdr in enumerate(headers, 1):
            if "高岛易断" in hdr:
                letter = get_column_letter(i)
                cur = ws.column_dimensions[letter].width or 0
                ws.column_dimensions[letter].width = max(cur, 48)
            elif "组合" in hdr:
                letter = get_column_letter(i)
                cur = ws.column_dimensions[letter].width or 0
                ws.column_dimensions[letter].width = max(cur, 32)

    meta = wb.create_sheet("meta", 0)
    meta.append([_excel_safe_cell("key"), _excel_safe_cell("value")])
    for cell in meta[1]:
        cell.font = Font(bold=True)
    # 高岛覆盖度写入 meta，便于打开表格的人判断空白高岛列是"该爻无断语"还是"数据缺失"
    from ..bagua.gaodao import coverage_label as _gaodao_coverage_label
    from ..bagua.gaodao import gaodao_coverage as _gaodao_coverage

    _gd_cov = _gaodao_coverage(cfg)
    if len(month_groups) == 2:
        applies_desc = "；".join(
            f"{g['applies_label']} 用 {g['cast_label']} 月卦" for g in month_groups
        )
        export_note = (
            "周报目标周按行内日期归属月卦（有交易日历时取查询日之后第一个交易日"
            "所在周，周五晚~周日及节前最后交易日导出看下一交易周，其余看当周）："
            f"{applies_desc}；WEEK 列取查询日期所在周；"
            "若某组起卦月尚未收官（如周末导出时次月还差月末交易日），"
            "该组为按最新可得日线计算的临时卦象"
        )
    else:
        export_note = (
            "MONTH 列按周报目标周（有交易日历时取查询日之后第一个交易日所在周）"
            "的交易日归属上一已完成月份月卦（如8月查询导出7月月卦）；"
            "WEEK 列取查询日期所在周"
        )
    for k, v in [
        ("layout", "weekly_analysis stock-all"),
        ("query_date", asof),
        ("month_asof", month_asof),
        (
            "month_asof_list",
            ",".join(str(g["cast_asof"]) for g in month_groups),
        ),
        (
            "month_applies",
            ";".join(
                f"{g['cast_label']}:适用{g['applies_label']}" for g in month_groups
            ),
        ),
        ("note", export_note),
        ("periods", "WEEK,MONTH"),
        ("adjust", adj),
        ("all_stocks", use_all),
        ("requested", totals["requested"]),
        ("stock_count", len(stock_pool)),
        ("index_count", len(index_pool)),
        ("etf_count", len(etf_pool)),
        ("sheets", ",".join(name for name, _p, _r, _a in pools)),
        (
            "indicator_review_asof",
            review_asof_used if review_asof_used is not None else "",
        ),
        (
            # 阶段 1e：用了已发布快照时记录其身份（契约 §0 快照身份三元组
            # 之一）；未用快照（旧路径/无快照）写空串，保持行存在让列对齐，
            # 便于下游脚本按行解析。
            "indicator_review_snapshot_id",
            review_snapshot_id or "",
        ),
        (
            "indicator_review_snapshot_asof",
            (int(review_asof_used) if (review_snapshot_id and review_asof_used) else ""),
        ),
        ("indicator_review_query_date", asof),
        ("indicator_review_sheets", ",".join(review_sheets)),
        (
            "indicator_review_rules_selected",
            ",".join(review_rules_selected) if review_rules_selected is not None else "(default)",
        ),
        (
            "indicator_review_rule_sources",
            ";".join(f"{k}={v}" for k, v in review_rule_sources.items()),
        ),
        (
            "indicator_review_placeholders",
            ";".join(f"{k}={v}" for k, v in review_placeholders.items()),
        ),
        (
            "indicator_review_note",
            review_note
            or "missing:未读取到复核结果",
        ),
        (
            "rule_brief_note",
            "信号规则工作表的表头之上含规则说明区（名称/ID/来源/基准日/命中只数/规则描述），"
            "用于核对命中股票为何被选中",
        ),
        (
            "index_note",
            "index-all 为沪深主要大盘指数（内置清单，每次导出都附带）；指数无复权概念，"
            "按未复权计算，日柱留空（指数无上市日期，且 6 位代码与个股可能撞码）",
        ),
        ("ok_total", totals["ok"]),
        ("error_total", totals["error"]),
        ("rizhu_hit", totals["rizhu_hit"]),
        ("rizhu_source", rizhu_src),
        ("rizhu_note", "Excel 日柱表优先；次新股/ETF 按上市日期推算 60 甲子补齐"),
        ("name_note", "name 列优先本地 universe/TDX/forecast，缺失时按 Tushare stock_basic/fund_basic 补齐"),
        ("gaodao_source", _gd_cov.get("source_file") if _gd_cov else ""),
        ("gaodao_coverage", _gaodao_coverage_label(cfg)),
        (
            "gaodao_note",
            "《高岛易断》问营商断语（缺失时以时运/功名替代并标注类别）；仅供解读，不参与选股与回测",
        ),
        (
            "consensus_note",
            "倾向列=卦象操作信号与高岛断语的共识：▲双好(红)/▼双差(绿)/分歧/留空；"
            "周月独立判定；仅供解读，不参与选股与回测",
        ),
        (
            "consensus_method",
            "卦象侧取 384 爻人工标注的 action_signal（新开仓·加仓=好，减仓·不碰·清仓=差，"
            "持有·观察·持有或开仓=中）；"
            "高岛侧为文言关键词推断（褒贬词并存的转折句判为不明、不归类），精度有限",
        ),
        ("exported_at", stamp),
    ]:
        meta.append([_excel_safe_cell(k), _excel_safe_cell(v)])

    wb.save(out)
    # 原地填充导出摘要（旧调用不接返回值，必须就地更新同一 dict）
    if info_out is not None:
        try:
            info_out.update(
                {
                    "query_date": asof,
                    "review_asof_used": review_asof_used,
                    "review_fallback": bool(review_fallback),
                    "review_note": review_note,
                    # 快照路径专用：任务记录侧可据此展示「命中名单来自已发布
                    # 快照」；None = 本次导出没有用快照（与 meta 行同源）。
                    "review_snapshot_id": review_snapshot_id or None,
                }
            )
        except Exception:  # noqa: BLE001
            pass
    return out
