import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  createColumnHelper,
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type SortingState,
} from '@tanstack/react-table';
import type { EChartsOption } from 'echarts';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Flame,
  Gauge,
  RefreshCw,
  ShieldCheck,
  TrendingUp,
} from 'lucide-react';
import { EChartBox } from '@/components/charts/EChartBox';
import { Sparkline } from '@/components/charts/Sparkline';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard, SkeletonTable } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import {
  chgBgClass,
  chgTextClass,
  fmtInt,
  fmtNum,
  fmtRatioPct,
  fmtSignedPct,
  formatRiskLevel,
  getRegimeStyle,
} from '@/lib/format';
import type {
  CapitalFlowItem,
  DashboardOverviewResponse,
  HotConceptItem,
  HotStockItem,
  MarketBreadthResponse,
  MarketIndexItem,
  MarketIndicesResponse,
  SentimentPoint,
} from '@/lib/types';

async function fetchDashboardOverviewWithFallback(): Promise<DashboardOverviewResponse> {
  try {
    return await apiRequest<DashboardOverviewResponse>('/api/dashboard/overview');
  } catch {
    // Graceful parallel fallback to atomic endpoints
    const [indicesRes, breadthRes, conceptsRes, stocksRes, sentLatest, sentHist, capFlow] =
      await Promise.allSettled([
        apiRequest<MarketIndicesResponse>('/api/market/indices?days=60'),
        apiRequest<MarketBreadthResponse>('/api/market/breadth'),
        apiRequest<{ trade_date?: string; items: HotConceptItem[] }>('/api/market/hot-concepts'),
        apiRequest<{ trade_date?: string; items: HotStockItem[] }>('/api/market/hot-stocks'),
        apiRequest<{ available: boolean; latest: SentimentPoint | null }>(
          '/api/market/sentiment/latest',
        ),
        apiRequest<{ items: SentimentPoint[] }>('/api/market/sentiment/history?limit=30'),
        apiRequest<{ items: CapitalFlowItem[] }>('/api/market/capital-flow?days=20'),
      ]);

    return {
      degraded_sections: ['overview_fallback'],
      indices: indicesRes.status === 'fulfilled' ? indicesRes.value : null,
      breadth: breadthRes.status === 'fulfilled' ? breadthRes.value : null,
      hot_concepts: conceptsRes.status === 'fulfilled' ? conceptsRes.value : null,
      hot_stocks: stocksRes.status === 'fulfilled' ? stocksRes.value : null,
      sentiment:
        sentLatest.status === 'fulfilled' || sentHist.status === 'fulfilled'
          ? {
              available: sentLatest.status === 'fulfilled' ? sentLatest.value.available : false,
              latest: sentLatest.status === 'fulfilled' ? sentLatest.value.latest : null,
              history:
                sentHist.status === 'fulfilled'
                  ? [...sentHist.value.items].sort((a, b) =>
                      a.trade_date.localeCompare(b.trade_date),
                    )
                  : [],
            }
          : null,
      capital_flow: capFlow.status === 'fulfilled' ? { items: capFlow.value.items } : null,
    };
  }
}

const colHelper = createColumnHelper<HotStockItem>();

export function MarketWorkspace() {
  const { openStockDrawer, drawerStock, updateServerSession, commandOpen, tokenModalOpen } = useTerminal();
  const [selectedConcept, setSelectedConcept] = useState<string | null>(null);
  const [sorting, setSorting] = useState<SortingState>([{ id: 'rank', desc: false }]);
  const [focusedRowIdx, setFocusedRowIdx] = useState<number>(0);

  const overviewQuery = useQuery({
    queryKey: ['dashboard-overview'],
    queryFn: fetchDashboardOverviewWithFallback,
    refetchInterval: 60_000,
    refetchIntervalInBackground: false,
    staleTime: 25_000,
  });

  const data = overviewQuery.data;

  useEffect(() => {
    if (data?.market_session || data?.server_time) {
      updateServerSession(data.market_session, data.server_time);
    }
  }, [data?.market_session, data?.server_time, updateServerSession]);

  const indices: MarketIndexItem[] = useMemo(() => {
    if (!data?.indices) return [];
    return Array.isArray(data.indices) ? data.indices : data.indices.items ?? [];
  }, [data?.indices]);

  const breadth = data?.breadth;
  const sentimentLatest = data?.sentiment?.latest ?? null;
  const sentimentHistory = useMemo(
    () =>
      [...(data?.sentiment?.history ?? [])].sort((a, b) =>
        a.trade_date.localeCompare(b.trade_date),
      ),
    [data?.sentiment?.history],
  );
  const timingPlan = data?.timing_plan;
  const capitalFlowItems = data?.capital_flow?.items ?? [];
  const hotConcepts = data?.hot_concepts?.items ?? [];
  const allHotStocks = data?.hot_stocks?.items ?? [];

  const filteredStocks = useMemo(() => {
    if (!selectedConcept) return allHotStocks;
    const matched = allHotStocks.filter((s) => {
      const tags = [
        ...(s.concepts ?? []),
        ...(s.concept_tags ?? []).map((t) => (typeof t === 'string' ? t : t.name)),
      ];
      return tags.includes(selectedConcept);
    });
    // If hot stocks lack concept tags, keep full list instead of misleading empty state
    return matched.length > 0 ? matched : allHotStocks;
  }, [allHotStocks, selectedConcept]);

  const conceptFilterApplied =
    Boolean(selectedConcept) && filteredStocks.length < allHotStocks.length;

  const columns = useMemo(
    () => [
      colHelper.accessor('rank', {
        header: '#',
        cell: (info) => (
          <span className="num text-[11px] text-[#64748B]">{info.getValue()}</span>
        ),
      }),
      colHelper.accessor('symbol', {
        header: '代码',
        cell: (info) => (
          <span className="num text-xs text-[#94A3B8]">{info.getValue()}</span>
        ),
      }),
      colHelper.accessor('name', {
        header: '名称',
        cell: (info) => (
          <span className="font-medium text-xs text-[#F1F5F9]">{info.getValue()}</span>
        ),
      }),
      colHelper.accessor('latest_price', {
        header: '最新价',
        cell: (info) => (
          <span className="num text-xs text-[#F1F5F9]">{fmtNum(info.getValue(), 2)}</span>
        ),
      }),
      colHelper.accessor('change_pct', {
        header: '今日涨跌幅',
        cell: (info) => {
          const val = info.getValue();
          const barW = Math.min(100, Math.abs(val) * 5);
          return (
            <div className="flex items-center justify-end gap-2">
              <div className="hidden sm:block h-1.5 w-14 rounded-sm bg-white/[0.04] overflow-hidden">
                <div
                  className={`h-full ${val >= 0 ? 'bg-[#F43F5E]/70' : 'bg-[#10B981]/70'}`}
                  style={{ width: `${barW}%`, marginLeft: val < 0 ? 'auto' : 0 }}
                />
              </div>
              <span className={`num text-xs font-semibold w-16 text-right ${chgTextClass(val)}`}>
                {fmtSignedPct(val)}
              </span>
            </div>
          );
        },
      }),
      colHelper.accessor('change_amount', {
        header: '涨跌额',
        cell: (info) => {
          const val = info.getValue();
          return (
            <span className={`num text-xs ${chgTextClass(val)}`}>
              {val > 0 ? '+' : ''}
              {fmtNum(val, 2)}
            </span>
          );
        },
      }),
      colHelper.accessor('cumulative_10d_pct', {
        header: '近10日累计',
        cell: (info) => {
          const val = info.getValue();
          return (
            <span className={`num text-xs ${chgTextClass(val)}`}>
              {fmtSignedPct(val)}
            </span>
          );
        },
      }),
    ],
    [],
  );

  const table = useReactTable({
    data: filteredStocks,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  const rows = table.getRowModel().rows;

  // Keyboard ↑/↓ row navigation synced with right-side 360° drawer
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (commandOpen || tokenModalOpen) return;
      const target = e.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.tagName === 'SELECT')
      ) {
        return;
      }
      if (!rows.length) return;
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        setFocusedRowIdx((prev) => {
          const next = Math.min(prev + 1, rows.length - 1);
          const stock = rows[next]?.original;
          if (stock && drawerStock) openStockDrawer(stock.symbol, stock.name);
          return next;
        });
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        setFocusedRowIdx((prev) => {
          const next = Math.max(prev - 1, 0);
          const stock = rows[next]?.original;
          if (stock && drawerStock) openStockDrawer(stock.symbol, stock.name);
          return next;
        });
      } else if (e.key === 'Enter' && rows[focusedRowIdx]) {
        const stock = rows[focusedRowIdx].original;
        openStockDrawer(stock.symbol, stock.name);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [rows, focusedRowIdx, drawerStock, openStockDrawer, commandOpen, tokenModalOpen]);

  /* ── Charts ── */

  const sentimentGaugeOption = useMemo<EChartsOption>(() => {
    const score = sentimentLatest?.sentiment_score ?? null;
    const val = score !== null ? Number(score.toFixed(1)) : 0;
    const color =
      score === null
        ? '#64748B'
        : score >= 75
          ? '#F43F5E'
          : score >= 50
            ? '#3B82F6'
            : score >= 30
              ? '#F59E0B'
              : '#38BDF8';

    return {
      series: [
        {
          type: 'gauge',
          startAngle: 205,
          endAngle: -25,
          min: 0,
          max: 100,
          radius: '96%',
          center: ['50%', '62%'],
          progress: { show: true, width: 9, itemStyle: { color } },
          axisLine: { lineStyle: { width: 9, color: [[1, 'rgba(255,255,255,0.08)']] } },
          pointer: { show: false },
          axisTick: { show: false },
          splitLine: { show: false },
          axisLabel: { show: false },
          title: {
            show: true,
            offsetCenter: [0, '26%'],
            fontSize: 10,
            color: '#64748B',
          },
          detail: {
            valueAnimation: true,
            offsetCenter: [0, '-4%'],
            fontSize: 22,
            fontWeight: 700,
            fontFamily: '"JetBrains Mono", monospace',
            color: '#F1F5F9',
            formatter: () => (score === null ? '--' : val.toFixed(1)),
          },
          data: [{ value: val, name: '情绪温度' }],
        },
      ],
    };
  }, [sentimentLatest?.sentiment_score]);

  const sentimentDualOption = useMemo<EChartsOption>(() => {
    const dates = sentimentHistory.map((d) => d.trade_date.slice(5));
    const scores = sentimentHistory.map((d) =>
      d.sentiment_score !== null ? Number(d.sentiment_score.toFixed(1)) : null,
    );
    const heights = sentimentHistory.map((d) => d.max_board_height ?? null);

    return {
      grid: { left: 34, right: 38, top: 28, bottom: 22 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#171D2A',
        borderColor: 'rgba(255,255,255,0.12)',
        textStyle: { color: '#F1F5F9', fontSize: 11 },
      },
      legend: {
        top: 0,
        left: 6,
        itemWidth: 10,
        itemHeight: 6,
        textStyle: { color: '#94A3B8', fontSize: 10 },
      },
      xAxis: {
        type: 'category',
        data: dates,
        axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
        axisLabel: {
          color: '#94A3B8',
          fontSize: 10,
          showMaxLabel: true,
          hideOverlap: true,
          fontFamily: '"JetBrains Mono", monospace',
        },
      },
      yAxis: [
        {
          type: 'value',
          min: 0,
          max: 100,
          axisLabel: { color: '#64748B', fontSize: 10, fontFamily: '"JetBrains Mono", monospace' },
          splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
        },
        {
          type: 'value',
          min: 0,
          minInterval: 1,
          axisLabel: {
            color: '#F59E0B',
            fontSize: 10,
            formatter: '{value}板',
            fontFamily: '"JetBrains Mono", monospace',
          },
          splitLine: { show: false },
        },
      ],
      series: [
        {
          name: '连板高度',
          type: 'bar',
          yAxisIndex: 1,
          barMaxWidth: 10,
          itemStyle: { color: 'rgba(245,158,11,0.35)', borderRadius: [2, 2, 0, 0] },
          data: heights,
        },
        {
          name: '情绪分',
          type: 'line',
          yAxisIndex: 0,
          smooth: 0.25,
          showSymbol: false,
          lineStyle: { width: 2, color: '#3B82F6' },
          areaStyle: {
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: [
                { offset: 0, color: 'rgba(59,130,246,0.22)' },
                { offset: 1, color: 'rgba(59,130,246,0.01)' },
              ],
            },
          },
          data: scores,
        },
      ],
    };
  }, [sentimentHistory]);

  const breadthHistogramOption = useMemo<EChartsOption>(() => {
    const dist = breadth?.distribution ?? [];
    return {
      grid: { left: 38, right: 10, top: 18, bottom: 40 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#171D2A',
        borderColor: 'rgba(255,255,255,0.12)',
        textStyle: { color: '#F1F5F9', fontSize: 11 },
      },
      xAxis: {
        type: 'category',
        data: dist.map((b) => b.bucket),
        axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
        axisLabel: {
          color: '#94A3B8',
          fontSize: 9.5,
          interval: 0,
          rotate: 28,
          margin: 8,
          fontFamily: '"JetBrains Mono", monospace',
        },
      },
      yAxis: {
        type: 'value',
        axisLabel: { color: '#64748B', fontSize: 10, fontFamily: '"JetBrains Mono", monospace' },
        splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
      },
      series: [
        {
          name: '家数',
          type: 'bar',
          barMaxWidth: 22,
          data: dist.map((b) => {
            const isFlat = b.bucket === '0%';
            const isUp = b.bucket.includes('+') || (b.min !== null && b.min !== undefined && b.min > 0);
            const color = isFlat ? '#64748B' : isUp ? '#F43F5E' : '#10B981';
            return {
              value: b.count,
              itemStyle: { color, borderRadius: [2, 2, 0, 0] },
            };
          }),
          label: {
            show: true,
            position: 'top',
            fontSize: 9.5,
            color: '#94A3B8',
            fontFamily: '"JetBrains Mono", monospace',
          },
        },
      ],
    };
  }, [breadth?.distribution]);

  const recentCapitalFlow = useMemo(() => capitalFlowItems.slice(-15), [capitalFlowItems]);

  const capitalFlowOption = useMemo<EChartsOption>(() => {
    return {
      grid: { left: 40, right: 10, top: 16, bottom: 20 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#171D2A',
        borderColor: 'rgba(255,255,255,0.12)',
        textStyle: { color: '#F1F5F9', fontSize: 11 },
      },
      xAxis: {
        type: 'category',
        data: recentCapitalFlow.map((c) => c.trade_date.slice(5)),
        axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
        axisLabel: { color: '#94A3B8', fontSize: 9.5, fontFamily: '"JetBrains Mono", monospace' },
      },
      yAxis: {
        type: 'value',
        splitNumber: 3,
        axisLabel: { color: '#64748B', fontSize: 9.5, fontFamily: '"JetBrains Mono", monospace' },
        splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
      },
      series: [
        {
          name: '北向净流入(亿)',
          type: 'bar',
          barMaxWidth: 16,
          data: recentCapitalFlow.map((c) => {
            const val =
              c.north_money_yi !== undefined && c.north_money_yi !== null
                ? Number(c.north_money_yi.toFixed(2))
                : c.north_money !== undefined && c.north_money !== null
                  ? Number((c.north_money / 100).toFixed(2))
                  : 0;
            return {
              value: val,
              itemStyle: { color: val >= 0 ? '#F43F5E' : '#10B981', borderRadius: [2, 2, 0, 0] },
            };
          }),
        },
      ],
    };
  }, [recentCapitalFlow]);

  const regimeStyle = getRegimeStyle(sentimentLatest?.regime ?? timingPlan?.regime);
  const upTotal = (breadth?.up_count ?? 0) + (breadth?.down_count ?? 0) + (breadth?.flat_count ?? 0);
  const upPct = upTotal > 0 ? ((breadth?.up_count ?? 0) / upTotal) * 100 : 0;
  const flatPct = upTotal > 0 ? ((breadth?.flat_count ?? 0) / upTotal) * 100 : 0;
  const downPct = upTotal > 0 ? ((breadth?.down_count ?? 0) / upTotal) * 100 : 0;

  if (overviewQuery.isLoading) {
    return (
      <div className="space-y-3">
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2.5">
          <SkeletonCard lines={2} />
          <SkeletonCard lines={2} />
          <SkeletonCard lines={2} />
          <SkeletonCard lines={2} />
        </div>
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
          <SkeletonCard lines={7} className="xl:col-span-7" />
          <SkeletonCard lines={7} className="xl:col-span-5" />
        </div>
        <SkeletonTable rows={8} />
      </div>
    );
  }

  if (overviewQuery.isError && !data) {
    return (
      <ErrorBlock
        title="市场总览加载失败"
        message={(overviewQuery.error as Error).message}
        onRetry={() => overviewQuery.refetch()}
      />
    );
  }

  return (
    <div className="space-y-3">
      {/* Row 1: 4 Core Indices Strip */}
      <section aria-label="核心指数" className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-2.5">
        {indices.length > 0 ? (
          indices.slice(0, 4).map((idx) => {
            const positive = (idx.pct_chg ?? 0) >= 0;
            const sparkVals = (idx.sparkline ?? []).map((p) => p.close);
            return (
              <div
                key={idx.ts_code}
                className="terminal-panel px-3 py-2 flex items-center justify-between gap-2 hover:border-white/[0.14] transition-colors"
              >
                <div className="min-w-0 space-y-0.5">
                  <div className="flex items-center gap-1.5">
                    <span className="text-xs font-medium text-[#F1F5F9] truncate">{idx.name}</span>
                    <span className="num text-[10px] text-[#64748B]">{idx.ts_code}</span>
                  </div>
                  <div className="flex items-baseline gap-2">
                    <span className={`num text-[16px] font-bold ${chgTextClass(idx.pct_chg)}`}>
                      {fmtNum(idx.close, 2)}
                    </span>
                    <span
                      className={`num rounded px-1.5 py-0.2 text-[10.5px] font-semibold ${chgBgClass(
                        idx.pct_chg,
                      )}`}
                    >
                      {fmtSignedPct(idx.pct_chg)}
                    </span>
                  </div>
                  <div className="flex items-center gap-2 text-[10.5px] text-[#64748B]">
                    <span className={`num ${chgTextClass(idx.change)}`}>
                      {idx.change != null ? `${idx.change > 0 ? '+' : ''}${fmtNum(idx.change, 2)}` : '--'}
                    </span>
                    <span>·</span>
                    <span className="num">
                      额 {idx.amount_yi != null ? `${fmtNum(idx.amount_yi, 0)}亿` : '--'}
                    </span>
                  </div>
                </div>
                <Sparkline values={sparkVals} positive={positive} width={82} height={28} />
              </div>
            );
          })
        ) : (
          <div className="col-span-full terminal-panel px-4 py-3 text-xs text-[#64748B] flex items-center justify-between">
            <span>指数历史数据尚未回填（等待本地 PG `index_daily` 同步）</span>
            <button
              type="button"
              onClick={() => overviewQuery.refetch()}
              className="inline-flex items-center gap-1 text-[#3B82F6] hover:underline cursor-pointer"
            >
              <RefreshCw className="h-3 w-3" /> 刷新
            </button>
          </div>
        )}
      </section>

      {/* Row 2: 2-Column Sentiment Radar + Breadth & Northbound */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Left: Sentiment Thermometer + 30d Dual Axis + Timing Advice */}
        <section className="terminal-panel p-3.5 xl:col-span-7 flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Gauge className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">市场情绪温度计 & 30日周期</h2>
              <span
                className="rounded px-2 py-0.5 text-[11px] font-semibold"
                style={{
                  color: regimeStyle.color,
                  backgroundColor: regimeStyle.bg,
                  border: `1px solid ${regimeStyle.border}`,
                }}
              >
                {regimeStyle.label}
              </span>
            </div>
            <span className="num text-[11px] text-[#64748B]">
              {sentimentLatest?.trade_date || breadth?.trade_date || '--'}
            </span>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-center">
            {/* Gauge + Core Sentiment Metrics */}
            <div className="md:col-span-4 flex flex-col items-center justify-between rounded border border-white/[0.06] bg-[#0C0F16] p-2">
              <EChartBox option={sentimentGaugeOption} height={116} />
              <div className="w-full grid grid-cols-2 gap-x-2 gap-y-1 pt-1.5 border-t border-white/[0.06] text-[10.5px]">
                <div className="flex items-center justify-between gap-1 whitespace-nowrap">
                  <span className="text-[#64748B]">最高连板</span>
                  <span className="num font-semibold text-[#F59E0B]">
                    {sentimentLatest?.max_board_height ?? breadth?.max_board_height ?? '--'}板
                  </span>
                </div>
                <div className="flex items-center justify-between gap-1 whitespace-nowrap">
                  <span className="text-[#64748B]">炸板率</span>
                  <span className="num text-[#F1F5F9]">
                    {fmtRatioPct(sentimentLatest?.broken_board_rate ?? breadth?.broken_board_rate, 1)}
                  </span>
                </div>
                <div className="flex items-center justify-between gap-1 whitespace-nowrap">
                  <span className="text-[#64748B]">晋级率</span>
                  <span className="num text-[#F1F5F9]">
                    {fmtRatioPct(sentimentLatest?.promotion_rate, 1)}
                  </span>
                </div>
                <div className="flex items-center justify-between gap-1 whitespace-nowrap">
                  <span className="text-[#64748B]">昨溢价</span>
                  <span
                    className={`num font-medium ${chgTextClass(
                      sentimentLatest?.yesterday_limit_up_premium_close_mean,
                    )}`}
                  >
                    {fmtRatioPct(sentimentLatest?.yesterday_limit_up_premium_close_mean, 2, true)}
                  </span>
                </div>
              </div>
            </div>

            {/* 30d Dual Axis Sentiment vs Board Height */}
            <div className="md:col-span-8 rounded border border-white/[0.06] bg-[#0C0F16] p-2">
              {sentimentHistory.length > 0 ? (
                <EChartBox option={sentimentDualOption} height={172} />
              ) : (
                <div className="flex h-[172px] items-center justify-center text-xs text-[#64748B]">
                  暂无 30 日情绪序列，可在「打板复盘」触发历史回填
                </div>
              )}
            </div>
          </div>

          {/* Timing Advice Strip */}
          <div className="rounded border border-white/[0.07] bg-[#0C0F16] px-3 py-2 flex flex-wrap items-center justify-between gap-2.5">
            <div className="flex items-center gap-2 min-w-0">
              <ShieldCheck className="h-4 w-4 shrink-0 text-[#3B82F6]" strokeWidth={1.5} />
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-xs">
                  <span className="font-medium text-[#F1F5F9]">情绪择时仓位建议</span>
                  {timingPlan?.risk_level && (
                    <span className="rounded bg-[#F59E0B]/15 px-1.5 py-0.2 text-[10px] font-medium text-[#F59E0B]">
                      风险：{formatRiskLevel(timingPlan.risk_level)}
                    </span>
                  )}
                </div>
                <p className="text-[11px] text-[#94A3B8] truncate">
                  {timingPlan?.advice || regimeStyle.hint}
                </p>
              </div>
            </div>
            <div className="flex items-center gap-3 shrink-0 text-xs">
              <div className="text-right">
                <div className="text-[10px] text-[#64748B]">建议总仓上限</div>
                <div className="num font-semibold text-[#F1F5F9]">
                  {timingPlan?.max_total_position_pct != null
                    ? `${fmtNum(timingPlan.max_total_position_pct, 0)}%`
                    : '--'}
                </div>
              </div>
              <div className="h-6 w-px bg-white/[0.07]" />
              <div className="text-right">
                <div className="text-[10px] text-[#64748B]">单票仓位上限</div>
                <div className="num font-semibold text-[#F1F5F9]">
                  {timingPlan?.max_single_position_pct != null
                    ? `${fmtNum(timingPlan.max_single_position_pct, 0)}%`
                    : '--'}
                </div>
              </div>
              <div className="h-6 w-px bg-white/[0.07]" />
              <div className="text-right">
                <div className="text-[10px] text-[#64748B]">允许新开仓</div>
                <div
                  className={`text-xs font-semibold ${
                    timingPlan?.allow_new_positions === false
                      ? 'text-[#F43F5E]'
                      : 'text-[#10B981]'
                  }`}
                >
                  {timingPlan?.allow_new_positions === undefined
                    ? '--'
                    : timingPlan.allow_new_positions
                      ? '允许'
                      : '禁开新仓'}
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* Right: Market Breadth 11-Bin Histogram + Northbound Flow */}
        <section className="terminal-panel p-3.5 xl:col-span-5 flex flex-col gap-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <TrendingUp className="h-4 w-4 text-[#F43F5E]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">全市场涨跌分布 & 北向资金</h2>
            </div>
            <span className="num text-[11px] text-[#94A3B8]">
              两市成交{' '}
              <b className="text-[#F1F5F9]">
                {breadth?.total_amount_yi != null ? `${fmtNum(breadth.total_amount_yi, 0)}亿` : '--'}
              </b>
            </span>
          </div>

          {/* Breadth KPI Strip */}
          <div className="space-y-1.5">
            <div className="flex h-2 w-full overflow-hidden rounded-sm bg-white/[0.05]">
              <div style={{ width: `${upPct}%` }} className="bg-[#F43F5E]" />
              <div style={{ width: `${flatPct}%` }} className="bg-[#64748B]" />
              <div style={{ width: `${downPct}%` }} className="bg-[#10B981]" />
            </div>
            <div className="grid grid-cols-5 gap-1.5 text-[11px]">
              <div className="rounded bg-[#0C0F16] border border-white/[0.05] px-2 py-1">
                <div className="text-[10px] text-[#64748B]">上涨</div>
                <div className="num font-semibold text-[#F43F5E]">{fmtInt(breadth?.up_count)}</div>
              </div>
              <div className="rounded bg-[#0C0F16] border border-white/[0.05] px-2 py-1">
                <div className="text-[10px] text-[#64748B]">下跌</div>
                <div className="num font-semibold text-[#10B981]">{fmtInt(breadth?.down_count)}</div>
              </div>
              <div className="rounded bg-[#0C0F16] border border-white/[0.05] px-2 py-1">
                <div className="text-[10px] text-[#64748B]">涨停</div>
                <div className="num font-semibold text-[#F59E0B]">{fmtInt(breadth?.limit_up_count)}</div>
              </div>
              <div className="rounded bg-[#0C0F16] border border-white/[0.05] px-2 py-1">
                <div className="text-[10px] text-[#64748B]">跌停</div>
                <div className="num font-semibold text-[#10B981]">{fmtInt(breadth?.limit_down_count)}</div>
              </div>
              <div className="rounded bg-[#0C0F16] border border-white/[0.05] px-2 py-1">
                <div className="text-[10px] text-[#64748B]">中位数</div>
                <div className={`num font-semibold ${chgTextClass(breadth?.median_pct_chg)}`}>
                  {fmtSignedPct(breadth?.median_pct_chg)}
                </div>
              </div>
            </div>
          </div>

          {/* 11-Bin Distribution Histogram */}
          <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-1.5">
            {(breadth?.distribution ?? []).length > 0 ? (
              <EChartBox option={breadthHistogramOption} height={122} />
            ) : (
              <div className="flex h-[122px] items-center justify-center text-xs text-[#64748B]">
                暂无涨跌分布直方图数据
              </div>
            )}
          </div>

          {/* Northbound Capital Flow */}
          <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-1.5">
            <div className="flex items-center justify-between px-1.5 pt-0.5 text-[11px]">
              <span className="font-medium text-[#94A3B8]">
                北向资金净流入（近 {recentCapitalFlow.length} 日 · 亿元）
              </span>
              {recentCapitalFlow.length > 0 && (
                <span className="num text-[10.5px] text-[#64748B]">
                  最新 {recentCapitalFlow[recentCapitalFlow.length - 1].trade_date}
                </span>
              )}
            </div>
            {recentCapitalFlow.length > 0 ? (
              <EChartBox option={capitalFlowOption} height={86} />
            ) : (
              <div className="flex h-[86px] items-center justify-center text-xs text-[#64748B]">
                暂无北向资金流向记录
              </div>
            )}
          </div>
        </section>
      </div>

      {/* Row 3: Hot Concepts Ribbon + High-Density Top 30 Stocks Table */}
      <section className="terminal-panel p-3.5 space-y-3">
        {/* Hot Concepts Filter Bar */}
        <div className="space-y-2">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Flame className="h-4 w-4 text-[#F59E0B]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">热门概念板块热度榜</h2>
              {selectedConcept && (
                <span className="rounded bg-[#3B82F6]/15 border border-[#3B82F6]/35 px-2 py-0.5 text-[11px] text-[#93C5FD]">
                  已选：{selectedConcept}
                  {!conceptFilterApplied && '（下方榜暂未附概念标签，展示全量）'}
                </span>
              )}
            </div>
            {selectedConcept && (
              <button
                type="button"
                onClick={() => setSelectedConcept(null)}
                className="text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
              >
                清除筛选
              </button>
            )}
          </div>

          <div className="flex flex-wrap gap-1.5">
            {hotConcepts.length > 0 ? (
              hotConcepts.slice(0, 12).map((c) => {
                const active = selectedConcept === c.name;
                return (
                  <button
                    key={c.name}
                    type="button"
                    onClick={() => setSelectedConcept((prev) => (prev === c.name ? null : c.name))}
                    className={`flex items-center gap-2 rounded border px-2.5 py-1 text-xs transition-colors cursor-pointer ${
                      active
                        ? 'border-[#3B82F6] bg-[#3B82F6]/18 text-[#F1F5F9]'
                        : 'border-white/[0.07] bg-[#0C0F16] text-[#F1F5F9] hover:border-white/[0.18]'
                    }`}
                  >
                    <span className="font-medium">{c.name}</span>
                    <span className={`num text-[11px] font-semibold ${chgTextClass(c.change_pct)}`}>
                      {fmtSignedPct(c.change_pct)}
                    </span>
                    {c.limit_up_count > 0 && (
                      <span className="num rounded bg-[#F59E0B]/15 px-1 text-[10px] text-[#F59E0B]">
                        {c.limit_up_count}涨停
                      </span>
                    )}
                    {c.leader && (
                      <span className="hidden md:inline text-[10.5px] text-[#64748B]">
                        领涨:{c.leader}
                      </span>
                    )}
                  </button>
                );
              })
            ) : (
              <span className="text-xs text-[#64748B]">暂无热门概念数据</span>
            )}
          </div>
        </div>

        {/* High-Density Hot Stocks Top30 Table */}
        <div className="space-y-1.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <h3 className="text-xs font-semibold text-[#F1F5F9]">
                热门个股 Top {filteredStocks.length}
              </h3>
              <span className="text-[11px] text-[#64748B]">
                点击任意行秒开右侧 360° 专业 K 线抽屉 · 支持键盘 ↑ / ↓ 切换
              </span>
            </div>
            <button
              type="button"
              onClick={() => overviewQuery.refetch()}
              className="inline-flex items-center gap-1 rounded border border-white/[0.08] bg-[#0C0F16] px-2 py-1 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
            >
              <RefreshCw
                className={`h-3 w-3 ${overviewQuery.isFetching ? 'animate-spin text-[#3B82F6]' : ''}`}
                strokeWidth={1.5}
              />
              刷新行情
            </button>
          </div>

          <div className="max-h-[420px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {rows.length === 0 ? (
              <div className="py-10 text-center text-xs text-[#64748B]">暂无热门个股数据</div>
            ) : (
              <table className="terminal-table">
                <thead>
                  {table.getHeaderGroups().map((hg) => (
                    <tr key={hg.id}>
                      {hg.headers.map((header) => {
                        const isNumeric = ['latest_price', 'change_pct', 'change_amount', 'cumulative_10d_pct'].includes(
                          header.column.id,
                        );
                        const sorted = header.column.getIsSorted();
                        return (
                          <th
                            key={header.id}
                            onClick={header.column.getToggleSortingHandler()}
                            className={`select-none cursor-pointer hover:text-[#F1F5F9] ${
                              isNumeric ? 'text-right' : 'text-left'
                            }`}
                          >
                            <span className="inline-flex items-center gap-1">
                              {flexRender(header.column.columnDef.header, header.getContext())}
                              {sorted === 'asc' ? (
                                <ArrowUp className="h-3 w-3 text-[#3B82F6]" />
                              ) : sorted === 'desc' ? (
                                <ArrowDown className="h-3 w-3 text-[#3B82F6]" />
                              ) : (
                                <ArrowUpDown className="h-2.5 w-2.5 opacity-40" />
                              )}
                            </span>
                          </th>
                        );
                      })}
                      <th className="text-right">操作</th>
                    </tr>
                  ))}
                </thead>
                <tbody>
                  {rows.map((row, idx) => {
                    const stock = row.original;
                    const selected =
                      drawerStock?.symbol === stock.symbol || focusedRowIdx === idx;
                    return (
                      <tr
                        key={row.id}
                        onClick={() => {
                          setFocusedRowIdx(idx);
                          openStockDrawer(stock.symbol, stock.name);
                        }}
                        className={`cursor-pointer ${selected ? 'row-selected' : ''}`}
                      >
                        {row.getVisibleCells().map((cell) => {
                          const isNumeric = [
                            'latest_price',
                            'change_pct',
                            'change_amount',
                            'cumulative_10d_pct',
                          ].includes(cell.column.id);
                          return (
                            <td
                              key={cell.id}
                              className={isNumeric ? 'text-right' : 'text-left'}
                            >
                              {flexRender(cell.column.columnDef.cell, cell.getContext())}
                            </td>
                          );
                        })}
                        <td className="text-right">
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              setFocusedRowIdx(idx);
                              openStockDrawer(stock.symbol, stock.name);
                            }}
                            className="rounded border border-white/[0.08] bg-[#171D2A] px-2 py-0.5 text-[11px] text-[#93C5FD] hover:border-[#3B82F6]/60 cursor-pointer"
                          >
                            360° K线
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </section>
    </div>
  );
}
