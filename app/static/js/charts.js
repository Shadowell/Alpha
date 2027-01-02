/* Alpha frontend module: charts.js — ECharts K线图表.
 * 无构建、classic script，按 index.html 中的顺序加载，函数挂在全局作用域。
 */

/* ==================== Chart ==================== */

function _initChart(domId, stateKey) {
  if (state[stateKey]) return state[stateKey];
  const dom = document.getElementById(domId);
  if (!dom || !window.echarts) return null;
  state[stateKey] = window.echarts.init(dom);
  return state[stateKey];
}

function ensureChart() { return _initChart('klineChart', 'chart'); }
function ensureMarketChart() { return _initChart('marketKlineChart', 'marketChart'); }

window.addEventListener('resize', () => {
  if (state.chart) state.chart.resize();
  if (state.marketChart) state.marketChart.resize();
});

function _calcMA(closes, period) {
  const result = [];
  for (let i = 0; i < closes.length; i++) {
    if (i < period - 1) { result.push(null); continue; }
    let sum = 0;
    for (let j = 0; j < period; j++) sum += closes[i - j];
    result.push(+(sum / period).toFixed(2));
  }
  return result;
}

function _klineOption(rows) {
  const categoryData = rows.map((x) => x.date);
  const candleData = rows.map((x) => [x.open, x.close, x.low, x.high]);
  const volumeData = rows.map((x, idx) => [idx, x.volume, x.close >= x.open ? 1 : -1]);
  const closes = rows.map((x) => x.close);
  const ma5 = _calcMA(closes, 5);
  const ma10 = _calcMA(closes, 10);
  const ma30 = _calcMA(closes, 30);
  return {
    animation: false, backgroundColor: 'transparent',
    legend: {
      show: true, top: 0, right: 20,
      textStyle: { color: '#8da2bb', fontSize: 11 },
      itemWidth: 14, itemHeight: 2, itemGap: 12,
      data: ['MA5', 'MA10', 'MA30'],
    },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'cross' },
      backgroundColor: 'rgba(15,23,42,0.92)', borderColor: '#334155',
      textStyle: { color: '#e2e8f0', fontSize: 12 },
      formatter: function(params) {
        if (!params || !params.length) return '';
        const idx = params[0].dataIndex;
        const k = rows[idx];
        if (!k) return '';
        const tag = k._realtime ? ' <span style="color:#38bdf8">[实时]</span>' : '';
        let html = `<div style="font-weight:600;margin-bottom:4px">${esc(k.date)}${tag}</div>`;
        html += `<div>收: ${fmtNum(k.close, 2)} &nbsp; 高: ${fmtNum(k.high, 2)}</div>`;
        html += `<div>开: ${fmtNum(k.open, 2)} &nbsp; 低: ${fmtNum(k.low, 2)}</div>`;
        if (k.volume) html += `<div>量: ${(Number(k.volume) / 10000).toFixed(0)}万</div>`;
        return html;
      },
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }], label: { backgroundColor: '#334155' } },
    grid: [{ left: 52, right: 18, top: 28, height: '58%' }, { left: 52, right: 18, top: '77%', height: '16%' }],
    xAxis: [
      { type: 'category', data: categoryData, boundaryGap: true, axisLine: { lineStyle: { color: '#64748b' } }, axisLabel: { color: '#94a3b8', fontSize: 11 }, splitLine: { show: false }, min: 'dataMin', max: 'dataMax' },
      { type: 'category', gridIndex: 1, data: categoryData, boundaryGap: true, axisLine: { lineStyle: { color: '#64748b' } }, axisLabel: { show: false }, splitLine: { show: false }, min: 'dataMin', max: 'dataMax' },
    ],
    yAxis: [
      { scale: true, splitArea: { show: false }, axisLine: { lineStyle: { color: '#64748b' } }, axisLabel: { color: '#94a3b8', fontSize: 11 }, splitLine: { lineStyle: { color: '#1e293b' } } },
      { scale: true, gridIndex: 1, splitNumber: 2, axisLine: { lineStyle: { color: '#64748b' } }, axisLabel: { color: '#94a3b8', fontSize: 11 }, splitLine: { lineStyle: { color: '#1e293b' } } },
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100 },
      { show: true, xAxisIndex: [0, 1], type: 'slider', bottom: '3%', borderColor: '#475569' },
    ],
    series: [
      { name: '日K', type: 'candlestick', data: candleData, itemStyle: { color: '#ef4444', color0: '#16a34a', borderColor: '#ef4444', borderColor0: '#16a34a' } },
      { name: 'MA5', type: 'line', data: ma5, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#fbbf24' }, connectNulls: false },
      { name: 'MA10', type: 'line', data: ma10, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#60a5fa' }, connectNulls: false },
      { name: 'MA30', type: 'line', data: ma30, smooth: true, symbol: 'none', lineStyle: { width: 1, color: '#a78bfa' }, connectNulls: false },
      { name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: volumeData, itemStyle: { color: (p) => (p.data[2] > 0 ? '#ef4444' : '#16a34a') } },
    ],
  };
}

/**
 * 将当日实时行情（/api/stock/{symbol}/realtime）合并到 30 日历史 K 线末尾。
 * 若最后一条已是同交易日则原地更新，若实时日期更新则追加为当日实时柱。
 */
function mergeRealtimeBar(rows, rt) {
  const base = Array.isArray(rows) ? rows.slice() : [];
  if (!rt || !rt.found || !rt.date) return base;
  const close = Number(rt.close);
  if (!(close > 0)) return base;
  const rtBar = {
    date: String(rt.date),
    open: Number(rt.open) > 0 ? Number(rt.open) : close,
    high: Number(rt.high) > 0 ? Number(rt.high) : close,
    low: Number(rt.low) > 0 ? Number(rt.low) : close,
    close,
    volume: Number(rt.volume) || 0,
    amount: Number(rt.amount) || 0,
    _realtime: true,
  };
  if (!base.length) return [rtBar];
  const last = base[base.length - 1];
  const lastDate = String((last && last.date) || '');
  if (lastDate === rtBar.date) {
    base[base.length - 1] = { ...last, ...rtBar };
  } else if (rtBar.date > lastDate) {
    base.push(rtBar);
  }
  return base;
}

function _placeholderOption(text) {
  return {
    animation: false, xAxis: { show: false }, yAxis: { show: false }, series: [],
    graphic: { type: 'text', left: 'center', top: 'middle', style: { text, fill: '#94a3b8', font: '14px sans-serif' } },
  };
}

function renderChartPlaceholder(text) {
  const chart = ensureChart();
  if (!chart) return;
  chart.clear();
  chart.setOption(_placeholderOption(text));
}

function renderKlineChart(rows) {
  const chart = ensureChart();
  if (!chart) return;
  if (!rows || !rows.length) { renderChartPlaceholder('暂无K线数据'); return; }
  chart.setOption(_klineOption(rows), true);
}

function renderMarketChartPlaceholder(text) {
  const chart = ensureMarketChart();
  if (!chart) return;
  chart.clear();
  chart.setOption(_placeholderOption(text));
}

function renderMarketKlineChart(rows) {
  const chart = ensureMarketChart();
  if (!chart) return;
  if (!rows || !rows.length) { renderMarketChartPlaceholder('暂无K线数据'); return; }
  chart.setOption(_klineOption(rows), true);
}

function _chgCls(v) {
  const n = Number(v || 0);
  return n > 0 ? 'up' : (n < 0 ? 'down' : 'neutral');
}

function renderStockSummary(detail) {
  const root = document.getElementById('stockSummary');
  if (!root) return;
  if (!detail) { root.innerHTML = '点击左侧股票查看'; return; }
  const m = detail.metrics || {};
  const pct = Number(m.pct_change || 0);
  const pctCls = _chgCls(pct);
  const pctSign = pct > 0 ? '+' : '';
  root.innerHTML = `<span class="summary-stock">${esc(detail.name)}(${esc(detail.symbol)})</span>`
    + `<span class="summary-sep">·</span>`
    + `<span>现价 <b>${fmtNum(m.price, 2)}</b></span>`
    + `<span class="summary-sep">·</span>`
    + `<span class="${pctCls}">涨跌 ${pctSign}${fmtNum(pct, 2)}%</span>`
    + `<span class="summary-sep">·</span>`
    + `<span>放量比 ${fmtNum(m.volume_ratio, 2)}</span>`
    + `<span class="summary-sep">·</span>`
    + `<span>突破位 ${fmtNum(m.breakout_level, 2)}</span>`;
}

function renderStockSummaryLite(item, klinePayload) {
  const root = document.getElementById('marketStockSummary');
  if (!root) return;
  const pct = Number(item.change_pct || 0);
  const pctCls = _chgCls(pct);
  const pctSign = pct > 0 ? '+' : '';
  root.innerHTML = `<span style="font-weight:600">${esc(item.name)}(${esc(item.symbol)})</span>`
    + `<span class="summary-sep" style="margin:0 6px;color:var(--text-dim)">·</span>`
    + `<span>现价 <b>${fmtNum(item.latest_price, 2)}</b></span>`
    + `<span class="summary-sep" style="margin:0 6px;color:var(--text-dim)">·</span>`
    + `<span class="${pctCls}">涨跌 ${pctSign}${fmtNum(pct, 2)}%</span>`
    + `<span class="summary-sep" style="margin:0 6px;color:var(--text-dim)">·</span>`
    + `<span>K线 ${safeInt(klinePayload?.count, 0)}日</span>`;
}

