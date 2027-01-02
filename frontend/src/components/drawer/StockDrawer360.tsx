import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { EChartsOption } from 'echarts';
import {
  ExternalLink,
  Flame,
  PlusCircle,
  ShoppingCart,
  TrendingUp,
  X,
} from 'lucide-react';
import { EChartBox } from '@/components/charts/EChartBox';
import { KlineChart } from '@/components/charts/KlineChart';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonBar, SkeletonCard } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import {
  chgBgClass,
  chgTextClass,
  fmtAmount,
  fmtNum,
  fmtRatioPct,
  fmtSignedAmount,
  fmtSignedPct,
  formatPriceSource,
  safeUrl,
} from '@/lib/format';
import type {
  StockKlineBar,
  StockOrderbookResponse,
  StockProfileResponse,
} from '@/lib/types';

type SubChartMode = 'macd' | 'rsi' | 'boll' | 'moneyflow';
type InfoTab = 'valuation' | 'moneyflow' | 'lhb' | 'limit';

function computeClientIndicators(bars: StockKlineBar[]) {
  const closes = bars.map((b) => b.close);
  const dates = bars.map((b) => b.date.slice(0, 10));

  const ema = (arr: number[], period: number) => {
    const k = 2 / (period + 1);
    const out: number[] = [];
    arr.forEach((v, i) => {
      out.push(i === 0 ? v : v * k + out[i - 1] * (1 - k));
    });
    return out;
  };

  const ema12 = ema(closes, 12);
  const ema26 = ema(closes, 26);
  const dif = ema12.map((v, i) => Number((v - ema26[i]).toFixed(3)));
  const dea = ema(dif, 9).map((v) => Number(v.toFixed(3)));
  const hist = dif.map((v, i) => Number(((v - dea[i]) * 2).toFixed(3)));

  const rsiCalc = (period: number): Array<number | null> => {
    const out: Array<number | null> = [];
    let avgGain = 0;
    let avgLoss = 0;
    for (let i = 0; i < closes.length; i++) {
      if (i === 0) {
        out.push(null);
        continue;
      }
      const diff = closes[i] - closes[i - 1];
      const gain = diff > 0 ? diff : 0;
      const loss = diff < 0 ? -diff : 0;
      if (i <= period) {
        avgGain += gain / period;
        avgLoss += loss / period;
        out.push(i === period ? Number((100 - 100 / (1 + (avgLoss === 0 ? 100 : avgGain / avgLoss))).toFixed(2)) : null);
      } else {
        avgGain = (avgGain * (period - 1) + gain) / period;
        avgLoss = (avgLoss * (period - 1) + loss) / period;
        const rs = avgLoss === 0 ? 100 : avgGain / avgLoss;
        out.push(Number((100 - 100 / (1 + rs)).toFixed(2)));
      }
    }
    return out;
  };

  const bollMid: Array<number | null> = [];
  const bollUpper: Array<number | null> = [];
  const bollLower: Array<number | null> = [];
  for (let i = 0; i < closes.length; i++) {
    if (i < 19) {
      bollMid.push(null);
      bollUpper.push(null);
      bollLower.push(null);
    } else {
      const slice = closes.slice(i - 19, i + 1);
      const mean = slice.reduce((a, b) => a + b, 0) / 20;
      const std = Math.sqrt(slice.reduce((a, b) => a + (b - mean) ** 2, 0) / 20);
      bollMid.push(Number(mean.toFixed(2)));
      bollUpper.push(Number((mean + 2 * std).toFixed(2)));
      bollLower.push(Number((mean - 2 * std).toFixed(2)));
    }
  }

  return {
    dates,
    macd: { dif, dea, hist },
    rsi: { rsi6: rsiCalc(6), rsi12: rsiCalc(12), rsi24: rsiCalc(24) },
    boll: { upper: bollUpper, mid: bollMid, lower: bollLower },
  };
}

async function fetchStockProfileWithFallback(
  symbol: string,
  days: number,
  fallbackName?: string,
): Promise<StockProfileResponse> {
  try {
    return await apiRequest<StockProfileResponse>(
      `/api/stock/${encodeURIComponent(symbol)}/profile?days=${days}`,
    );
  } catch {
    // Graceful fallback to /api/kline/{symbol} if Phase 2B /profile isn't mounted yet
    const klineRes = await apiRequest<{
      symbol: string;
      items: StockKlineBar[];
    }>(`/api/kline/${encodeURIComponent(symbol)}?days=${Math.min(days, 120)}`);
    const items = klineRes.items ?? [];
    const last = items[items.length - 1];
    const prev = items[items.length - 2];
    const pct = last && prev && prev.close > 0 ? ((last.close - prev.close) / prev.close) * 100 : null;
    return {
      symbol,
      name: fallbackName || symbol,
      latest: last
        ? {
            date: last.date,
            open: last.open,
            high: last.high,
            low: last.low,
            close: last.close,
            prev_close: prev?.close ?? null,
            change: prev ? last.close - prev.close : null,
            pct_chg: pct,
            volume: last.volume,
            amount: last.amount ?? null,
            amount_yi: last.amount ? last.amount / 1e8 : null,
          }
        : null,
      kline: items,
    };
  }
}

export function StockDrawer360() {
  const { drawerStock, closeStockDrawer, pushToast, marketSession } = useTerminal();
  const queryClient = useQueryClient();
  const [days, setDays] = useState<60 | 120 | 240>(120);
  const [subChart, setSubChart] = useState<SubChartMode>('macd');
  const [infoTab, setInfoTab] = useState<InfoTab>('valuation');
  const [buyPopoverOpen, setBuyPopoverOpen] = useState(false);
  const [buyQty, setBuyQty] = useState(100);

  const symbol = drawerStock?.symbol ?? '';

  useEffect(() => {
    setBuyPopoverOpen(false);
    setBuyQty(100);
  }, [symbol]);

  const profileQuery = useQuery({
    queryKey: ['stock-profile', symbol, days],
    queryFn: () => fetchStockProfileWithFallback(symbol, days, drawerStock?.name),
    enabled: Boolean(symbol),
    staleTime: 30_000,
    retry: 1,
  });

  const orderbookQuery = useQuery({
    queryKey: ['stock-orderbook', symbol],
    queryFn: () =>
      apiRequest<StockOrderbookResponse>(`/api/stock/${encodeURIComponent(symbol)}/orderbook`),
    enabled: Boolean(symbol),
    staleTime: marketSession.isOpen ? 4_000 : 30_000,
    refetchInterval: marketSession.isOpen ? 5_000 : 60_000,
    retry: 1,
  });

  const enrollMutation = useMutation({
    mutationFn: async () => {
      const name = profileQuery.data?.name || drawerStock?.name || symbol;
      const res = await apiRequest<{ success: boolean; pool?: string; message?: string }>(
        '/api/pool/enroll',
        {
          method: 'POST',
          body: JSON.stringify({ symbol, name, source: 'manual', target_pool: 'focus' }),
        },
      );
      return res;
    },
    onSuccess: (res) => {
      pushToast(res.message || `${symbol} 已加入重点关注池`, 'success');
      queryClient.invalidateQueries({ queryKey: ['funnel'] });
      queryClient.invalidateQueries({ queryKey: ['dashboard-overview'] });
    },
    onError: (err: Error) => {
      pushToast(`加入重点池失败：${err.message}`, 'error');
    },
  });

  const paperBuyMutation = useMutation({
    mutationFn: async (qty: number) => {
      const name = profileQuery.data?.name || drawerStock?.name || symbol;
      return apiRequest<{ success: boolean; realtime_price?: number; message?: string }>(
        '/api/paper/buy',
        {
          method: 'POST',
          body: JSON.stringify({ symbol, name, qty }),
        },
      );
    },
    onSuccess: (res) => {
      setBuyPopoverOpen(false);
      pushToast(
        `模拟买入 ${symbol} ${buyQty} 股 @ ${fmtNum(res.realtime_price, 2)}`,
        'success',
      );
      queryClient.invalidateQueries({ queryKey: ['paper-summary'] });
      queryClient.invalidateQueries({ queryKey: ['paper-positions'] });
      queryClient.invalidateQueries({ queryKey: ['paper-trades'] });
    },
    onError: (err: Error) => {
      pushToast(`模拟买入失败：${err.message}`, 'error');
    },
  });

  const profile = profileQuery.data;
  const ob = orderbookQuery.data;
  const kline = profile?.kline ?? [];

  const subChartOption = useMemo<EChartsOption>(() => {
    const baseGrid = { left: 52, right: 14, top: 34, bottom: 22 };
    const axisStyle = {
      axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
      axisLabel: { color: '#64748B', fontSize: 10, fontFamily: '"JetBrains Mono", monospace' },
      splitLine: { lineStyle: { color: 'rgba(255,255,255,0.04)' } },
    };

    if (subChart === 'moneyflow') {
      const items = profile?.moneyflow?.items ?? [];
      const dates = items.map((d) => d.trade_date.slice(5));
      const vals = items.map((d) => {
        if (d.main_net_inflow_wan !== null && d.main_net_inflow_wan !== undefined) {
          return Number(d.main_net_inflow_wan.toFixed(1));
        }
        if (d.main_net_inflow !== null && d.main_net_inflow !== undefined) {
          return Number((d.main_net_inflow / 1e4).toFixed(1));
        }
        return 0;
      });
      return {
        grid: baseGrid,
        tooltip: {
          trigger: 'axis',
          backgroundColor: '#171D2A',
          borderColor: 'rgba(255,255,255,0.12)',
          textStyle: { color: '#F1F5F9', fontSize: 11 },
        },
        xAxis: { type: 'category', data: dates, ...axisStyle },
        yAxis: { type: 'value', name: '万元', nameTextStyle: { color: '#64748B', fontSize: 10 }, ...axisStyle },
        series: [
          {
            name: '主力净流入(万)',
            type: 'bar',
            data: vals.map((v) => ({
              value: v,
              itemStyle: { color: v >= 0 ? '#F43F5E' : '#10B981' },
            })),
            barMaxWidth: 14,
          },
        ],
      };
    }

    const fallbackInd = computeClientIndicators(kline);
    const dates = (profile?.indicators?.dates ?? fallbackInd.dates).map((d) => d.slice(5));

    if (subChart === 'macd') {
      const macd = profile?.indicators?.macd ?? fallbackInd.macd;
      return {
        grid: baseGrid,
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
        xAxis: { type: 'category', data: dates, ...axisStyle },
        yAxis: { type: 'value', ...axisStyle },
        series: [
          {
            name: 'MACD柱',
            type: 'bar',
            barMaxWidth: 6,
            data: macd.hist.map((v) => ({
              value: v ?? 0,
              itemStyle: { color: (v ?? 0) >= 0 ? 'rgba(244,63,94,0.65)' : 'rgba(16,185,129,0.65)' },
            })),
          },
          { name: 'DIF', type: 'line', showSymbol: false, lineStyle: { width: 1.3, color: '#F59E0B' }, data: macd.dif },
          { name: 'DEA', type: 'line', showSymbol: false, lineStyle: { width: 1.3, color: '#38BDF8' }, data: macd.dea },
        ],
      };
    }

    if (subChart === 'rsi') {
      const rsi = profile?.indicators?.rsi ?? fallbackInd.rsi;
      return {
        grid: baseGrid,
        tooltip: {
          trigger: 'axis',
          backgroundColor: '#171D2A',
          borderColor: 'rgba(255,255,255,0.12)',
          textStyle: { color: '#F1F5F9', fontSize: 11 },
        },
        legend: { top: 0, right: 8, itemWidth: 10, itemHeight: 6, textStyle: { color: '#94A3B8', fontSize: 10 } },
        xAxis: { type: 'category', data: dates, ...axisStyle },
        yAxis: { type: 'value', min: 0, max: 100, ...axisStyle },
        series: [
          { name: 'RSI6', type: 'line', showSymbol: false, lineStyle: { width: 1.3, color: '#F59E0B' }, data: rsi.rsi6 },
          { name: 'RSI12', type: 'line', showSymbol: false, lineStyle: { width: 1.3, color: '#38BDF8' }, data: rsi.rsi12 },
          { name: 'RSI24', type: 'line', showSymbol: false, lineStyle: { width: 1.3, color: '#A78BFA' }, data: rsi.rsi24 },
        ],
      };
    }

    // BOLL
    const boll = profile?.indicators?.boll ?? fallbackInd.boll;
    const closes = kline.map((b) => b.close);
    return {
      grid: baseGrid,
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#171D2A',
        borderColor: 'rgba(255,255,255,0.12)',
        textStyle: { color: '#F1F5F9', fontSize: 11 },
      },
      legend: { top: 0, right: 8, itemWidth: 10, itemHeight: 6, textStyle: { color: '#94A3B8', fontSize: 10 } },
      xAxis: { type: 'category', data: dates, ...axisStyle },
      yAxis: { type: 'value', scale: true, ...axisStyle },
      series: [
        { name: '上轨', type: 'line', showSymbol: false, lineStyle: { width: 1, type: 'dashed', color: '#F43F5E' }, data: boll.upper },
        { name: '中轨', type: 'line', showSymbol: false, lineStyle: { width: 1.2, color: '#F59E0B' }, data: boll.mid },
        { name: '下轨', type: 'line', showSymbol: false, lineStyle: { width: 1, type: 'dashed', color: '#10B981' }, data: boll.lower },
        { name: '收盘', type: 'line', showSymbol: false, lineStyle: { width: 1.5, color: '#3B82F6' }, data: closes },
      ],
    };
  }, [subChart, profile, kline]);

  if (!drawerStock) return null;

  const latest = profile?.latest;
  const val = profile?.valuation;
  const mfLatest = profile?.moneyflow?.latest;
  const mfItems = profile?.moneyflow?.items ?? [];
  const lhbRecords = profile?.dragon_tiger?.records ?? [];
  const lhbSeats = profile?.dragon_tiger?.seats ?? [];
  const limitStats = profile?.limit_history?.stats;
  const limitItems = profile?.limit_history?.items ?? [];
  const concepts = (profile?.concepts ?? []).map((c) => (typeof c === 'string' ? c : c.name));
  const notices = profile?.notices ?? [];

  return (
    <div
      onClick={closeStockDrawer}
      className="fixed inset-0 z-[60] flex justify-end bg-black/55 backdrop-blur-[2px]"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`个股 360° 档案 ${symbol}`}
        onClick={(e) => e.stopPropagation()}
        className="flex h-full w-full max-w-[780px] flex-col border-l border-white/[0.12] bg-[#11151E] shadow-2xl shadow-black/80"
      >
      {/* Top Header */}
      <div className="flex items-start justify-between gap-3 border-b border-white/[0.07] bg-[#0C0F16] px-4 py-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[16px] font-semibold tracking-tight text-[#F1F5F9]">
              {profile?.name || drawerStock.name || symbol}
            </h2>
            <span className="num rounded border border-white/[0.1] bg-[#171D2A] px-1.5 py-0.5 text-xs text-[#94A3B8]">
              {symbol}
            </span>
            {latest?.close !== undefined && latest?.close !== null && (
              <div className="flex items-baseline gap-2 pl-1">
                <span className={`num text-[17px] font-bold ${chgTextClass(latest.pct_chg)}`}>
                  {fmtNum(latest.close, 2)}
                </span>
                <span
                  className={`num rounded px-1.5 py-0.5 text-[11px] font-medium ${chgBgClass(
                    latest.pct_chg,
                  )}`}
                >
                  {fmtSignedPct(latest.pct_chg)}
                </span>
                {latest.amount_yi !== undefined && latest.amount_yi !== null && (
                  <span className="num text-[11px] text-[#94A3B8]">
                    额 {fmtNum(latest.amount_yi, 2)}亿
                  </span>
                )}
              </div>
            )}
          </div>
          {concepts.length > 0 && (
            <div className="flex flex-wrap items-center gap-1">
              {concepts.slice(0, 6).map((c) => (
                <span
                  key={c}
                  className="rounded bg-[#171D2A] border border-white/[0.06] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8]"
                >
                  {c}
                </span>
              ))}
            </div>
          )}
        </div>

        {/* Action Buttons */}
        <div className="flex items-center gap-1.5 shrink-0 relative">
          <button
            type="button"
            disabled={enrollMutation.isPending}
            onClick={() => enrollMutation.mutate()}
            className="inline-flex items-center gap-1 rounded border border-[#3B82F6]/40 bg-[#3B82F6]/15 px-2.5 py-1.5 text-xs font-medium text-[#93C5FD] hover:bg-[#3B82F6]/25 disabled:opacity-50 cursor-pointer"
          >
            <PlusCircle className="h-3.5 w-3.5" strokeWidth={1.5} />
            加入重点池
          </button>

          <button
            type="button"
            onClick={() => setBuyPopoverOpen((v) => !v)}
            className="inline-flex items-center gap-1 rounded border border-[#F43F5E]/40 bg-[#F43F5E]/15 px-2.5 py-1.5 text-xs font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 cursor-pointer"
          >
            <ShoppingCart className="h-3.5 w-3.5" strokeWidth={1.5} />
            模拟买入
          </button>

          <button
            type="button"
            onClick={closeStockDrawer}
            aria-label="关闭抽屉"
            className="ml-1 flex h-7 w-7 items-center justify-center rounded border border-white/[0.08] bg-[#171D2A] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
          >
            <X className="h-4 w-4" strokeWidth={1.5} />
          </button>

          {/* Inline Paper Buy Popover */}
          {buyPopoverOpen && (
            <div className="absolute right-0 top-10 z-20 w-[260px] rounded-md border border-white/[0.14] bg-[#171D2A] p-3 shadow-xl shadow-black/70">
              <div className="text-xs font-medium text-[#F1F5F9] mb-1">
                快速模拟买入 · {symbol}
              </div>
              <div className="text-[11px] text-[#94A3B8] mb-2">
                {marketSession.isOpen
                  ? '盘中实时价成交（100 股整数倍）'
                  : `当前${marketSession.label}，下单由后端风控校验`}
              </div>
              <div className="flex items-center gap-2 mb-2.5">
                <input
                  type="number"
                  min={100}
                  step={100}
                  value={buyQty}
                  onChange={(e) => setBuyQty(Math.max(100, parseInt(e.target.value, 10) || 100))}
                  className="num flex-1 rounded border border-white/[0.12] bg-[#0C0F16] px-2 py-1 text-xs text-[#F1F5F9]"
                />
                <span className="text-[11px] text-[#94A3B8]">股</span>
              </div>
              <div className="flex justify-end gap-1.5">
                <button
                  type="button"
                  onClick={() => setBuyPopoverOpen(false)}
                  className="rounded border border-white/[0.08] px-2 py-1 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={paperBuyMutation.isPending}
                  onClick={() => paperBuyMutation.mutate(buyQty)}
                  className="rounded bg-[#F43F5E] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-[#E11D48] disabled:opacity-50 cursor-pointer"
                >
                  {paperBuyMutation.isPending ? '提交中...' : '确认买入'}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Scrollable Body */}
      <div className="flex-1 overflow-y-auto p-4 space-y-3">
        {profileQuery.isLoading ? (
          <div className="space-y-3">
            <SkeletonBar className="h-[310px] w-full" />
            <SkeletonBar className="h-[145px] w-full" />
            <SkeletonCard lines={4} />
          </div>
        ) : profileQuery.isError ? (
          <ErrorBlock
            title={`无法加载 ${symbol} 个股档案`}
            message={(profileQuery.error as Error).message}
            onRetry={() => profileQuery.refetch()}
          />
        ) : (
          <>
            {/* Compact Live Orderbook & Big-Money Strip */}
            {(ob || orderbookQuery.isLoading) && (
              <div className="rounded border border-white/[0.07] bg-[#0C0F16] px-2.5 py-2">
                {ob ? (
                  <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5 text-[11px]">
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">买一封单</span>
                        <b className="num font-semibold text-[#F59E0B]">
                          {ob.bid1_seal_yi != null && ob.bid1_seal_yi > 0
                            ? `${fmtNum(ob.bid1_seal_yi, 2)}亿`
                            : '--'}
                        </b>
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">主力净额</span>
                        <b className={`num font-semibold ${chgTextClass(ob.main_net_wan)}`}>
                          {ob.main_net_wan != null
                            ? `${ob.main_net_wan > 0 ? '+' : ''}${fmtNum(ob.main_net_wan, 0)}万`
                            : '--'}
                        </b>
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">超大单</span>
                        <b className={`num font-medium ${chgTextClass(ob.super_large_net_wan)}`}>
                          {ob.super_large_net_wan != null
                            ? `${ob.super_large_net_wan > 0 ? '+' : ''}${fmtNum(ob.super_large_net_wan, 0)}万`
                            : '--'}
                        </b>
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">大单</span>
                        <b className={`num font-medium ${chgTextClass(ob.large_net_wan)}`}>
                          {ob.large_net_wan != null
                            ? `${ob.large_net_wan > 0 ? '+' : ''}${fmtNum(ob.large_net_wan, 0)}万`
                            : '--'}
                        </b>
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">委比</span>
                        <b className={`num font-medium ${chgTextClass(ob.weibi)}`}>
                          {ob.weibi != null ? `${ob.weibi > 0 ? '+' : ''}${fmtNum(ob.weibi, 1)}%` : '--'}
                        </b>
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <span className="text-[#64748B]">距涨停</span>
                        <b
                          className={`num font-medium ${
                            ob.dist_to_limit_pct != null && ob.dist_to_limit_pct <= 0.1
                              ? 'text-[#F43F5E]'
                              : 'text-[#F1F5F9]'
                          }`}
                        >
                          {ob.dist_to_limit_pct != null
                            ? ob.dist_to_limit_pct <= 0.01
                              ? '已封板'
                              : `${fmtNum(ob.dist_to_limit_pct, 2)}%`
                            : '--'}
                        </b>
                      </span>
                    </div>
                    <span className="rounded bg-white/[0.05] px-1.5 py-0.5 text-[10px] text-[#64748B]">
                      {formatPriceSource(ob.source)}
                    </span>
                  </div>
                ) : (
                  <div className="flex items-center gap-2 text-[11px] text-[#64748B]">
                    <span>正在获取实时盘口与超大单流向...</span>
                  </div>
                )}
              </div>
            )}

            {/* Range Selector + Main TradingView K-line */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-1.5 text-xs font-medium text-[#94A3B8]">
                  <TrendingUp className="h-3.5 w-3.5 text-[#3B82F6]" strokeWidth={1.5} />
                  <span>日 K 线 & 成交量（TradingView Lightweight Charts）</span>
                </div>
                <div className="flex items-center gap-1 rounded border border-white/[0.07] bg-[#0C0F16] p-0.5">
                  {([60, 120, 240] as const).map((d) => (
                    <button
                      key={d}
                      type="button"
                      onClick={() => setDays(d)}
                      className={`num rounded px-2 py-0.5 text-[11px] cursor-pointer ${
                        days === d
                          ? 'bg-[#3B82F6] text-white font-medium'
                          : 'text-[#94A3B8] hover:text-[#F1F5F9]'
                      }`}
                    >
                      {d}日
                    </button>
                  ))}
                </div>
              </div>
              <KlineChart bars={kline} height={295} />
            </div>

            {/* Sub-Chart Switcher (MACD / RSI / BOLL / Main Money Flow) */}
            <div className="rounded border border-white/[0.07] bg-[#0C0F16] p-2.5">
              <div className="flex items-center justify-between mb-1.5">
                <div className="flex items-center gap-1">
                  {(
                    [
                      ['macd', 'MACD'],
                      ['rsi', 'RSI'],
                      ['boll', 'BOLL'],
                      ['moneyflow', '主力资金流'],
                    ] as Array<[SubChartMode, string]>
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setSubChart(key)}
                      className={`rounded px-2 py-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
                        subChart === key
                          ? 'bg-[#171D2A] text-[#F1F5F9] border border-white/[0.12]'
                          : 'text-[#64748B] hover:text-[#94A3B8]'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <span className="text-[10.5px] text-[#64748B]">
                  {subChart === 'moneyflow'
                    ? `近 ${mfItems.length} 个交易日主力净流入（万元）`
                    : `${kline.length} 根日线技术副图`}
                </span>
              </div>
              {subChart === 'moneyflow' && mfItems.length === 0 ? (
                <div className="flex h-[135px] items-center justify-center text-xs text-[#64748B]">
                  暂无该标的主力资金流数据
                </div>
              ) : (
                <EChartBox option={subChartOption} height={135} />
              )}
            </div>

            {/* Bottom 4-Tab Info Panel */}
            <div className="rounded border border-white/[0.07] bg-[#0C0F16] overflow-hidden">
              <div className="flex border-b border-white/[0.07] bg-[#11151E]">
                {(
                  [
                    ['valuation', '估值与盘口'],
                    ['moneyflow', `资金流明细 (${mfItems.length})`],
                    ['lhb', `龙虎榜与游资 (${lhbRecords.length})`],
                    ['limit', `涨停股性 & 公告 (${limitItems.length})`],
                  ] as Array<[InfoTab, string]>
                ).map(([tabKey, label]) => (
                  <button
                    key={tabKey}
                    type="button"
                    onClick={() => setInfoTab(tabKey)}
                    className={`px-3.5 py-2 text-xs font-medium border-b-2 transition-colors cursor-pointer ${
                      infoTab === tabKey
                        ? 'border-[#3B82F6] text-[#F1F5F9] bg-[#171D2A]/50'
                        : 'border-transparent text-[#64748B] hover:text-[#94A3B8]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>

              <div className="p-3">
                {/* Tab 1: Valuation & Orderbook */}
                {infoTab === 'valuation' && (
                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                    {[
                      { label: '市盈率 PE(TTM)', value: fmtNum(val?.pe_ttm, 2) },
                      { label: '市净率 PB', value: fmtNum(val?.pb, 2) },
                      { label: '市销率 PS(TTM)', value: fmtNum(val?.ps_ttm, 2) },
                      { label: '量比', value: fmtNum(val?.volume_ratio, 2) },
                      {
                        label: '换手率',
                        value: val?.turnover_rate != null ? `${fmtNum(val.turnover_rate, 2)}%` : '--',
                      },
                      {
                        label: '自由换手率',
                        value: val?.turnover_rate_f != null ? `${fmtNum(val.turnover_rate_f, 2)}%` : '--',
                      },
                      {
                        label: '总市值',
                        value: val?.total_mv_yi != null ? `${fmtNum(val.total_mv_yi, 2)}亿` : '--',
                      },
                      {
                        label: '流通市值',
                        value: val?.circ_mv_yi != null ? `${fmtNum(val.circ_mv_yi, 2)}亿` : '--',
                      },
                      {
                        label: '涨停价',
                        value: fmtNum(val?.up_limit, 2),
                        cls: 'text-[#F43F5E]',
                      },
                      {
                        label: '跌停价',
                        value: fmtNum(val?.down_limit, 2),
                        cls: 'text-[#10B981]',
                      },
                      { label: '昨收价', value: fmtNum(latest?.prev_close, 2) },
                      { label: '估值日期', value: val?.trade_date || latest?.date || '--' },
                    ].map((cell) => (
                      <div
                        key={cell.label}
                        className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-2"
                      >
                        <div className="text-[10.5px] text-[#64748B]">{cell.label}</div>
                        <div className={`num mt-0.5 text-xs font-semibold ${cell.cls || 'text-[#F1F5F9]'}`}>
                          {cell.value}
                        </div>
                      </div>
                    ))}
                  </div>
                )}

                {/* Tab 2: Money Flow Breakdown */}
                {infoTab === 'moneyflow' && (
                  <div className="space-y-3">
                    {mfLatest ? (
                      <div className="grid grid-cols-2 sm:grid-cols-5 gap-2">
                        {[
                          { label: '主力净流入', v: mfLatest.main_net_inflow },
                          { label: '超大单净额', v: mfLatest.elg_net },
                          { label: '大单净额', v: mfLatest.lg_net },
                          { label: '中单净额', v: mfLatest.md_net },
                          { label: '小单净额', v: mfLatest.sm_net },
                        ].map((m) => (
                          <div
                            key={m.label}
                            className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-2"
                          >
                            <div className="text-[10.5px] text-[#64748B]">{m.label}</div>
                            <div className={`num mt-0.5 text-xs font-semibold ${chgTextClass(m.v)}`}>
                              {fmtSignedAmount(m.v)}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div className="py-4 text-center text-xs text-[#64748B]">
                        暂无个股资金流明细
                      </div>
                    )}

                    {mfItems.length > 0 && (
                      <div className="max-h-[200px] overflow-y-auto rounded border border-white/[0.06]">
                        <table className="terminal-table">
                          <thead>
                            <tr>
                              <th className="text-left">日期</th>
                              <th className="text-right">主力净流入</th>
                              <th className="text-right">超大单</th>
                              <th className="text-right">大单</th>
                              <th className="text-right">中单</th>
                              <th className="text-right">小单</th>
                            </tr>
                          </thead>
                          <tbody>
                            {[...mfItems].reverse().slice(0, 12).map((row) => (
                              <tr key={row.trade_date}>
                                <td className="num text-xs text-[#94A3B8]">{row.trade_date}</td>
                                <td className={`num text-right text-xs font-medium ${chgTextClass(row.main_net_inflow)}`}>
                                  {fmtSignedAmount(row.main_net_inflow)}
                                </td>
                                <td className={`num text-right text-xs ${chgTextClass(row.elg_net)}`}>
                                  {fmtSignedAmount(row.elg_net)}
                                </td>
                                <td className={`num text-right text-xs ${chgTextClass(row.lg_net)}`}>
                                  {fmtSignedAmount(row.lg_net)}
                                </td>
                                <td className={`num text-right text-xs ${chgTextClass(row.md_net)}`}>
                                  {fmtSignedAmount(row.md_net)}
                                </td>
                                <td className={`num text-right text-xs ${chgTextClass(row.sm_net)}`}>
                                  {fmtSignedAmount(row.sm_net)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                  </div>
                )}

                {/* Tab 3: Dragon-Tiger & Hot Money Seats */}
                {infoTab === 'lhb' && (
                  <div className="space-y-3">
                    {lhbRecords.length === 0 && lhbSeats.length === 0 ? (
                      <div className="py-6 text-center text-xs text-[#64748B]">
                        近期无龙虎榜上榜记录
                      </div>
                    ) : (
                      <>
                        {lhbRecords.length > 0 && (
                          <div className="space-y-1.5">
                            {lhbRecords.slice(0, 5).map((rec, i) => (
                              <div
                                key={`${rec.trade_date}-${i}`}
                                className="flex flex-wrap items-center justify-between gap-2 rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-2 text-xs"
                              >
                                <div className="space-y-0.5 min-w-0">
                                  <div className="flex items-center gap-2">
                                    <span className="num text-[#94A3B8]">{rec.trade_date}</span>
                                    <span className="truncate font-medium text-[#F1F5F9]">
                                      {rec.reason || '龙虎榜上榜'}
                                    </span>
                                  </div>
                                </div>
                                <div className="flex items-center gap-3 shrink-0">
                                  <span className={`num font-medium ${chgTextClass(rec.net_amount)}`}>
                                    净买 {fmtSignedAmount(rec.net_amount)}
                                  </span>
                                  {rec.turnover_rate != null && (
                                    <span className="num text-[#94A3B8]">
                                      换手 {fmtNum(rec.turnover_rate, 1)}%
                                    </span>
                                  )}
                                </div>
                              </div>
                            ))}
                          </div>
                        )}

                        {lhbSeats.length > 0 && (
                          <div className="max-h-[210px] overflow-y-auto rounded border border-white/[0.06]">
                            <table className="terminal-table">
                              <thead>
                                <tr>
                                  <th className="text-left">日期</th>
                                  <th className="text-left">方向</th>
                                  <th className="text-left">营业部席位</th>
                                  <th className="text-right">净额</th>
                                </tr>
                              </thead>
                              <tbody>
                                {lhbSeats.slice(0, 20).map((s, idx) => (
                                  <tr key={`${s.trade_date}-${s.seat_name}-${idx}`}>
                                    <td className="num text-[11px] text-[#94A3B8]">{s.trade_date}</td>
                                    <td>
                                      <span
                                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                          s.side === 'buy'
                                            ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                                            : 'bg-[#10B981]/15 text-[#10B981]'
                                        }`}
                                      >
                                        {s.side === 'buy' ? '买入' : '卖出'}
                                      </span>
                                    </td>
                                    <td className="text-xs text-[#F1F5F9] max-w-[300px] truncate" title={s.seat_name}>
                                      {s.seat_name}
                                      {s.hot_money_label && (
                                        <span className="ml-1.5 rounded bg-[#F59E0B]/15 px-1 py-0.2 text-[10px] text-[#F59E0B]">
                                          {s.hot_money_label}
                                        </span>
                                      )}
                                    </td>
                                    <td className={`num text-right text-xs font-medium ${chgTextClass(s.net_amount)}`}>
                                      {fmtSignedAmount(s.net_amount)}
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                      </>
                    )}
                  </div>
                )}

                {/* Tab 4: Limit-Up History & Notices */}
                {infoTab === 'limit' && (
                  <div className="space-y-3">
                    {limitStats && (
                      <div className="grid grid-cols-4 gap-2">
                        <div className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-1.5">
                          <div className="text-[10.5px] text-[#64748B]">涨停次数</div>
                          <div className="num text-xs font-semibold text-[#F43F5E]">
                            {limitStats.limit_up_count ?? 0}
                          </div>
                        </div>
                        <div className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-1.5">
                          <div className="text-[10.5px] text-[#64748B]">炸板次数</div>
                          <div className="num text-xs font-semibold text-[#F59E0B]">
                            {limitStats.broken_board_count ?? 0}
                          </div>
                        </div>
                        <div className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-1.5">
                          <div className="text-[10.5px] text-[#64748B]">最高连板</div>
                          <div className="num text-xs font-semibold text-[#F59E0B]">
                            {limitStats.max_limit_times ?? 0} 板
                          </div>
                        </div>
                        <div className="rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-1.5">
                          <div className="text-[10.5px] text-[#64748B]">封板成功率</div>
                          <div className="num text-xs font-semibold text-[#F1F5F9]">
                            {fmtRatioPct(limitStats.seal_success_rate, 1)}
                          </div>
                        </div>
                      </div>
                    )}

                    {limitItems.length > 0 ? (
                      <div className="max-h-[180px] overflow-y-auto rounded border border-white/[0.06]">
                        <table className="terminal-table">
                          <thead>
                            <tr>
                              <th className="text-left">日期</th>
                              <th className="text-left">状态</th>
                              <th className="text-right">连板</th>
                              <th className="text-right">首封</th>
                              <th className="text-right">开板</th>
                              <th className="text-right">封单额</th>
                              <th className="text-left">题材/原因</th>
                            </tr>
                          </thead>
                          <tbody>
                            {limitItems.slice(0, 15).map((item, idx) => (
                              <tr key={`${item.trade_date}-${idx}`}>
                                <td className="num text-[11px] text-[#94A3B8]">{item.trade_date}</td>
                                <td>
                                  <span
                                    className={`inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                      item.limit_flag === 'U'
                                        ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                                        : item.limit_flag === 'Z'
                                          ? 'bg-[#F59E0B]/15 text-[#F59E0B]'
                                          : 'bg-[#10B981]/15 text-[#10B981]'
                                    }`}
                                  >
                                    {item.limit_flag === 'U' && <Flame className="h-2.5 w-2.5" />}
                                    {item.limit_flag === 'U'
                                      ? '涨停'
                                      : item.limit_flag === 'Z'
                                        ? '炸板'
                                        : '跌停'}
                                  </span>
                                </td>
                                <td className="num text-right text-xs text-[#F59E0B]">
                                  {item.limit_times ? `${item.limit_times}板` : '--'}
                                </td>
                                <td className="num text-right text-[11px] text-[#94A3B8]">
                                  {item.first_time || '--'}
                                </td>
                                <td className="num text-right text-xs text-[#94A3B8]">
                                  {item.open_times ?? '--'}
                                </td>
                                <td className="num text-right text-xs text-[#F1F5F9]">
                                  {item.fd_amount_yi != null
                                    ? `${fmtNum(item.fd_amount_yi, 2)}亿`
                                    : fmtAmount(item.fd_amount)}
                                </td>
                                <td className="text-[11px] text-[#94A3B8] max-w-[180px] truncate">
                                  {item.theme || item.limit_reason || '--'}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ) : (
                      <div className="py-3 text-center text-xs text-[#64748B]">
                        窗口期内无涨停/炸板/跌停记录
                      </div>
                    )}

                    {notices.length > 0 && (
                      <div className="space-y-1.5 pt-1">
                        <div className="text-[11px] font-medium text-[#94A3B8]">近期重要公告</div>
                        {notices.slice(0, 5).map((n, i) => {
                          const href = safeUrl(n.url);
                          return (
                            <div
                              key={`${n.title}-${i}`}
                              className="flex items-center justify-between gap-2 rounded border border-white/[0.06] bg-[#11151E] px-2.5 py-1.5 text-xs"
                            >
                              <span className="truncate text-[#F1F5F9]">{n.title}</span>
                              <div className="flex items-center gap-2 shrink-0">
                                <span className="num text-[10.5px] text-[#64748B]">
                                  {n.notice_date || '--'}
                                </span>
                                {href && (
                                  <a
                                    href={href}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    className="text-[#3B82F6] hover:underline inline-flex items-center gap-0.5 text-[11px]"
                                  >
                                    原文
                                    <ExternalLink className="h-3 w-3" strokeWidth={1.5} />
                                  </a>
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          </>
        )}
      </div>
      </div>
    </div>
  );
}
