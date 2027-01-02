"""Alpha MCP Server — 将 Alpha 短线打板量化选股系统的核心 API 暴露为 MCP 工具。

通过 stdio 方式运行，供外部 AI 客户端通过 MCP 协议调用。

Usage:
    python app/mcp_server.py
"""
from __future__ import annotations

import json
import os
import re

import httpx
try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServer

ALPHA_API_BASE = os.environ.get("ALPHA_API_BASE", "http://127.0.0.1:18890")
# 写操作令牌：与服务端 ALPHA_WRITE_TOKEN 一致时方可远程写入
ALPHA_WRITE_TOKEN = os.environ.get("ALPHA_WRITE_TOKEN", "").strip()

_SYMBOL_RE = re.compile(r"^\d{6}$")

mcp = _MCPServer(
    name="alpha-quant",
    instructions=(
        "Alpha 短线打板量化选股系统工具集。提供漏斗状态查询、策略参数读取、"
        "公告筛选数据、个股 360° 全景、K线与市场宽度/情绪周期、"
        "打板复盘、盘中打板实时流、盘口五档与模拟盘汇总能力。"
    ),
)


def _check_symbol(symbol: str) -> str:
    """symbol 必须是 6 位数字；防止 LLM 可控参数拼接出越权请求路径。"""
    clean = str(symbol or "").strip()
    if not _SYMBOL_RE.fullmatch(clean):
        raise ValueError(f"非法股票代码: {symbol!r}（应为 6 位数字，如 603577）")
    return clean


def _headers() -> dict[str, str]:
    if ALPHA_WRITE_TOKEN:
        return {"X-Alpha-Token": ALPHA_WRITE_TOKEN}
    return {}


async def _get(path: str, params: dict | None = None) -> dict:
    async with httpx.AsyncClient(base_url=ALPHA_API_BASE, timeout=30, headers=_headers()) as client:
        resp = await client.get(path, params=params)
        resp.raise_for_status()
        return resp.json()


async def _post(path: str, body: dict | None = None) -> dict:
    async with httpx.AsyncClient(base_url=ALPHA_API_BASE, timeout=60, headers=_headers()) as client:
        resp = await client.post(path, json=body or {})
        resp.raise_for_status()
        return resp.json()


# ── 漏斗状态 ──


@mcp.tool()
async def get_funnel_snapshot(trade_date: str | None = None) -> str:
    """获取策略漏斗快照：candidate/focus/buy 三个池子的股票列表和统计。

    Args:
        trade_date: 交易日期 (YYYY-MM-DD)，缺省为最新
    """
    params = {}
    if trade_date:
        params["trade_date"] = trade_date
    data = await _get("/api/funnel", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_strategy_profile() -> str:
    """获取当前策略配置：所有可调参数及其当前值。"""
    data = await _get("/api/strategy/profile")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_stock_detail(symbol: str, kline_days: int = 30) -> str:
    """获取个股详情：基本面指标 + K 线数据。

    Args:
        symbol: 股票代码，如 '603577'
        kline_days: K线天数，默认30
    """
    data = await _get(f"/api/stock/{_check_symbol(symbol)}/detail", {"kline_days": kline_days})
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── 公告选股 ──


@mcp.tool()
async def get_notice_funnel(trade_date: str | None = None) -> str:
    """获取公告选股漏斗：三个池子的公告股票列表和统计。

    Args:
        trade_date: 日期 (YYYY-MM-DD)，缺省为最新
    """
    params = {}
    if trade_date:
        params["trade_date"] = trade_date
    data = await _get("/api/notice/funnel", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_notice_keywords() -> str:
    """获取公告选股的关键词规则列表：标签和权重。"""
    data = await _get("/api/notice/keywords")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_notice_detail(symbol: str, days: int = 30) -> str:
    """获取公告个股详情：公告内容 + K 线。

    Args:
        symbol: 股票代码
        days: K线天数
    """
    data = await _get(f"/api/notice/{_check_symbol(symbol)}/detail", {"days": days})
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── K 线与市场数据 ──


@mcp.tool()
async def get_kline(symbol: str, days: int = 30) -> str:
    """获取指定个股的日 K 线数据。

    Args:
        symbol: 股票代码
        days: 历史天数
    """
    data = await _get(f"/api/kline/{_check_symbol(symbol)}", {"days": days})
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_kline_sync_status() -> str:
    """获取 K 线缓存同步状态：最后同步时间、覆盖率、进度。"""
    data = await _get("/api/jobs/kline-cache/status")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_kline_cache_stats() -> str:
    """获取 K 线缓存统计：总股票数、覆盖天数分布。"""
    data = await _get("/api/jobs/kline-cache/stats")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_hot_concepts() -> str:
    """获取当日热门概念板块 Top 10。"""
    data = await _get("/api/market/hot-concepts")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_hot_stocks() -> str:
    """获取当日热门个股 Top 30。"""
    data = await _get("/api/market/hot-stocks")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_stock_realtime(symbol: str) -> str:
    """获取个股盘中实时行情（当天 OHLCV、涨跌幅、成交额）。

    Args:
        symbol: 股票代码，如 '603577'
    """
    data = await _get(f"/api/stock/{_check_symbol(symbol)}/realtime")
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── 数据全景、打板情绪与模拟盘 ──


@mcp.tool()
async def get_market_sentiment(limit: int = 30) -> str:
    """获取最新市场情绪周期（六阶段与 0-100 情绪分）及近 N 日情绪历史序列。

    Args:
        limit: 历史序列天数，默认 30（1-500）
    """
    latest = await _get("/api/market/sentiment/latest")
    history = await _get("/api/market/sentiment/history", {"limit": limit})
    payload = {
        "available": latest.get("available", False),
        "latest": latest.get("latest"),
        "history": history.get("items", []),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_market_breadth(trade_date: str | None = None) -> str:
    """获取全市场涨跌宽度、涨跌停/炸板统计与 11 档涨跌幅分布直方图。

    Args:
        trade_date: 交易日期 (YYYY-MM-DD)，缺省为最新交易日
    """
    params = {"trade_date": trade_date} if trade_date else None
    data = await _get("/api/market/breadth", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_daban_overview(trade_date: str | None = None) -> str:
    """获取打板与游资复盘全景（情绪周期、择时仓位计划、涨停/炸板/跌停、连板天梯、龙虎榜与游资）。

    Args:
        trade_date: 交易日期 (YYYY-MM-DD)，缺省为最新打板交易日
    """
    params = {"trade_date": trade_date} if trade_date else None
    data = await _get("/api/daban/overview", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_stock_profile_360(symbol: str, days: int = 120) -> str:
    """获取个股 360° 全景画像（K线/MA/MACD/RSI/BOLL、PE/PB/换手/市值、主力资金流、涨停股性、龙虎榜与游资拆解）。

    Args:
        symbol: 6 位股票代码，如 '000001'
        days: 历史 K 线天数，默认 120（20-365）
    """
    data = await _get(f"/api/stock/{_check_symbol(symbol)}/profile", {"days": days})
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_paper_summary() -> str:
    """获取模拟盘账户汇总统计（总资产、持仓市值、浮盈、已实现盈亏、胜率、最大回撤与费率设置）。"""
    data = await _get("/api/paper/summary")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_daban_realtime_feed(
    trade_date: str | None = None,
    min_big_deal_wan: float = 0.0,
    only_buy: bool = False,
) -> str:
    """获取短线打板实时流（异动大单、封板/炸板脉冲与资金流入明细）。

    Args:
        trade_date: 交易日期 (YYYY-MM-DD)，缺省为最新交易日
        min_big_deal_wan: 大单金额下限（万元），默认 0.0
        only_buy: 是否仅返回主买/扫板方向，默认 False
    """
    params: dict[str, object] = {
        "min_big_deal_wan": min_big_deal_wan,
        "only_buy": only_buy,
    }
    if trade_date:
        params["trade_date"] = trade_date
    data = await _get("/api/daban/realtime-feed", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_stock_orderbook(symbol: str) -> str:
    """获取指定个股的盘口五档挂单与逐笔委比快照。

    Args:
        symbol: 6 位股票代码，如 '000001'
    """
    data = await _get(f"/api/stock/{_check_symbol(symbol)}/orderbook")
    return json.dumps(data, ensure_ascii=False, indent=2)


# ── 作业触发 ──


@mcp.tool()
async def trigger_notice_screen(
    notice_date: str | None = None,
    limit: int = 10,
    keywords: str | None = None,
) -> str:
    """触发公告筛选：从当日公告中筛选利好个股。

    Args:
        notice_date: 公告日期，缺省当天
        limit: 每标签取前 N 条
        keywords: 逗号分隔的关键词过滤
    """
    params: dict = {"limit": limit}
    if notice_date:
        params["notice_date"] = notice_date
    if keywords:
        params["keywords"] = keywords
    data = await _post("/api/jobs/notice-screen", params)
    return json.dumps(data, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run()
