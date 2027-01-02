import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { EChartsOption } from 'echarts';
import {
  Briefcase,
  RefreshCw,
  Settings,
  ShoppingCart,
  TrendingUp,
  X,
} from 'lucide-react';
import { EChartBox } from '@/components/charts/EChartBox';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard, SkeletonTable } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import {
  chgTextClass,
  fmtInt,
  fmtMoney,
  fmtNum,
  fmtShortTime,
  fmtSignedMoney,
  fmtSignedPct,
  formatPriceSource,
  normalizeSymbol,
} from '@/lib/format';
import type {
  PaperPosition,
  PaperSettings,
  PaperSummary,
  PaperTrade,
  StockSearchResponse,
} from '@/lib/types';

type LedgerTab = 'positions' | 'history' | 'trades';

export function PaperWorkspace() {
  const { openStockDrawer, pushToast, marketSession } = useTerminal();
  const queryClient = useQueryClient();

  const [ledgerTab, setLedgerTab] = useState<LedgerTab>('positions');
  const [orderSymbol, setOrderSymbol] = useState('');
  const [orderName, setOrderName] = useState('');
  const [orderQty, setOrderQty] = useState(100);
  const [orderNote, setOrderNote] = useState('');
  const [confirmSellId, setConfirmSellId] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [feeForm, setFeeForm] = useState<PaperSettings>({
    commission_rate: 0.00025,
    min_commission: 5,
    stamp_tax_rate: 0.0005,
    slippage_rate: 0.001,
  });

  const pollMs = marketSession.isOpen ? 30_000 : 120_000;

  const summaryQuery = useQuery({
    queryKey: ['paper-summary'],
    queryFn: () => apiRequest<PaperSummary>('/api/paper/summary'),
    refetchInterval: pollMs,
    refetchIntervalInBackground: false,
    staleTime: 15_000,
  });

  const positionsQuery = useQuery({
    queryKey: ['paper-positions'],
    queryFn: () => apiRequest<{ positions: PaperPosition[]; price_source?: string }>('/api/paper/positions'),
    refetchInterval: pollMs,
    refetchIntervalInBackground: false,
    staleTime: 15_000,
  });

  const historyQuery = useQuery({
    queryKey: ['paper-history'],
    queryFn: () => apiRequest<{ positions: PaperPosition[] }>('/api/paper/history?limit=100'),
    staleTime: 30_000,
  });

  const tradesQuery = useQuery({
    queryKey: ['paper-trades'],
    queryFn: () => apiRequest<{ trades: PaperTrade[] }>('/api/paper/trades?limit=100'),
    staleTime: 30_000,
  });

  const settingsQuery = useQuery({
    queryKey: ['paper-settings'],
    queryFn: () => apiRequest<PaperSettings>('/api/paper/settings'),
    staleTime: 60_000,
  });

  useEffect(() => {
    if (settingsQuery.data) {
      setFeeForm(settingsQuery.data);
    } else if (summaryQuery.data?.settings) {
      setFeeForm(summaryQuery.data.settings);
    }
  }, [settingsQuery.data, summaryQuery.data?.settings]);

  // Quick lookup for order ticket symbol autocomplete
  const cleanOrderCode = normalizeSymbol(orderSymbol);
  const symbolLookupQuery = useQuery({
    queryKey: ['paper-symbol-lookup', cleanOrderCode],
    queryFn: () =>
      apiRequest<StockSearchResponse>(
        `/api/stocks/search?q=${encodeURIComponent(cleanOrderCode)}&limit=5`,
      ),
    enabled: cleanOrderCode.length >= 2 && cleanOrderCode.length <= 6,
    staleTime: 60_000,
    retry: false,
  });

  const invalidatePaperAll = () => {
    queryClient.invalidateQueries({ queryKey: ['paper-summary'] });
    queryClient.invalidateQueries({ queryKey: ['paper-positions'] });
    queryClient.invalidateQueries({ queryKey: ['paper-history'] });
    queryClient.invalidateQueries({ queryKey: ['paper-trades'] });
  };

  const buyMutation = useMutation({
    mutationFn: async () => {
      const sym = normalizeSymbol(orderSymbol);
      if (!/^\d{6}$/.test(sym)) throw new Error('请输入有效的 6 位股票代码');
      if (orderQty <= 0 || orderQty % 100 !== 0) {
        throw new Error('A 股买入数量必须为 100 股整数倍');
      }
      return apiRequest<{ success: boolean; realtime_price?: number; position?: PaperPosition }>(
        '/api/paper/buy',
        {
          method: 'POST',
          body: JSON.stringify({
            symbol: sym,
            name: orderName.trim() || sym,
            qty: orderQty,
            note: orderNote.trim(),
          }),
        },
      );
    },
    onSuccess: (res) => {
      pushToast(
        `模拟买入成功：${res.position?.name || orderSymbol} ${orderQty} 股 @ ${fmtNum(res.realtime_price, 2)}`,
        'success',
      );
      setOrderSymbol('');
      setOrderName('');
      setOrderNote('');
      invalidatePaperAll();
    },
    onError: (err: Error) => pushToast(`模拟买入失败：${err.message}`, 'error'),
  });

  const sellMutation = useMutation({
    mutationFn: (positionId: string) =>
      apiRequest<{ success: boolean; realtime_price?: number; position?: PaperPosition }>(
        '/api/paper/sell',
        {
          method: 'POST',
          body: JSON.stringify({ position_id: positionId }),
        },
      ),
    onSuccess: (res) => {
      setConfirmSellId(null);
      pushToast(
        `模拟平仓成功：${res.position?.name || ''} @ ${fmtNum(res.realtime_price, 2)} · 盈亏 ${fmtSignedMoney(res.position?.realized_pnl)}`,
        'success',
      );
      invalidatePaperAll();
    },
    onError: (err: Error) => {
      setConfirmSellId(null);
      pushToast(`模拟卖出失败：${err.message}`, 'error');
    },
  });

  const saveSettingsMutation = useMutation({
    mutationFn: () =>
      apiRequest<PaperSettings>('/api/paper/settings', {
        method: 'POST',
        body: JSON.stringify({
          commission_rate: Number(feeForm.commission_rate),
          min_commission: Number(feeForm.min_commission),
          stamp_tax_rate: Number(feeForm.stamp_tax_rate),
          slippage_rate: Number(feeForm.slippage_rate),
        }),
      }),
    onSuccess: () => {
      setSettingsOpen(false);
      pushToast('模拟盘交易费率已更新', 'success');
      queryClient.invalidateQueries({ queryKey: ['paper-settings'] });
      queryClient.invalidateQueries({ queryKey: ['paper-summary'] });
    },
    onError: (err: Error) => pushToast(`费率保存失败：${err.message}`, 'error'),
  });

  const summary = summaryQuery.data;
  const openPositions = positionsQuery.data?.positions ?? [];
  const closedPositions = historyQuery.data?.positions ?? [];
  const trades = tradesQuery.data?.trades ?? [];

  const initialCap = summary?.initial_capital ?? 1_000_000;
  const totalAsset = summary?.total_asset ?? initialCap;
  const marketValue = summary?.total_market_value ?? 0;
  const availableCash =
    summary?.available_cash ?? summary?.cash ?? Math.max(0, totalAsset - marketValue);
  const cashUtilPct =
    summary?.cash_utilization_pct ??
    (totalAsset > 0 ? Number(((marketValue / totalAsset) * 100).toFixed(1)) : 0);

  const hasEquityData = closedPositions.length > 0 || openPositions.length > 0;

  // Build cumulative equity & drawdown curve chronologically
  const equityCurveOption = useMemo<EChartsOption>(() => {
    if (!hasEquityData) {
      return {
        grid: { left: 56, right: 20, top: 24, bottom: 24 },
        xAxis: {
          type: 'category',
          data: ['期初', 'T+1', 'T+2', 'T+3', '当前'],
          axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
          axisLabel: { color: '#64748B', fontSize: 10, fontFamily: '"JetBrains Mono", monospace' },
        },
        yAxis: {
          type: 'value',
          min: -10000,
          max: 10000,
          splitNumber: 4,
          axisLabel: {
            color: '#64748B',
            fontSize: 10,
            fontFamily: '"JetBrains Mono", monospace',
            formatter: (v: number) => (v === 0 ? '¥0' : `${v > 0 ? '+' : ''}${(v / 1000).toFixed(0)}k`),
          },
          splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
        },
        series: [
          {
            name: '零轴基准',
            type: 'line',
            symbol: 'none',
            lineStyle: { width: 1.5, type: 'dashed', color: 'rgba(148,163,184,0.35)' },
            data: [0, 0, 0, 0, 0],
          },
        ],
      };
    }

    const chrono = [...closedPositions].sort((a, b) =>
      String(a.closed_at || '').localeCompare(String(b.closed_at || '')),
    );
    const labels: string[] = ['期初'];
    const equityVals: number[] = [0];
    const ddVals: number[] = [0];

    let cum = 0;
    let peak = 0;
    for (const p of chrono) {
      cum += p.realized_pnl ?? 0;
      if (cum > peak) peak = cum;
      const dd = cum - peak;
      labels.push(fmtShortTime(p.closed_at || p.opened_at).slice(0, 5));
      equityVals.push(Number(cum.toFixed(2)));
      ddVals.push(Number(dd.toFixed(2)));
    }
    const liveCum = cum + (summary?.total_float_pnl ?? 0);
    const livePeak = Math.max(peak, liveCum);
    labels.push('当前');
    equityVals.push(Number(liveCum.toFixed(2)));
    ddVals.push(Number((liveCum - livePeak).toFixed(2)));

    const latestPositive = (equityVals[equityVals.length - 1] ?? 0) >= 0;
    const lineColor = latestPositive ? '#F43F5E' : '#10B981';

    return {
      grid: { left: 56, right: 20, top: 24, bottom: 24 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#171D2A',
        borderColor: 'rgba(255,255,255,0.12)',
        textStyle: { color: '#F1F5F9', fontSize: 11 },
      },
      legend: {
        top: 0,
        right: 8,
        itemWidth: 10,
        itemHeight: 6,
        textStyle: { color: '#94A3B8', fontSize: 10 },
      },
      xAxis: {
        type: 'category',
        data: labels,
        axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
        axisLabel: { color: '#64748B', fontSize: 10, fontFamily: '"JetBrains Mono", monospace' },
      },
      yAxis: {
        type: 'value',
        axisLabel: {
          color: '#64748B',
          fontSize: 10,
          fontFamily: '"JetBrains Mono", monospace',
          formatter: (v: number) => (Math.abs(v) >= 10000 ? `${(v / 10000).toFixed(1)}万` : `${v}`),
        },
        splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
      },
      series: [
        {
          name: '累计盈亏(¥)',
          type: 'line',
          smooth: 0.2,
          symbolSize: 5,
          lineStyle: { width: 2, color: lineColor },
          itemStyle: { color: lineColor },
          areaStyle: {
            color: {
              type: 'linear',
              x: 0,
              y: 0,
              x2: 0,
              y2: 1,
              colorStops: [
                { offset: 0, color: latestPositive ? 'rgba(244,63,94,0.22)' : 'rgba(16,185,129,0.22)' },
                { offset: 1, color: 'rgba(9,11,16,0)' },
              ],
            },
          },
          data: equityVals,
        },
        {
          name: '动态回撤(¥)',
          type: 'bar',
          barMaxWidth: 10,
          itemStyle: { color: 'rgba(245,158,11,0.35)' },
          data: ddVals,
        },
      ],
    };
  }, [hasEquityData, closedPositions, summary?.total_float_pnl]);

  if (summaryQuery.isLoading && positionsQuery.isLoading) {
    return (
      <div className="space-y-3">
        <div className="grid grid-cols-2 md:grid-cols-5 gap-2.5">
          {Array.from({ length: 5 }).map((_, i) => (
            <SkeletonCard key={i} lines={2} />
          ))}
        </div>
        <SkeletonTable rows={6} />
      </div>
    );
  }

  return (
    <div className="space-y-3">
      {/* Row 1: Institutional Account KPI Strip */}
      {summaryQuery.isError ? (
        <ErrorBlock
          title="模拟盘账户概览加载失败"
          message={(summaryQuery.error as Error).message}
          onRetry={() => summaryQuery.refetch()}
          compact
        />
      ) : (
        <section className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 xl:grid-cols-9 gap-2">
          {[
            {
              label: '总资产',
              val: fmtMoney(totalAsset, 2),
              cls: totalAsset === initialCap ? 'text-[#F1F5F9]' : chgTextClass(totalAsset - initialCap),
            },
            {
              label: '可用现金',
              val: fmtMoney(availableCash, 2),
              cls: 'text-[#F1F5F9]',
            },
            {
              label: '仓位占比',
              val: `${fmtNum(cashUtilPct, 1)}%`,
              cls: cashUtilPct > 80 ? 'text-[#F59E0B]' : 'text-[#3B82F6]',
            },
            {
              label: '持仓市值',
              val: fmtMoney(marketValue, 2),
              cls: 'text-[#F1F5F9]',
            },
            {
              label: '浮动盈亏',
              val: (summary?.total_float_pnl ?? 0) === 0 ? fmtMoney(0, 2) : fmtSignedMoney(summary?.total_float_pnl, 2),
              cls: (summary?.total_float_pnl ?? 0) === 0 ? 'text-[#F1F5F9]' : chgTextClass(summary?.total_float_pnl),
            },
            {
              label: '已实现盈亏',
              val: (summary?.total_realized_pnl ?? 0) === 0 ? fmtMoney(0, 2) : fmtSignedMoney(summary?.total_realized_pnl, 2),
              cls: (summary?.total_realized_pnl ?? 0) === 0 ? 'text-[#F1F5F9]' : chgTextClass(summary?.total_realized_pnl),
            },
            {
              label: '最大回撤',
              val: fmtMoney(summary?.max_drawdown ?? 0, 2),
              cls: (summary?.max_drawdown ?? 0) > 0 ? 'text-[#F59E0B]' : 'text-[#F1F5F9]',
            },
            {
              label: `胜率 (${summary?.win_count ?? 0}/${summary?.lose_count ?? 0})`,
              val: (summary?.closed_count ?? 0) > 0 ? `${fmtNum(summary?.win_rate, 1)}%` : '--',
              cls: 'text-[#F1F5F9]',
            },
            {
              label: '累计交易费',
              val: fmtMoney(summary?.total_fee ?? 0, 2),
              cls: 'text-[#94A3B8]',
            },
          ].map((k) => (
            <div key={k.label} className="terminal-panel px-2.5 py-2">
              <div className="truncate text-[10.5px] text-[#64748B]">{k.label}</div>
              <div className={`num mt-0.5 text-[13px] font-bold ${k.cls}`}>{k.val}</div>
            </div>
          ))}
        </section>
      )}

      {/* Row 2: Equity Curve + Quick Order Ticket */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Equity & Drawdown ECharts */}
        <section className="terminal-panel p-3.5 xl:col-span-8 space-y-2">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <TrendingUp className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">累计盈亏净值 & 动态回撤</h2>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setSettingsOpen(true)}
                className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
              >
                <Settings className="h-3 w-3" /> 费率设置
              </button>
              <button
                type="button"
                onClick={invalidatePaperAll}
                className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
              >
                <RefreshCw
                  className={`h-3 w-3 ${summaryQuery.isFetching ? 'animate-spin text-[#3B82F6]' : ''}`}
                />
                刷新行情
              </button>
            </div>
          </div>
          <div className="relative rounded border border-white/[0.06] bg-[#0C0F16] p-1.5">
            <EChartBox option={equityCurveOption} height={225} />
            {!hasEquityData && (
              <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
                <div className="rounded-md border border-white/[0.08] bg-[#11151E]/90 px-4 py-2.5 text-center backdrop-blur-xs">
                  <div className="text-xs font-medium text-[#F1F5F9]">暂无成交与持仓记录</div>
                  <div className="mt-0.5 text-[11px] text-[#94A3B8]">
                    完成首笔模拟下单后，系统将实时绘制累计盈亏与动态回撤曲线
                  </div>
                </div>
              </div>
            )}
          </div>
        </section>

        {/* Quick Order Ticket */}
        <section className="terminal-panel p-3.5 xl:col-span-4 flex flex-col justify-between gap-2.5">
          <div className="space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <ShoppingCart className="h-4 w-4 text-[#F43F5E]" strokeWidth={1.5} />
                <h2 className="text-[13px] font-semibold text-[#F1F5F9]">快速模拟下单</h2>
              </div>
              <span
                className={`rounded px-1.5 py-0.5 text-[10.5px] font-medium ${
                  marketSession.isOpen
                    ? 'bg-[#10B981]/15 text-[#10B981]'
                    : 'bg-white/[0.06] text-[#94A3B8]'
                }`}
              >
                {marketSession.label} · T+1风控
              </span>
            </div>

            <div className="space-y-2">
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block text-[10.5px] text-[#64748B] mb-1">股票代码</label>
                  <input
                    type="text"
                    value={orderSymbol}
                    onChange={(e) => setOrderSymbol(e.target.value)}
                    placeholder="如 600519"
                    className="num w-full rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9] placeholder-[#64748B] focus:border-[#3B82F6] focus:outline-none"
                  />
                </div>
                <div>
                  <label className="block text-[10.5px] text-[#64748B] mb-1">股票名称（可选）</label>
                  <input
                    type="text"
                    value={orderName}
                    onChange={(e) => setOrderName(e.target.value)}
                    placeholder="自动填充"
                    className="w-full rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9] placeholder-[#64748B] focus:border-[#3B82F6] focus:outline-none"
                  />
                </div>
              </div>

              {/* Search autocomplete suggestions */}
              {(symbolLookupQuery.data?.items ?? []).length > 0 && !orderName && (
                <div className="flex flex-wrap gap-1">
                  {(symbolLookupQuery.data?.items ?? []).slice(0, 4).map((item) => (
                    <button
                      key={item.symbol}
                      type="button"
                      onClick={() => {
                        setOrderSymbol(item.symbol);
                        setOrderName(item.name);
                      }}
                      className="rounded border border-white/[0.08] bg-[#171D2A] px-2 py-0.5 text-[11px] text-[#F1F5F9] hover:border-[#3B82F6] cursor-pointer"
                    >
                      <span className="num text-[#94A3B8] mr-1">{item.symbol}</span>
                      {item.name}
                    </button>
                  ))}
                </div>
              )}

              <div>
                <div className="flex items-center justify-between mb-1">
                  <label className="text-[10.5px] text-[#64748B]">买入数量（100 股整数倍）</label>
                  <div className="flex gap-1">
                    {[100, 300, 500, 1000].map((q) => (
                      <button
                        key={q}
                        type="button"
                        onClick={() => setOrderQty(q)}
                        className={`num rounded px-1.5 py-0.2 text-[10px] cursor-pointer ${
                          orderQty === q
                            ? 'bg-[#3B82F6] text-white'
                            : 'bg-[#0C0F16] text-[#94A3B8] hover:text-[#F1F5F9]'
                        }`}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                </div>
                <input
                  type="number"
                  min={100}
                  step={100}
                  value={orderQty}
                  onChange={(e) => setOrderQty(Math.max(100, parseInt(e.target.value, 10) || 100))}
                  className="num w-full rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9]"
                />
              </div>

              <div>
                <label className="block text-[10.5px] text-[#64748B] mb-1">交易备注</label>
                <input
                  type="text"
                  value={orderNote}
                  onChange={(e) => setOrderNote(e.target.value)}
                  placeholder="如：首板回封 / 缩量低吸试错"
                  className="w-full rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9] placeholder-[#64748B]"
                />
              </div>
            </div>
          </div>

          <button
            type="button"
            disabled={buyMutation.isPending || !orderSymbol.trim()}
            onClick={() => buyMutation.mutate()}
            className="w-full rounded bg-[#F43F5E] py-2 text-xs font-semibold text-white hover:bg-[#E11D48] disabled:opacity-45 transition-colors cursor-pointer"
          >
            {buyMutation.isPending ? '下单校验中...' : '实时价模拟买入'}
          </button>
        </section>
      </div>

      {/* Row 3: Positions / Closed History / Trade Logs */}
      <section className="terminal-panel p-3.5 space-y-2.5">
        <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
          <div className="flex items-center gap-1">
            {(
              [
                ['positions', `当前持仓 (${openPositions.length})`],
                ['history', `已平仓记录 (${closedPositions.length})`],
                ['trades', `成交明细 (${trades.length})`],
              ] as Array<[LedgerTab, string]>
            ).map(([k, label]) => (
              <button
                key={k}
                type="button"
                onClick={() => setLedgerTab(k)}
                className={`rounded px-2.5 py-1 text-xs font-medium cursor-pointer ${
                  ledgerTab === k
                    ? 'bg-[#171D2A] text-[#F1F5F9] border border-white/[0.1]'
                    : 'text-[#64748B] hover:text-[#94A3B8]'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <span className="text-[11px] text-[#64748B] flex items-center gap-1">
            <Briefcase className="h-3 w-3" /> 行情源：{formatPriceSource(summary?.price_source)}
          </span>
        </div>

        {/* Open Positions Table */}
        {ledgerTab === 'positions' && (
          <div className="overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {openPositions.length === 0 ? (
              <div className="py-12 text-center text-xs text-[#64748B]">
                当前无持仓，可在右侧快速下单或由买入池一键模拟买入
              </div>
            ) : (
              <table className="terminal-table">
                <thead>
                  <tr>
                    <th className="text-left">标的</th>
                    <th className="text-right">股数</th>
                    <th className="text-right">成本价</th>
                    <th className="text-right">现价</th>
                    <th className="text-right">持仓市值</th>
                    <th className="text-right">浮动盈亏</th>
                    <th className="text-right">收益率</th>
                    <th className="text-left">开仓时间</th>
                    <th className="text-right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {openPositions.map((p) => (
                    <tr
                      key={p.id}
                      onClick={() => openStockDrawer(p.symbol, p.name)}
                      className="cursor-pointer"
                    >
                      <td>
                        <span className="text-xs font-medium text-[#F1F5F9] mr-1.5">{p.name}</span>
                        <span className="num text-[11px] text-[#64748B]">{p.symbol}</span>
                      </td>
                      <td className="num text-right text-xs text-[#F1F5F9]">{fmtInt(p.qty)}</td>
                      <td className="num text-right text-xs text-[#94A3B8]">{fmtNum(p.cost_price, 2)}</td>
                      <td className="num text-right text-xs text-[#F1F5F9]">{fmtNum(p.current_price, 2)}</td>
                      <td className="num text-right text-xs text-[#F1F5F9]">
                        {fmtMoney(p.current_price * p.qty, 0)}
                      </td>
                      <td className={`num text-right text-xs font-semibold ${chgTextClass(p.pnl)}`}>
                        {fmtSignedMoney(p.pnl, 2)}
                      </td>
                      <td className={`num text-right text-xs font-semibold ${chgTextClass(p.pnl_pct)}`}>
                        {fmtSignedPct(p.pnl_pct)}
                      </td>
                      <td className="num text-[11px] text-[#64748B]">{fmtShortTime(p.opened_at)}</td>
                      <td className="text-right" onClick={(e) => e.stopPropagation()}>
                        {confirmSellId === p.id ? (
                          <span className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              disabled={sellMutation.isPending}
                              onClick={() => sellMutation.mutate(p.id)}
                              className="rounded bg-[#10B981] px-2 py-0.5 text-[11px] font-medium text-[#090B10] cursor-pointer"
                            >
                              确认平仓
                            </button>
                            <button
                              type="button"
                              onClick={() => setConfirmSellId(null)}
                              className="rounded border border-white/[0.1] px-1.5 py-0.5 text-[11px] text-[#94A3B8] cursor-pointer"
                            >
                              取消
                            </button>
                          </span>
                        ) : (
                          <button
                            type="button"
                            onClick={() => setConfirmSellId(p.id)}
                            className="rounded border border-[#10B981]/40 bg-[#10B981]/12 px-2 py-0.5 text-[11px] font-medium text-[#10B981] hover:bg-[#10B981]/22 cursor-pointer"
                          >
                            平仓卖出
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}

        {/* Closed Positions Table */}
        {ledgerTab === 'history' && (
          <div className="max-h-[380px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {closedPositions.length === 0 ? (
              <div className="py-12 text-center text-xs text-[#64748B]">暂无已平仓历史</div>
            ) : (
              <table className="terminal-table">
                <thead>
                  <tr>
                    <th className="text-left">标的</th>
                    <th className="text-right">股数</th>
                    <th className="text-right">买入成本</th>
                    <th className="text-right">平仓价</th>
                    <th className="text-right">已实现盈亏</th>
                    <th className="text-right">收益率</th>
                    <th className="text-left">开仓</th>
                    <th className="text-left">平仓</th>
                  </tr>
                </thead>
                <tbody>
                  {closedPositions.map((p) => (
                    <tr
                      key={p.id}
                      onClick={() => openStockDrawer(p.symbol, p.name)}
                      className="cursor-pointer"
                    >
                      <td>
                        <span className="text-xs font-medium text-[#F1F5F9] mr-1.5">{p.name}</span>
                        <span className="num text-[11px] text-[#64748B]">{p.symbol}</span>
                      </td>
                      <td className="num text-right text-xs text-[#94A3B8]">{fmtInt(p.qty)}</td>
                      <td className="num text-right text-xs text-[#94A3B8]">{fmtNum(p.cost_price, 2)}</td>
                      <td className="num text-right text-xs text-[#F1F5F9]">{fmtNum(p.close_price, 2)}</td>
                      <td className={`num text-right text-xs font-semibold ${chgTextClass(p.realized_pnl)}`}>
                        {fmtSignedMoney(p.realized_pnl, 2)}
                      </td>
                      <td className={`num text-right text-xs font-medium ${chgTextClass(p.realized_pnl_pct)}`}>
                        {fmtSignedPct(p.realized_pnl_pct)}
                      </td>
                      <td className="num text-[11px] text-[#64748B]">{fmtShortTime(p.opened_at)}</td>
                      <td className="num text-[11px] text-[#64748B]">{fmtShortTime(p.closed_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}

        {/* Trade Execution Logs */}
        {ledgerTab === 'trades' && (
          <div className="max-h-[380px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {trades.length === 0 ? (
              <div className="py-12 text-center text-xs text-[#64748B]">暂无成交明细</div>
            ) : (
              <table className="terminal-table">
                <thead>
                  <tr>
                    <th className="text-left">成交时间</th>
                    <th className="text-left">标的</th>
                    <th className="text-left">方向</th>
                    <th className="text-right">数量</th>
                    <th className="text-right">成交价</th>
                    <th className="text-right">交易费用</th>
                    <th className="text-left">备注</th>
                  </tr>
                </thead>
                <tbody>
                  {trades.map((t) => (
                    <tr
                      key={t.id}
                      onClick={() => openStockDrawer(t.symbol, t.name)}
                      className="cursor-pointer"
                    >
                      <td className="num text-[11px] text-[#94A3B8]">
                        {(t.created_at || '').replace('T', ' ').slice(0, 19)}
                      </td>
                      <td>
                        <span className="text-xs font-medium text-[#F1F5F9] mr-1.5">{t.name}</span>
                        <span className="num text-[11px] text-[#64748B]">{t.symbol}</span>
                      </td>
                      <td>
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10.5px] font-medium ${
                            t.action === 'buy'
                              ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                              : 'bg-[#10B981]/15 text-[#10B981]'
                          }`}
                        >
                          {t.action === 'buy' ? '买入' : '卖出'}
                        </span>
                      </td>
                      <td className="num text-right text-xs text-[#F1F5F9]">{fmtInt(t.qty)}</td>
                      <td className="num text-right text-xs text-[#F1F5F9]">{fmtNum(t.price, 3)}</td>
                      <td className="num text-right text-xs text-[#94A3B8]">{fmtMoney(t.fee, 2)}</td>
                      <td className="text-[11px] text-[#64748B] max-w-[160px] truncate">{t.note || '--'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}
      </section>

      {/* Fee Settings Modal */}
      {settingsOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="模拟盘费率设置"
          onClick={() => setSettingsOpen(false)}
          className="fixed inset-0 z-[75] flex items-center justify-center bg-black/70 px-4"
        >
          <div
            onClick={(e) => e.stopPropagation()}
            className="w-full max-w-[380px] rounded-lg border border-white/[0.12] bg-[#11151E] shadow-2xl"
          >
            <div className="flex items-center justify-between border-b border-white/[0.07] px-4 py-3">
              <h3 className="text-xs font-semibold text-[#F1F5F9]">模拟交易费率与滑点设置</h3>
              <button
                type="button"
                onClick={() => setSettingsOpen(false)}
                className="text-[#64748B] hover:text-[#F1F5F9] cursor-pointer"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="p-4 space-y-3 text-xs">
              {[
                { key: 'commission_rate' as const, label: '佣金费率（默认万2.5 = 0.00025）', step: 0.00005 },
                { key: 'min_commission' as const, label: '最低佣金（元）', step: 1 },
                { key: 'stamp_tax_rate' as const, label: '印花税（卖出单向，默认 0.0005）', step: 0.0001 },
                { key: 'slippage_rate' as const, label: '模拟滑点比例（默认 0.001）', step: 0.0005 },
              ].map((f) => (
                <div key={f.key}>
                  <label className="block text-[11px] text-[#94A3B8] mb-1">{f.label}</label>
                  <input
                    type="number"
                    step={f.step}
                    value={feeForm[f.key]}
                    onChange={(e) =>
                      setFeeForm((prev) => ({
                        ...prev,
                        [f.key]: parseFloat(e.target.value) || 0,
                      }))
                    }
                    className="num w-full rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9]"
                  />
                </div>
              ))}
              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setSettingsOpen(false)}
                  className="rounded border border-white/[0.1] px-3 py-1.5 text-xs text-[#94A3B8] cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={saveSettingsMutation.isPending}
                  onClick={() => saveSettingsMutation.mutate()}
                  className="rounded bg-[#3B82F6] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] cursor-pointer"
                >
                  保存费率
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
