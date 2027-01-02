/* Alpha frontend module: predict-modal.js — 30日 K线详情弹窗与统计摘要.
 * 无构建、classic script，按 index.html 中的顺序加载，函数挂在全局作用域。
 */

/* ==================== K线详情弹窗 ==================== */

let _predictModalReqId = 0;

function closePredictModal() {
  _predictModalReqId += 1;
  const modal = document.getElementById('predictModal');
  if (modal) modal.style.display = 'none';
  if (state.predictChart) { state.predictChart.dispose(); state.predictChart = null; }
}

function ensurePredictChart() {
  const dom = document.getElementById('predictChart');
  if (!dom || !window.echarts) return null;
  if (state.predictChart) state.predictChart.dispose();
  state.predictChart = window.echarts.init(dom);
  return state.predictChart;
}

function _renderPredictModalSubtitle(metrics, options, rt) {
  const subEl = document.getElementById('predictModalSubtitle');
  if (!subEl) return;
  const m = metrics || {};
  const price = (rt && Number(rt.close) > 0) ? Number(rt.close) : Number(m.price || 0);
  const pct = (rt && Number.isFinite(Number(rt.change_pct)))
    ? Number(rt.change_pct)
    : Number(m.pct_change || 0);
  const pctCls = pct > 0 ? 'up' : (pct < 0 ? 'down' : 'neutral');
  const sign = pct > 0 ? '+' : '';
  const parts = [];
  if (price > 0) parts.push(`<span>现价: ${fmtNum(price, 2)}</span>`);
  if (price > 0 || m.pct_change !== undefined || (rt && rt.change_pct !== undefined)) {
    parts.push(`<span class="${pctCls}">涨跌: ${sign}${fmtNum(pct, 2)}%</span>`);
  }
  if (m.volume_ratio !== undefined && m.volume_ratio !== null) {
    parts.push(`<span>放量比: ${fmtNum(m.volume_ratio, 2)}</span>`);
  }
  if (m.breakout_level !== undefined && m.breakout_level !== null && Number(m.breakout_level) > 0) {
    parts.push(`<span>突破位: ${fmtNum(m.breakout_level, 2)}</span>`);
  }
  if (options && options.badge) {
    parts.push(`<span class="${esc(options.badgeClass || 'predict-modal-badge')}">${esc(options.badge)}</span>`);
  }
  subEl.innerHTML = parts.join('');
}

async function openPredictModal(symbol, detail, options = {}) {
  const modal = document.getElementById('predictModal');
  if (!modal) return;
  modal.style.display = 'flex';
  const reqId = ++_predictModalReqId;

  const info = (detail && typeof detail === 'object')
    ? detail
    : { name: typeof detail === 'string' && detail ? detail : symbol, kline: [], metrics: {} };
  let name = info.name || symbol;
  let metrics = info.metrics || {};
  const titleSuffix = options.titleSuffix || '30日K线详情';

  const titleEl = document.getElementById('predictModalTitle');
  const statusEl = document.getElementById('predictStatus');
  const summaryEl = document.getElementById('predictSummary');
  if (titleEl) titleEl.textContent = `${name} (${symbol}) — ${titleSuffix}`;
  _renderPredictModalSubtitle(metrics, options, null);
  if (summaryEl) summaryEl.innerHTML = '';

  const presetKline = Array.isArray(info.kline) ? info.kline : [];
  if (presetKline.length) {
    renderPredictChartHistory(presetKline);
    renderKlineDetailSummary(presetKline, null);
    if (statusEl) statusEl.innerHTML = '<span class="loading">正在刷新最新K线与实时行情...</span>';
  } else if (statusEl) {
    statusEl.innerHTML = '<span class="loading">正在加载30日历史K线...</span>';
  }

  try {
    const [klineRes, rtRes] = await Promise.allSettled([
      request(`/api/kline/${symbol}?days=30`),
      _fetchRealtimeBar(symbol),
    ]);
    if (reqId !== _predictModalReqId) return;

    let rows = (klineRes.status === 'fulfilled' && Array.isArray(klineRes.value?.items))
      ? klineRes.value.items
      : [];
    if (!rows.length) rows = presetKline.slice();

    if (!rows.length) {
      try {
        const d = await request(`/api/stock/${symbol}/detail?kline_days=30`);
        if (reqId !== _predictModalReqId) return;
        if (d) {
          if (d.name) name = d.name;
          if (d.metrics && Object.keys(d.metrics).length) metrics = d.metrics;
          if (Array.isArray(d.kline) && d.kline.length) rows = d.kline;
          if (titleEl) titleEl.textContent = `${name} (${symbol}) — ${titleSuffix}`;
        }
      } catch (_) {}
    }

    const rt = rtRes.status === 'fulfilled' ? rtRes.value : null;
    const merged = mergeRealtimeBar(rows, rt);
    _renderPredictModalSubtitle(metrics, options, rt);

    if (merged.length) {
      renderPredictChartHistory(merged);
      renderKlineDetailSummary(merged, rt);
      if (statusEl) statusEl.innerHTML = '';
      return;
    }

    if (klineRes.status === 'rejected') throw klineRes.reason;
    if (statusEl) statusEl.innerHTML = '<span>暂无30日历史K线数据</span>';
    const chart = ensurePredictChart();
    if (chart) chart.setOption(_placeholderOption('暂无K线数据'), true);
  } catch (err) {
    if (reqId !== _predictModalReqId) return;
    if (statusEl) statusEl.innerHTML = `<span class="error">K线加载失败: ${esc(err?.message || String(err))}</span>`;
    if (!presetKline.length) {
      const chart = ensurePredictChart();
      if (chart) {
        chart.setOption({
          animation: false, xAxis: { show: false }, yAxis: { show: false }, series: [],
          graphic: { type: 'text', left: 'center', top: 'middle', style: { text: 'K线加载失败', fill: '#ef4444', font: '14px sans-serif' } },
        }, true);
      }
    }
  }
}

function renderPredictChartHistory(rows) {
  const chart = ensurePredictChart();
  if (!chart || !rows || !rows.length) return;
  chart.setOption(_klineOption(rows), true);
}

function renderKlineDetailSummary(rows, rt) {
  const container = document.getElementById('predictSummary');
  if (!container) return;
  if (!rows || !rows.length) {
    container.innerHTML = '';
    return;
  }
  const first = rows[0];
  const last = rows[rows.length - 1];
  const prev = rows.length >= 2 ? rows[rows.length - 2] : null;
  const lastClose = Number(last.close || 0);
  const firstOpen = Number(first.open || first.close || 0);
  const maxHigh = Math.max(...rows.map(k => Number(k.high || k.close || 0)));
  const minLow = Math.min(...rows.map(k => Number(k.low || k.close || 0)));

  let dayPct = null;
  if (rt && rt.found && Number.isFinite(Number(rt.change_pct))) {
    dayPct = Number(rt.change_pct);
  } else if (prev && Number(prev.close) > 0) {
    dayPct = ((lastClose - Number(prev.close)) / Number(prev.close)) * 100;
  }
  const rangePct = firstOpen > 0 ? ((lastClose - firstOpen) / firstOpen) * 100 : null;

  const fmtPct = (v) => {
    if (v === null || !Number.isFinite(v)) return { cls: 'neutral', txt: '--' };
    const cls = v > 0 ? 'up' : (v < 0 ? 'down' : 'neutral');
    const sign = v > 0 ? '+' : '';
    return { cls, txt: `${sign}${fmtNum(v, 2)}%` };
  };
  const dayFmt = fmtPct(dayPct);
  const rangeFmt = fmtPct(rangePct);
  const volText = Number(last.volume || 0) > 0
    ? `${fmtNum(Number(last.volume) / 10000, 1)}万`
    : '--';
  const amtText = Number(last.amount || 0) > 0
    ? `${fmtNum(Number(last.amount) / 1e8, 2)}亿`
    : '--';

  const items = [
    `<div class="predict-summary-item">
      <span class="predict-summary-label">${last._realtime ? '最新实时价' : '最新收盘'} (${esc(last.date)})</span>
      <span class="predict-summary-value">${fmtNum(lastClose, 2)}</span>
    </div>`,
    `<div class="predict-summary-item">
      <span class="predict-summary-label">当日涨跌幅</span>
      <span class="predict-summary-value ${dayFmt.cls}">${dayFmt.txt}</span>
    </div>`,
    `<div class="predict-summary-item">
      <span class="predict-summary-label">区间最高价</span>
      <span class="predict-summary-value">${fmtNum(maxHigh, 2)}</span>
    </div>`,
    `<div class="predict-summary-item">
      <span class="predict-summary-label">区间最低价</span>
      <span class="predict-summary-value">${fmtNum(minLow, 2)}</span>
    </div>`,
    `<div class="predict-summary-item">
      <span class="predict-summary-label">区间涨跌幅 (${safeInt(rows.length)}日)</span>
      <span class="predict-summary-value ${rangeFmt.cls}">${rangeFmt.txt}</span>
    </div>`,
    `<div class="predict-summary-item">
      <span class="predict-summary-label">最新成交量 / 成交额</span>
      <span class="predict-summary-value">${volText} / ${amtText}</span>
    </div>`,
    `<div class="predict-summary-meta">
      区间: ${esc(first.date)} ~ ${esc(last.date)} · 共 ${safeInt(rows.length)} 根日K${rt && rt.found ? ' · 已合并当日实时行情' : ''}
    </div>`,
  ];

  container.innerHTML = items.join('');
}
