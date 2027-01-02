/* Alpha frontend module: stock.js — 个股选择与K线详情.
 * 无构建、classic script，按 index.html 中的顺序加载，函数挂在全局作用域。
 */

/* ==================== 实时行情辅助 ==================== */

async function _fetchRealtimeBar(symbol) {
  if (!symbol) return null;
  try {
    const rt = await request(`/api/stock/${symbol}/realtime`);
    return (rt && rt.found) ? rt : null;
  } catch (_) {
    return null;
  }
}

/* ==================== Funnel symbol select ==================== */

async function selectSymbol(symbol) {
  state.selectedSymbol = symbol;
  state.selectedHotSymbol = null;
  renderFunnel();
  renderHotStocks();
  renderStockSummary(null);
  renderChartPlaceholder('加载中...');
  try {
    const [detailRes, rtRes] = await Promise.allSettled([
      request(`/api/stock/${symbol}/detail?kline_days=30`),
      _fetchRealtimeBar(symbol),
    ]);
    if (state.selectedSymbol !== symbol) return;
    if (detailRes.status === 'rejected') throw detailRes.reason;
    const detail = detailRes.value;
    const rt = rtRes.status === 'fulfilled' ? rtRes.value : null;
    const rows = mergeRealtimeBar(detail.kline || [], rt);
    renderStockSummary(detail);
    renderKlineChart(rows);
    _scrollToRightPanel();
  } catch (err) {
    if (state.selectedSymbol !== symbol) return;
    renderStockSummary(null);
    renderChartPlaceholder(`加载失败: ${err.message}`);
  }
}

async function selectHotStock(item) {
  state.selectedHotSymbol = item.symbol;
  renderHotStocks();
  const klineSection = document.getElementById('marketKlineSection');
  if (klineSection) klineSection.style.display = '';
  renderMarketChartPlaceholder('加载中...');
  try {
    const [klineRes, rtRes] = await Promise.allSettled([
      request(`/api/kline/${item.symbol}?days=30`),
      _fetchRealtimeBar(item.symbol),
    ]);
    if (state.selectedHotSymbol !== item.symbol) return;
    let payload = klineRes.status === 'fulfilled' ? klineRes.value : null;
    if (!payload?.items?.length) {
      try {
        const detail = await request(`/api/stock/${item.symbol}/detail?kline_days=30`);
        payload = { items: detail?.kline || [], count: Number(detail?.kline?.length || 0) };
      } catch (_) {}
    }
    if (state.selectedHotSymbol !== item.symbol) return;
    if (!payload && klineRes.status === 'rejected') throw klineRes.reason;
    const rt = rtRes.status === 'fulfilled' ? rtRes.value : null;
    const rows = mergeRealtimeBar(payload?.items || [], rt);
    renderStockSummaryLite(item, { ...(payload || {}), count: rows.length });
    renderMarketKlineChart(rows);
  } catch (err) {
    if (state.selectedHotSymbol !== item.symbol) return;
    renderMarketChartPlaceholder(`加载失败: ${err.message}`);
    setStatus(`热门个股加载失败: ${err.message}`, 'error');
  }
}
