# -*- coding: utf-8 -*-
"""A 股研究工作台：日线指标报告只读接口（共享目录，不重复计算/推送）。

GET /api/v1/daily-indicators
GET /api/v1/daily-indicators/dates
GET /api/v1/daily-indicators/report?date=YYYY-MM-DD
GET /api/v1/daily-indicators/stock?date=YYYY-MM-DD&code=000001
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse

from ..service import daily_indicator_reports as D

router = APIRouter()


@router.get("/api/v1/daily-indicators")
def daily_indicators():
    try:
        return D.list_indicators()
    except D.DailyIndicatorUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/dates")
def daily_indicator_dates():
    return D.list_dates()


@router.get("/api/v1/daily-indicators/report")
def daily_indicator_report(date: Optional[str] = Query(default=None)):
    try:
        return D.load_report(date)
    except D.DailyIndicatorError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except D.DailyIndicatorUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/stock")
def daily_indicator_stock(
    code: str = Query(default=""),
    date: Optional[str] = Query(default=None),
):
    try:
        return D.search_stock(date, code)
    except D.DailyIndicatorError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except D.DailyIndicatorUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/markdown")
def daily_indicator_markdown(date: Optional[str] = Query(default=None)):
    try:
        md = D.report_markdown(date)
        return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")
    except D.DailyIndicatorError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except D.DailyIndicatorUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ---------------------------------------------------------------- 30分钟监控（只读）
from ..service import intraday_monitor_reports as IA  # noqa: E402


@router.get("/api/v1/daily-indicators/intraday")
def intraday_indicators():
    try:
        return IA.list_indicators()
    except IA.IntradayUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/intraday/dates")
def intraday_dates():
    return IA.list_dates()


@router.get("/api/v1/daily-indicators/intraday/slots")
def intraday_slots(date: Optional[str] = Query(default=None)):
    try:
        return IA.list_slots(date or "")
    except IA.IntradayError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IA.IntradayUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/intraday/report")
def intraday_report(date: Optional[str] = Query(default=None),
                    slot: Optional[str] = Query(default=None)):
    try:
        return IA.load_report(date, slot)
    except IA.IntradayError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IA.IntradayUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/intraday/stock")
def intraday_stock(code: str = Query(default=""),
                   date: Optional[str] = Query(default=None),
                   slot: Optional[str] = Query(default=None)):
    try:
        return IA.search_stock(date, slot, code)
    except IA.IntradayError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IA.IntradayUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/v1/daily-indicators/intraday/markdown")
def intraday_markdown(date: Optional[str] = Query(default=None),
                      slot: Optional[str] = Query(default=None)):
    try:
        md = IA.report_markdown(date, slot)
        return PlainTextResponse(md, media_type="text/markdown; charset=utf-8")
    except IA.IntradayError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except IA.IntradayUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc))
