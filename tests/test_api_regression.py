"""全站 API 回归测试 — 覆盖所有 read-only 端点 + 非破坏性 POST。

运行：
    cd Alpha
    python3 -m pytest tests/test_api_regression.py -v --tb=short

前提：后端必须已启动在 127.0.0.1:18890。
"""
from __future__ import annotations

import os
import pytest
import httpx

os.environ["no_proxy"] = "*"
os.environ["NO_PROXY"] = "*"

BASE_URL = os.environ.get("ALPHA_TEST_BASE_URL", "http://127.0.0.1:18890")
TEST_SYMBOL = "600519"  # 贵州茅台，主板大盘股


@pytest.fixture(scope="module")
def client():
    transport = httpx.HTTPTransport(proxy=None)
    with httpx.Client(base_url=BASE_URL, timeout=60.0, transport=transport) as c:
        yield c


# ─────────────────────────────────────────────
# 1. 静态页面
# ─────────────────────────────────────────────

class TestStaticPages:
    def test_root_page(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "html" in r.headers.get("content-type", "").lower() or len(r.content) > 100

    def test_notice_page(self, client):
        r = client.get("/notice", follow_redirects=True)
        assert r.status_code == 200

    def test_static_app_js(self, client):
        r = client.get("/static/app.js")
        assert r.status_code == 200
        assert len(r.content) > 1000

    def test_static_styles_css(self, client):
        r = client.get("/static/styles.css")
        assert r.status_code == 200

    def test_static_index_html(self, client):
        r = client.get("/static/index.html")
        assert r.status_code == 200

    def test_legacy_page(self, client):
        r = client.get("/legacy")
        assert r.status_code == 200
        assert "html" in r.headers.get("content-type", "").lower()


# ─────────────────────────────────────────────
# 2. 大盘行情
# ─────────────────────────────────────────────

class TestMarket:
    def test_hot_concepts(self, client):
        r = client.get("/api/market/hot-concepts")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)
        # items 可能叫 concepts 或 items
        assert any(k in data for k in ("items", "concepts", "data"))

    def test_hot_stocks(self, client):
        r = client.get("/api/market/hot-stocks")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)

    def test_stock_realtime(self, client):
        r = client.get(f"/api/stock/{TEST_SYMBOL}/realtime")
        assert r.status_code in (200, 404)  # 盘后/停牌时 404 可接受

    def test_stock_detail(self, client):
        r = client.get(f"/api/stock/{TEST_SYMBOL}/detail")
        assert r.status_code == 200
        data = r.json()
        assert "symbol" in data or "name" in data or "kline" in data

    def test_stock_detail_with_kline_days(self, client):
        r = client.get(f"/api/stock/{TEST_SYMBOL}/detail?kline_days=30")
        assert r.status_code == 200


# ─────────────────────────────────────────────
# 3. 策略漏斗
# ─────────────────────────────────────────────

class TestFunnel:
    def test_funnel_snapshot(self, client):
        r = client.get("/api/funnel")
        assert r.status_code == 200
        data = r.json()
        assert "pools" in data or "trade_date" in data

    def test_strategy_profile(self, client):
        r = client.get("/api/strategy/profile")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)

    def test_first_limit_alpha_status(self, client):
        r = client.get("/api/strategy/first-limit-alpha/status")
        assert r.status_code == 200
        data = r.json()
        assert "artifact_root" in data

    def test_quiet_breakout_snapshot(self, client):
        r = client.get("/api/strategy/quiet-breakout")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)


# ─────────────────────────────────────────────
# 4. 热门股票智能分析
# ─────────────────────────────────────────────


class TestHotStockAI:
    def test_hot_stock_ai_snapshot(self, client):
        r = client.get("/api/strategy/hot-stock-ai")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)
        assert "pools" in data

    def test_hot_stock_ai_config(self, client):
        r = client.get("/api/strategy/hot-stock-ai/config")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)
        assert "top_n" in data
        assert "tradingagents_enabled" in data

    def test_hot_stock_ai_config_update(self, client):
        r = client.get("/api/strategy/hot-stock-ai/config")
        cfg = r.json()
        payload = {
            "auto_refresh_enabled": bool(cfg.get("auto_refresh_enabled", True)),
            "tradingagents_top_n": int(cfg.get("tradingagents_top_n", 3)),
        }
        r2 = client.post("/api/strategy/hot-stock-ai/config", json=payload)
        assert r2.status_code == 200

    def test_hot_stock_ai_pool_move_route(self, client):
        r = client.post(
            "/api/strategy/hot-stock-ai/pool/move",
            json={"symbol": "NO_SUCH_SYMBOL", "target_pool": "focus"},
        )
        assert r.status_code == 404


# ─────────────────────────────────────────────
# 5. K 线缓存
# ─────────────────────────────────────────────

class TestKlineCache:
    def test_kline_by_symbol(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}?days=30")
        assert r.status_code == 200
        data = r.json()
        assert "items" in data or "kline" in data

    def test_kline_cache_stats(self, client):
        r = client.get("/api/jobs/kline-cache/stats")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)

    def test_kline_cache_status(self, client):
        r = client.get("/api/jobs/kline-cache/status")
        assert r.status_code == 200

    def test_kline_cache_progress(self, client):
        r = client.get("/api/jobs/kline-cache/progress")
        assert r.status_code == 200

    def test_kline_cache_logs(self, client):
        r = client.get("/api/jobs/kline-cache/logs?limit=5")
        assert r.status_code == 200
        data = r.json()
        assert "items" in data or "logs" in data or isinstance(data, list)

    def test_kline_cache_report(self, client):
        r = client.get("/api/jobs/kline-cache/report")
        assert r.status_code == 200

    def test_enrichment_status(self, client):
        r = client.get("/api/jobs/kline-cache/enrichment-status")
        assert r.status_code == 200
        data = r.json()
        items = data.get("items")
        assert isinstance(items, list)
        # #22 之后数据集会持续增加，这里锁住结构与下限而不是写死条数
        assert len(items) >= 5
        names = [item.get("dataset") for item in items]
        assert len(set(names)) == len(names), "同一数据集不应重复出现"
        for item in items:
            assert {"dataset", "status"} <= set(item), f"缺少状态字段: {item}"

    def test_kline_extras(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}/extras?days=30")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)

    def test_kline_moneyflow(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}/moneyflow?days=30")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)

    def test_kline_minute(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}/minute?limit=60")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)

    def test_kline_minute_accepts_compact_date(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}/minute?trade_date=20261021")
        assert r.status_code == 200
        assert r.json().get("trade_date") == "2026-10-21"

    def test_kline_minute_rejects_invalid_date(self, client):
        r = client.get(f"/api/kline/{TEST_SYMBOL}/minute?trade_date=not-a-date")
        assert r.status_code == 400

    def test_market_capital_flow(self, client):
        r = client.get("/api/market/capital-flow?days=30")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)

    def test_market_index_daily(self, client):
        r = client.get("/api/market/index-daily?ts_code=000001.SH&days=30")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)


# ─────────────────────────────────────────────
# 6. 公告
# ─────────────────────────────────────────────

class TestNotice:
    def test_notice_funnel(self, client):
        r = client.get("/api/notice/funnel")
        assert r.status_code == 200

    def test_notice_keywords(self, client):
        r = client.get("/api/notice/keywords")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)


# ─────────────────────────────────────────────
# 7. Hermes Agent
# ─────────────────────────────────────────────

class TestAgent:
    def test_agent_status(self, client):
        r = client.get("/api/agent/status")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)

    def test_agent_tasks(self, client):
        r = client.get("/api/agent/tasks?limit=5")
        assert r.status_code == 200
        data = r.json()
        assert "items" in data

    def test_monitor_config(self, client):
        r = client.get("/api/agent/monitor/config")
        assert r.status_code == 200

    def test_monitor_messages(self, client):
        r = client.get("/api/agent/monitor/messages?limit=5")
        assert r.status_code == 200


# ─────────────────────────────────────────────
# 8. 模拟盘
# ─────────────────────────────────────────────

class TestPaper:
    def test_positions(self, client):
        r = client.get("/api/paper/positions")
        assert r.status_code == 200

    def test_history(self, client):
        r = client.get("/api/paper/history")
        assert r.status_code == 200

    def test_summary(self, client):
        r = client.get("/api/paper/summary")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, dict)

    def test_trades(self, client):
        r = client.get("/api/paper/trades?limit=5")
        assert r.status_code == 200

    def test_settings(self, client):
        r = client.get("/api/paper/settings")
        assert r.status_code == 200


# ─────────────────────────────────────────────
# 9. 已移除提案 / Hermes AI 能力接口
# ─────────────────────────────────────────────

class TestRemovedProposalApis:
    @pytest.mark.parametrize("path,method", [
        ("/api/agent/proposals", "get"),
        ("/api/agent/proposals/stats", "get"),
        ("/api/agent/proposals/999999", "get"),
        ("/api/agent/proposals/999999/approve", "post"),
        ("/api/agent/proposals/999999/reject", "post"),
        ("/api/agent/proposals/batch", "post"),
        ("/api/agent/proposals/create", "post"),
        ("/api/hermes-ai/proposal-learner", "get"),
        ("/api/hermes-ai/risk", "get"),
        ("/api/hermes-ai/risk/config", "post"),
        ("/api/hermes-ai/risk/tick", "post"),
        ("/api/hermes-ai/auto-trade", "get"),
        ("/api/hermes-ai/auto-trade/config", "post"),
        ("/api/hermes-ai/auto-trade/tick", "post"),
        ("/api/hermes-ai/backtest", "get"),
        ("/api/hermes-ai/backtest/run", "post"),
        ("/api/hermes-ai/research/600519", "post"),
        ("/api/hermes-ai/news-insight", "get"),
        ("/api/hermes-ai/news-insight/run", "post"),
        ("/api/hermes-ai/weekly-report", "get"),
        ("/api/hermes-ai/weekly-report/run", "post"),
    ])
    def test_removed_routes_return_404(self, client, path, method):
        if method == "post":
            r = client.post(path, json={})
        else:
            r = client.get(path)
        assert r.status_code == 404


# ─────────────────────────────────────────────
# 10. 公告详情（基础可访问性）
# ─────────────────────────────────────────────

class TestNoticeDetail:
    def test_notice_detail_may_404(self, client):
        """公告详情：可能 200/404，不应 500"""
        r = client.get(f"/api/notice/{TEST_SYMBOL}/detail")
        assert r.status_code in (200, 404)


# ─────────────────────────────────────────────
# 12. 响应时延健康检查
# ─────────────────────────────────────────────

class TestPerformance:
    @pytest.mark.parametrize("path", [
        "/api/funnel",
        "/api/strategy/profile",
        "/api/agent/status",
        "/api/paper/summary",
        "/api/jobs/kline-cache/stats",
        "/api/dashboard/overview",
        "/api/market/indices",
        "/api/market/breadth",
        "/api/daban/overview",
    ])
    def test_fast_endpoints_under_3s(self, client, path):
        """关键只读端点应在 3 秒内返回。"""
        import time
        t0 = time.time()
        r = client.get(path)
        elapsed = time.time() - t0
        assert r.status_code == 200, f"{path} 返回 {r.status_code}"
        assert elapsed < 3.0, f"{path} 耗时 {elapsed:.2f}s 超过 3s"


# ─────────────────────────────────────────────
# 12b. Phase 2B/2C 数据全景 BFF、打板研究与历史归档
# ─────────────────────────────────────────────

class TestDashboardAndDabanRichness:
    def test_dashboard_overview(self, client):
        r = client.get("/api/dashboard/overview")
        assert r.status_code == 200
        data = r.json()
        for key in (
            "server_time",
            "market_session",
            "indices",
            "breadth",
            "sentiment",
            "capital_flow",
            "hot_concepts",
            "hot_stocks",
            "funnel_stats",
            "limit_board_summary",
            "paper_summary",
            "kline_stats",
            "timing_plan",
        ):
            assert key in data, f"/api/dashboard/overview 缺少字段 {key}"

    def test_market_indices(self, client):
        r = client.get("/api/market/indices?days=30")
        assert r.status_code == 200
        assert isinstance(r.json().get("items"), list)

    def test_market_breadth(self, client):
        r = client.get("/api/market/breadth")
        assert r.status_code == 200
        data = r.json()
        assert "total_stocks" in data and isinstance(data.get("distribution"), list)

    def test_stock_profile_360(self, client):
        r = client.get(f"/api/stock/{TEST_SYMBOL}/profile?days=60")
        assert r.status_code == 200
        data = r.json()
        assert data.get("symbol") == TEST_SYMBOL
        assert "kline" in data and "indicators" in data

    def test_stocks_search(self, client):
        r = client.get("/api/stocks/search?q=600519&limit=5")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data.get("items"), list)

    def test_daban_overview(self, client):
        r = client.get("/api/daban/overview")
        assert r.status_code == 200
        data = r.json()
        assert "limit_board" in data and "sentiment" in data and "timing_plan" in data

    def test_daban_timing_plan(self, client):
        r = client.get("/api/daban/timing/plan")
        assert r.status_code == 200
        assert "risk_level" in r.json()

    def test_daban_hotmoney_summary(self, client):
        r = client.get("/api/daban/hotmoney/summary")
        assert r.status_code == 200
        assert isinstance(r.json().get("active_seats"), list)

    def test_daban_factors_capability(self, client):
        r = client.get("/api/daban/factors/capability")
        assert r.status_code == 200
        assert isinstance(r.json(), dict)

    def test_funnel_history_dates(self, client):
        r = client.get("/api/funnel/history/dates?limit=30")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data.get("dates"), list) and "count" in data


# ─────────────────────────────────────────────
# 13. 健康检查 / 任务队列 / 指标
# ─────────────────────────────────────────────

class TestSystemObservability:
    def test_health(self, client):
        r = client.get("/api/health")
        assert r.status_code in (200, 503)
        data = r.json()
        assert data["status"] in ("ok", "degraded", "error")
        assert set(data["checks"]) == {
            "database", "background_tasks", "kline_data", "jobs",
        }
        # 回归环境数据库必须可读；数据未同步允许 degraded
        assert data["checks"]["database"]["status"] == "ok"
        assert data["status"] in ("ok", "degraded")
        assert "supervisor" in data and "loops" in data["supervisor"]

    def test_metrics(self, client):
        r = client.get("/api/metrics")
        assert r.status_code == 200
        data = r.json()
        assert "counters" in data["metrics"]
        assert "requests_total" in data["metrics"]["counters"]
        assert "queued" in data["jobs"]
        assert "pg_pools" in data and "loops" in data

    def test_jobs_list(self, client):
        r = client.get("/api/jobs?limit=5")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data["items"], list)
        assert data["total"] == len(data["items"])

    def test_unknown_job_404(self, client):
        r = client.get("/api/jobs/definitely-not-a-job")
        assert r.status_code == 404

    def test_request_id_header(self, client):
        r = client.get("/api/health", headers={"X-Request-ID": "regression-trace"})
        assert r.headers.get("X-Request-ID") == "regression-trace"


# ─────────────────────────────────────────────
# 14. 写入校验（只发非法请求，不落库）
# ─────────────────────────────────────────────

class TestRequestValidation:
    def test_paper_settings_invalid_rate(self, client):
        r = client.post("/api/paper/settings", json={"commission_rate": 2})
        assert r.status_code == 422
        assert r.json()["detail"]

    def test_paper_buy_invalid_qty(self, client):
        r = client.post("/api/paper/buy", json={"symbol": "600519", "qty": "abc"})
        assert r.status_code == 422

    def test_hot_stock_ai_config_invalid(self, client):
        r = client.post("/api/strategy/hot-stock-ai/config", json={"top_n": 1})
        assert r.status_code == 422

    def test_custom_strategy_invalid_rule(self, client):
        r = client.post(
            "/api/strategy/custom",
            json={"name": "非法策略", "rules": [{"rule_code": "not_a_rule"}]},
        )
        assert r.status_code == 422

    def test_backtest_query_bounds(self, client):
        r = client.post("/api/strategy/custom/any-id/backtest?hold_days=0")
        assert r.status_code == 422
