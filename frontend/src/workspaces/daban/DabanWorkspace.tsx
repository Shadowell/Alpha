import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertOctagon,
  ArrowUpRight,
  Calendar,
  ChevronDown,
  ChevronUp,
  Flame,
  History,
  Layers,
  LineChart,
  PlusCircle,
  Radio,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  ShoppingCart,
  TrendingUp,
  Users,
  X,
  Zap,
} from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard, SkeletonTable } from '@/components/common/Skeleton';
import { StockBadge } from '@/components/common/StockBadge';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest, apiRequestJob, formatJobProgress } from '@/lib/api';
import {
  chgBgClass,
  chgTextClass,
  fmtAmount,
  fmtNum,
  fmtSignedAmount,
  fmtSignedPct,
  fmtVolume,
  formatPriceSource,
  formatRiskLevel,
  getRegimeStyle,
  safeText,
} from '@/lib/format';
import type {
  DabanOverviewResponse,
  DragonTigerRecord,
  FollowAvoidedItem,
  FollowCandidate,
  FollowSignalsSummaryObj,
  HotMoneySummaryResponse,
  IntradayAlertItem,
  LimitBoardItem,
  LimitLadderLevel,
  LivePoolStockItem,
  OrderbookLevel,
  RealtimeDabanFeedResponse,
  StockOrderbookResponse,
  TimingPlanResponse,
} from '@/lib/types';

type FlowMode = 'concept' | 'industry';
type CenterTab = 'zt' | 'ths_top' | 'zb' | 'qs' | 'lhb' | 'dt';
type LhbSubTab = 'seats' | 'signals' | 'records';
type AlertFilter = 'all' | 'bullish';

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return Boolean(v) && typeof v === 'object' && !Array.isArray(v);
}

function formatWan(v: number | null | undefined, signed = true): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return '--';
  const abs = Math.abs(v);
  const prefix = signed && v > 0 ? '+' : v < 0 ? '-' : '';
  if (abs >= 10000) return `${prefix}${(abs / 10000).toFixed(2)}亿`;
  return `${prefix}${Math.round(abs)}万`;
}

function formatSeatList(
  seats:
    | Array<string | { seat_name?: string; hot_money_label?: string; net_amount?: number | null }>
    | undefined,
): string {
  if (!Array.isArray(seats) || seats.length === 0) return '';
  return seats
    .map((s) => {
      if (typeof s === 'string') return s;
      if (isPlainObject(s)) {
        const label = safeText(s.hot_money_label, '').trim();
        const name = safeText(s.seat_name, '').trim();
        return label || name;
      }
      return '';
    })
    .filter(Boolean)
    .slice(0, 4)
    .join(' / ');
}

function normalizeLimitItemToLivePool(item: LimitBoardItem): LivePoolStockItem {
  const fdYi =
    item.fd_amount_yi != null
      ? item.fd_amount_yi
      : item.fd_amount != null
        ? item.fd_amount / 1e8
        : null;
  const amountYi = item.amount != null ? item.amount / 1e8 : null;
  const sealToAmount =
    fdYi != null && amountYi != null && amountYi > 0 ? (fdYi / amountYi) * 100 : null;
  const floatMvYi = item.float_mv != null ? item.float_mv / 1e8 : null;
  const sealToMv =
    fdYi != null && floatMvYi != null && floatMvYi > 0 ? (fdYi / floatMvYi) * 100 : null;
  return {
    symbol: item.symbol,
    name: item.name,
    price: item.close,
    pct_chg: item.pct_chg,
    amount_yi: amountYi,
    float_mv_yi: floatMvYi,
    turnover_rate: item.turnover_ratio,
    limit_times: item.limit_times,
    first_time: item.first_time,
    last_time: item.last_time,
    open_times: item.open_times,
    fd_amount_yi: fdYi,
    seal_to_amount_pct: sealToAmount,
    seal_to_mv_pct: sealToMv,
    theme: item.theme || item.limit_reason,
    zt_stat: item.up_stat,
  };
}

async function fetchDabanWithFallback(tradeDate: string): Promise<DabanOverviewResponse> {
  const qs = tradeDate ? `?trade_date=${encodeURIComponent(tradeDate)}` : '';
  try {
    return await apiRequest<DabanOverviewResponse>(`/api/daban/overview${qs}`);
  } catch {
    const effectiveDate = tradeDate || new Date().toISOString().slice(0, 10);
    const [lbRes, dtRes, planRes, hmRes] = await Promise.allSettled([
      apiRequest<{
        trade_date: string;
        items: LimitBoardItem[];
        ladder: LimitLadderLevel[];
      }>(`/api/data/limit-board/${encodeURIComponent(effectiveDate)}`),
      apiRequest<{
        trade_date: string;
        count: number;
        items: DragonTigerRecord[];
        seats: unknown[];
      }>(`/api/data/dragon-tiger/${encodeURIComponent(effectiveDate)}`),
      apiRequest<TimingPlanResponse>(`/api/daban/timing/plan${qs}`),
      apiRequest<HotMoneySummaryResponse>(`/api/daban/hotmoney/summary${qs}`),
    ]);

    const items = lbRes.status === 'fulfilled' ? lbRes.value.items ?? [] : [];
    const up = items.filter((x) => x.limit_flag === 'U');
    const broken = items.filter((x) => x.limit_flag === 'Z');
    const down = items.filter((x) => x.limit_flag === 'D');

    return {
      trade_date: lbRes.status === 'fulfilled' ? lbRes.value.trade_date : effectiveDate,
      available_dates: [],
      timing_plan: planRes.status === 'fulfilled' ? planRes.value : null,
      limit_board: {
        trade_date: effectiveDate,
        counts: { U: up.length, Z: broken.length, D: down.length, total: items.length },
        up,
        broken,
        down,
      },
      limit_ladder: lbRes.status === 'fulfilled' ? lbRes.value.ladder ?? [] : [],
      dragon_tiger:
        dtRes.status === 'fulfilled'
          ? {
              trade_date: dtRes.value.trade_date,
              count: dtRes.value.count,
              items: dtRes.value.items ?? [],
              seats_count: dtRes.value.seats?.length ?? 0,
            }
          : null,
      hotmoney_summary: hmRes.status === 'fulfilled' ? hmRes.value : null,
    };
  }
}

export function DabanWorkspace() {
  const { openStockDrawer, pushToast, marketSession, updateServerSession } = useTerminal();
  const queryClient = useQueryClient();

  const [selectedDate, setSelectedDate] = useState<string>('');
  const [flowMode, setFlowMode] = useState<FlowMode>('concept');
  const [selectedTheme, setSelectedTheme] = useState<string>('');
  const [onlyBuyDeals, setOnlyBuyDeals] = useState(false);
  const [min300Wan, setMin300Wan] = useState(false);

  const [centerTab, setCenterTab] = useState<CenterTab>('zt');
  const [lhbTab, setLhbTab] = useState<LhbSubTab>('seats');
  const [tableFilter, setTableFilter] = useState('');
  const [minSeal1Yi, setMinSeal1Yi] = useState(false);

  const [focusedSymbol, setFocusedSymbol] = useState<string>('');
  const [focusedName, setFocusedName] = useState<string>('');
  const [alertFilter, setAlertFilter] = useState<AlertFilter>('all');
  const [riskExpanded, setRiskExpanded] = useState(false);
  const [backfillProgress, setBackfillProgress] = useState<string | null>(null);

  const isLiveSession = marketSession.isOpen;

  // Parallel request 1: Realtime THS + Eastmoney WarRoom Feed
  const feedQuery = useQuery({
    queryKey: ['daban-realtime-feed', selectedDate],
    queryFn: async () => {
      const params = new URLSearchParams();
      if (selectedDate) params.set('trade_date', selectedDate);
      params.set('min_big_deal_wan', '0');
      params.set('only_buy', 'false');
      return apiRequest<RealtimeDabanFeedResponse>(
        `/api/daban/realtime-feed?${params.toString()}`,
        { timeoutMs: 20_000 },
      );
    },
    staleTime: isLiveSession ? 8_000 : 45_000,
    refetchInterval: isLiveSession ? 10_000 : 60_000,
    retry: 1,
  });

  // Parallel request 2: Historical/EOD Daban Overview
  const dabanQuery = useQuery({
    queryKey: ['daban-overview', selectedDate],
    queryFn: () => fetchDabanWithFallback(selectedDate),
    staleTime: 30_000,
    retry: 1,
  });

  useEffect(() => {
    const fd = feedQuery.data;
    if (fd?.market_session) {
      updateServerSession(fd.market_session, fd.server_time ?? null);
    }
  }, [feedQuery.data, updateServerSession]);

  const feed = feedQuery.data;
  const data = dabanQuery.data;
  const wm = feed?.warroom_metrics;
  const timingPlan = data?.timing_plan;
  const sentiment = data?.sentiment;

  const effectiveDate = feed?.trade_date || data?.trade_date || selectedDate || '--';
  const availableDates = data?.available_dates ?? [];

  const regimeText = wm?.regime ?? timingPlan?.regime ?? sentiment?.regime;
  const regimeStyle = getRegimeStyle(regimeText);
  const sentimentScore = wm?.sentiment_score ?? timingPlan?.sentiment_score ?? sentiment?.sentiment_score;

  // Build map symbol -> THS net_yi & big deal hit count for enriching pool rows
  const thsNetMap = useMemo(() => {
    const map = new Map<string, number>();
    for (const st of feed?.ths_stock_flows ?? []) {
      if (st.symbol && st.net_yi != null) map.set(st.symbol, st.net_yi);
    }
    return map;
  }, [feed?.ths_stock_flows]);

  const bigDealHitMap = useMemo(() => {
    const map = new Map<string, number>();
    for (const d of feed?.ths_big_deals ?? []) {
      if (!d.symbol) continue;
      map.set(d.symbol, (map.get(d.symbol) ?? 0) + 1);
    }
    return map;
  }, [feed?.ths_big_deals]);

  // Unified pools: prefer live_pools when non-empty, fallback to daban.limit_board
  const ztPool = useMemo<LivePoolStockItem[]>(() => {
    const live = feed?.live_pools?.zt ?? [];
    if (live.length > 0) return live;
    return (data?.limit_board?.up ?? []).map(normalizeLimitItemToLivePool);
  }, [feed?.live_pools?.zt, data?.limit_board?.up]);

  const zbPool = useMemo<LivePoolStockItem[]>(() => {
    const live = feed?.live_pools?.zb ?? [];
    if (live.length > 0) return live;
    return (data?.limit_board?.broken ?? []).map(normalizeLimitItemToLivePool);
  }, [feed?.live_pools?.zb, data?.limit_board?.broken]);

  const qsPool = useMemo<LivePoolStockItem[]>(() => feed?.live_pools?.qs ?? [], [feed?.live_pools?.qs]);

  const dtPool = useMemo<LivePoolStockItem[]>(() => {
    const live = feed?.live_pools?.dt ?? [];
    if (live.length > 0) return live;
    return (data?.limit_board?.down ?? []).map(normalizeLimitItemToLivePool);
  }, [feed?.live_pools?.dt, data?.limit_board?.down]);

  const thsTopFlows = useMemo(() => feed?.ths_stock_flows ?? [], [feed?.ths_stock_flows]);

  // Header counts & seal rate
  const ztCount = wm?.limit_up_count ?? (ztPool.length || data?.limit_board?.counts?.U || 0);
  const zbCount = wm?.broken_board_count ?? (zbPool.length || data?.limit_board?.counts?.Z || 0);
  const dtCount = wm?.limit_down_count ?? (dtPool.length || data?.limit_board?.counts?.D || 0);
  const sealRatePct =
    wm?.seal_rate_pct != null
      ? wm.seal_rate_pct
      : ztCount + zbCount > 0
        ? (ztCount / (ztCount + zbCount)) * 100
        : sentiment?.broken_board_rate != null
          ? (1 - (sentiment.broken_board_rate <= 1.5 ? sentiment.broken_board_rate : sentiment.broken_board_rate / 100)) * 100
          : null;

  // Big deal buy ratio
  const bigDealStats = useMemo(() => {
    if (wm?.big_deal_buy_ratio_pct != null) {
      return {
        ratio: Math.max(0, Math.min(100, wm.big_deal_buy_ratio_pct)),
        buyWan: wm.big_deal_buy_amount_wan ?? 0,
        sellWan: wm.big_deal_sell_amount_wan ?? 0,
      };
    }
    let buy = 0;
    let sell = 0;
    for (const d of feed?.ths_big_deals ?? []) {
      const amt = d.amount_wan ?? 0;
      const side = (d.side || d.side_label || '').toLowerCase();
      if (side.includes('buy') || side.includes('买')) buy += amt;
      else if (side.includes('sell') || side.includes('卖')) sell += amt;
    }
    const total = buy + sell;
    return {
      ratio: total > 0 ? (buy / total) * 100 : null,
      buyWan: buy,
      sellWan: sell,
    };
  }, [wm, feed?.ths_big_deals]);

  // Consecutive board pyramid tiers (prefer historical ladder, fallback to ztPool grouping)
  const upFdMap = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of ztPool) {
      if (item.fd_amount_yi != null && item.fd_amount_yi > 0) {
        map.set(item.symbol, item.fd_amount_yi * 1e8);
      }
    }
    for (const item of data?.limit_board?.up ?? []) {
      const fd = item.fd_amount ?? (item.fd_amount_yi != null ? item.fd_amount_yi * 1e8 : null);
      if (fd != null && fd > 0 && !map.has(item.symbol)) map.set(item.symbol, fd);
    }
    return map;
  }, [ztPool, data?.limit_board?.up]);

  const pyramidTiers = useMemo(() => {
    const rawLadder = data?.limit_ladder ?? [];
    let levels: LimitLadderLevel[] = rawLadder;

    // Fallback: synthesize compact ladder from live ztPool if EOD ladder is empty
    if (levels.length === 0 && ztPool.length > 0) {
      const grouped = new Map<number, LivePoolStockItem[]>();
      for (const s of ztPool) {
        const lvl = Math.max(1, s.limit_times ?? 1);
        const arr = grouped.get(lvl) ?? [];
        arr.push(s);
        grouped.set(lvl, arr);
      }
      levels = Array.from(grouped.entries()).map(([lvl, arr]) => ({
        ladder_level: lvl,
        stock_count: arr.length,
        fd_amount_sum: arr.reduce((acc, x) => acc + (x.fd_amount_yi ?? 0) * 1e8, 0),
        symbols: arr.map((x) => ({
          symbol: x.symbol,
          name: x.name ?? undefined,
          fd_amount: x.fd_amount_yi != null ? x.fd_amount_yi * 1e8 : null,
          theme: x.theme ?? x.industry ?? null,
        })),
      }));
    }

    const highLevels = levels.filter((l) => l.ladder_level >= 4).sort((a, b) => b.ladder_level - a.ladder_level);
    const tier3 = levels.find((l) => l.ladder_level === 3);
    const tier2 = levels.find((l) => l.ladder_level === 2);
    const tier1 = levels.find((l) => l.ladder_level === 1);

    const tiers: Array<{
      key: string;
      label: string;
      accent: string;
      count: number;
      promotionRatio: number | null;
      fdSum: number | null;
      stocks: Array<{ symbol: string; name?: string; level?: number; fdAmount?: number }>;
    }> = [];

    if (highLevels.length > 0) {
      const stocks = highLevels.flatMap((lvl) =>
        (lvl.symbols ?? []).map((s) => ({
          symbol: s.symbol,
          name: s.name,
          level: lvl.ladder_level,
          fdAmount: s.fd_amount ?? upFdMap.get(s.symbol),
        })),
      );
      const fdSum = highLevels.reduce((acc, l) => acc + (l.fd_amount_sum ?? 0), 0);
      tiers.push({
        key: '4+',
        label: '4板+',
        accent: '#F43F5E',
        count: highLevels.reduce((acc, l) => acc + l.stock_count, 0),
        promotionRatio: highLevels[0]?.promotion_ratio ?? null,
        fdSum: fdSum || null,
        stocks,
      });
    }

    const pushSingle = (lvl: LimitLadderLevel | undefined, key: string, label: string, accent: string) => {
      const stocks = (lvl?.symbols ?? []).map((s) => ({
        symbol: s.symbol,
        name: s.name,
        fdAmount: s.fd_amount ?? upFdMap.get(s.symbol),
      }));
      if (key === '1') {
        stocks.sort((a, b) => (b.fdAmount ?? 0) - (a.fdAmount ?? 0));
      }
      tiers.push({
        key,
        label,
        accent,
        count: lvl?.stock_count ?? 0,
        promotionRatio: lvl?.promotion_ratio ?? null,
        fdSum: lvl?.fd_amount_sum ?? null,
        stocks,
      });
    };

    pushSingle(tier3, '3', '3板', '#F59E0B');
    pushSingle(tier2, '2', '2板', '#3B82F6');
    pushSingle(tier1, '1', '1板', '#94A3B8');
    return tiers;
  }, [data?.limit_ladder, ztPool, upFdMap]);

  // Default focused stock: highest board stock or #1 THS main flow stock
  useEffect(() => {
    if (focusedSymbol) return;
    const topHigh = pyramidTiers.find((t) => t.stocks.length > 0)?.stocks[0];
    if (topHigh?.symbol) {
      setFocusedSymbol(topHigh.symbol);
      setFocusedName(topHigh.name || topHigh.symbol);
      return;
    }
    const topThs = thsTopFlows[0];
    if (topThs?.symbol) {
      setFocusedSymbol(topThs.symbol);
      setFocusedName(topThs.name || topThs.symbol);
    }
  }, [focusedSymbol, pyramidTiers, thsTopFlows]);

  const selectStock = (symbol: string, name?: string | null) => {
    if (!symbol) return;
    setFocusedSymbol(symbol);
    setFocusedName(name || symbol);
  };

  // Realtime orderbook query for right panel
  const orderbookQuery = useQuery({
    queryKey: ['stock-orderbook', focusedSymbol],
    queryFn: () =>
      apiRequest<StockOrderbookResponse>(
        `/api/stock/${encodeURIComponent(focusedSymbol)}/orderbook`,
        { timeoutMs: 12_000 },
      ),
    enabled: Boolean(focusedSymbol),
    staleTime: isLiveSession ? 4_000 : 30_000,
    refetchInterval: isLiveSession ? 5_000 : 60_000,
    retry: 1,
  });

  // Mutations: backfill, enroll focus pool, quick paper buy 100 shares
  const backfillMutation = useMutation({
    mutationFn: async () => {
      setBackfillProgress('已提交 180 天回填任务...');
      return apiRequestJob<{
        trade_dates_processed?: number;
        sentiment_upserted?: number;
      }>(
        '/api/jobs/daban-backfill?days=180',
        { method: 'POST' },
        {
          intervalMs: 1800,
          onProgress: (job) => setBackfillProgress(`回填中：${formatJobProgress(job)}`),
        },
      );
    },
    onSuccess: (res) => {
      setBackfillProgress(null);
      pushToast(
        `回填完成：${res?.trade_dates_processed ?? '--'} 日，情绪 ${res?.sentiment_upserted ?? '--'} 条`,
        'success',
      );
      queryClient.invalidateQueries({ queryKey: ['daban-overview'] });
      queryClient.invalidateQueries({ queryKey: ['daban-realtime-feed'] });
      queryClient.invalidateQueries({ queryKey: ['dashboard-overview'] });
    },
    onError: (err: Error) => {
      setBackfillProgress(null);
      pushToast(`回填失败：${err.message}`, 'error');
    },
  });

  const enrollMutation = useMutation({
    mutationFn: (payload: { symbol: string; name?: string }) =>
      apiRequest<{ success: boolean; message?: string }>('/api/pool/enroll', {
        method: 'POST',
        body: JSON.stringify({
          symbol: payload.symbol,
          name: payload.name || payload.symbol,
          source: 'warroom',
          target_pool: 'focus',
        }),
      }),
    onSuccess: (res, vars) => {
      pushToast(res.message || `${vars.symbol} 已加入重点池`, 'success');
      queryClient.invalidateQueries({ queryKey: ['funnel'] });
    },
    onError: (err: Error) => {
      pushToast(`加重点池失败：${err.message}`, 'error');
    },
  });

  const paperBuyMutation = useMutation({
    mutationFn: (payload: { symbol: string; name?: string; qty?: number }) =>
      apiRequest<{ success: boolean; realtime_price?: number; message?: string }>(
        '/api/paper/buy',
        {
          method: 'POST',
          body: JSON.stringify({
            symbol: payload.symbol,
            name: payload.name || payload.symbol,
            qty: payload.qty ?? 100,
          }),
        },
      ),
    onSuccess: (res, vars) => {
      pushToast(
        `模拟打板 ${vars.name || vars.symbol} (${vars.symbol}) ${vars.qty ?? 100}股 @ ${fmtNum(res.realtime_price, 2)}`,
        'success',
      );
      queryClient.invalidateQueries({ queryKey: ['paper-summary'] });
      queryClient.invalidateQueries({ queryKey: ['paper-positions'] });
      queryClient.invalidateQueries({ queryKey: ['paper-trades'] });
    },
    onError: (err: Error) => {
      pushToast(`模拟打板失败：${err.message}`, 'error');
    },
  });

  // Filtered left-column sector flows
  const sectorFlows = useMemo(() => {
    const list =
      flowMode === 'concept'
        ? feed?.ths_concept_flows ?? []
        : feed?.ths_industry_flows ?? [];
    return list.slice(0, 12);
  }, [flowMode, feed?.ths_concept_flows, feed?.ths_industry_flows]);

  // Filtered left-column big deals
  const filteredBigDeals = useMemo(() => {
    const list = feed?.ths_big_deals ?? [];
    return list.filter((d) => {
      if (onlyBuyDeals) {
        const s = (d.side || d.side_label || '').toLowerCase();
        if (!s.includes('buy') && !s.includes('买')) return false;
      }
      if (min300Wan && (d.amount_wan ?? 0) < 300) return false;
      return true;
    });
  }, [feed?.ths_big_deals, onlyBuyDeals, min300Wan]);

  // Filtered center table rows for pool tabs
  const filterPoolRows = (rows: LivePoolStockItem[], checkSeal: boolean) => {
    const q = tableFilter.trim().toLowerCase();
    const themeQ = selectedTheme.trim().toLowerCase();
    return rows.filter((item) => {
      if (checkSeal && minSeal1Yi && (item.fd_amount_yi ?? 0) < 1) return false;
      if (themeQ) {
        const hay = `${item.theme || ''} ${item.industry || ''}`.toLowerCase();
        if (!hay.includes(themeQ)) return false;
      }
      if (!q) return true;
      return (
        item.symbol.toLowerCase().includes(q) ||
        (item.name || '').toLowerCase().includes(q) ||
        (item.theme || '').toLowerCase().includes(q) ||
        (item.industry || '').toLowerCase().includes(q)
      );
    });
  };

  const filteredZtRows = useMemo(
    () => filterPoolRows(ztPool, true),
    [ztPool, tableFilter, selectedTheme, minSeal1Yi],
  );
  const filteredZbRows = useMemo(
    () => filterPoolRows(zbPool, false),
    [zbPool, tableFilter, selectedTheme],
  );
  const filteredQsRows = useMemo(
    () => filterPoolRows(qsPool, false),
    [qsPool, tableFilter, selectedTheme],
  );
  const filteredDtRows = useMemo(
    () => filterPoolRows(dtPool, false),
    [dtPool, tableFilter, selectedTheme],
  );
  const filteredThsTopRows = useMemo(() => {
    const q = tableFilter.trim().toLowerCase();
    if (!q) return thsTopFlows;
    return thsTopFlows.filter(
      (x) =>
        x.symbol.toLowerCase().includes(q) || (x.name || '').toLowerCase().includes(q),
    );
  }, [thsTopFlows, tableFilter]);

  // Filtered right-column intraday alerts
  const filteredAlerts = useMemo(() => {
    const list = feed?.intraday_alerts ?? [];
    if (alertFilter === 'all') return list;
    return list.filter((a) => {
      const sent = (a.sentiment || '').toLowerCase();
      const lbl = (a.type_label || '').toLowerCase();
      return (
        sent === 'bullish' ||
        sent === 'positive' ||
        lbl.includes('封涨停') ||
        lbl.includes('大笔买入') ||
        lbl.includes('火箭') ||
        lbl.includes('拉升')
      );
    });
  }, [feed?.intraday_alerts, alertFilter]);

  // Deduplicated timing forbidden lines
  const dedupedForbidden = useMemo(() => {
    const raw = timingPlan?.forbidden ?? [];
    const out: string[] = [];
    let hasHighBoardRule = false;
    for (const line of raw) {
      const trimmed = safeText(line, '').trim();
      if (!trimmed) continue;
      if (/禁止.*板/.test(trimmed)) {
        if (hasHighBoardRule) continue;
        hasHighBoardRule = true;
      }
      if (!out.includes(trimmed)) out.push(trimmed);
    }
    return out;
  }, [timingPlan?.forbidden]);

  // LHB & HotMoney safe data
  const hotMoney = data?.hotmoney_summary;
  const activeSeats = hotMoney?.active_seats ?? [];
  const followSignals = hotMoney?.follow_signals;
  const lhbRecords = data?.dragon_tiger?.items ?? [];

  const allowNew = wm?.allow_new_positions ?? timingPlan?.allow_new_positions;
  const maxTotalPos = wm?.max_total_position_pct ?? timingPlan?.max_total_position_pct;
  const maxSinglePos = wm?.max_single_position_pct ?? timingPlan?.max_single_position_pct;
  const maxBoardLimit = wm?.max_board_height_limit ?? timingPlan?.max_board_height;
  const riskLevel = wm?.risk_level ?? timingPlan?.risk_level;
  const adviceText = safeText(wm?.advice ?? timingPlan?.advice ?? regimeStyle.hint, regimeStyle.hint);

  const isLoadingInitial = feedQuery.isLoading && dabanQuery.isLoading;
  if (isLoadingInitial) {
    return (
      <div className="space-y-3">
        <SkeletonCard lines={1} />
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
          <SkeletonCard lines={12} className="xl:col-span-3" />
          <div className="xl:col-span-6 space-y-3">
            <SkeletonCard lines={5} />
            <SkeletonTable rows={8} />
          </div>
          <SkeletonCard lines={12} className="xl:col-span-3" />
        </div>
      </div>
    );
  }

  if (feedQuery.isError && dabanQuery.isError && !feed && !data) {
    return (
      <ErrorBlock
        title="打板作战台数据加载失败"
        message={(feedQuery.error as Error)?.message || (dabanQuery.error as Error)?.message || '请检查后端服务状态'}
        onRetry={() => {
          feedQuery.refetch();
          dabanQuery.refetch();
        }}
      />
    );
  }

  const ob = orderbookQuery.data;
  const obAsks = (ob?.asks ?? []).slice(0, 5).sort((a, b) => (b.level ?? 0) - (a.level ?? 0));
  const obBids = (ob?.bids ?? []).slice(0, 5).sort((a, b) => (a.level ?? 0) - (b.level ?? 0));
  const maxObVol = Math.max(
    1,
    ...obAsks.map((x) => x.vol ?? 0),
    ...obBids.map((x) => x.vol ?? 0),
  );

  const handleRefreshAll = () => {
    feedQuery.refetch();
    dabanQuery.refetch();
    if (focusedSymbol) orderbookQuery.refetch();
  };

  return (
    <div className="space-y-2.5">
      {/* ── Top 1-Row Compact WarRoom Red-Line Bar ── */}
      <section className="terminal-panel px-3 py-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {/* Date Picker */}
          <div className="flex items-center gap-1.5">
            <Calendar className="h-3.5 w-3.5 text-[#3B82F6] shrink-0" strokeWidth={1.5} />
            {availableDates.length > 0 ? (
              <select
                aria-label="选择交易日"
                value={selectedDate || data?.trade_date || ''}
                onChange={(e) => setSelectedDate(e.target.value)}
                className="num h-[26px] rounded border border-white/[0.12] bg-[#0C0F16] px-2 text-[11.5px] text-[#F1F5F9] focus:border-[#3B82F6] focus:outline-none"
              >
                {availableDates.map((d) => (
                  <option key={d} value={d}>
                    {d}
                  </option>
                ))}
              </select>
            ) : (
              <input
                type="date"
                aria-label="选择日期"
                value={selectedDate || (effectiveDate !== '--' ? effectiveDate : '')}
                onChange={(e) => setSelectedDate(e.target.value)}
                className="num h-[26px] rounded border border-white/[0.12] bg-[#0C0F16] px-2 text-[11.5px] text-[#F1F5F9]"
              />
            )}
          </div>

          {/* Sentiment Regime Badge */}
          <span
            className="inline-flex h-[24px] items-center gap-1 rounded px-2 text-[11px] font-semibold"
            style={{
              color: regimeStyle.color,
              backgroundColor: regimeStyle.bg,
              border: `1px solid ${regimeStyle.border}`,
            }}
          >
            <span>{regimeStyle.label}</span>
            {sentimentScore != null && (
              <span className="num">{fmtNum(sentimentScore, 1)}</span>
            )}
          </span>

          {/* Live Board Breadth */}
          <div className="flex items-center gap-2.5 rounded border border-white/[0.06] bg-[#0C0F16] px-2.5 h-[26px] text-[11px]">
            <span>
              <span className="text-[#64748B] mr-1">涨停</span>
              <b className="num text-[#F43F5E]">{ztCount}</b>
            </span>
            <span>
              <span className="text-[#64748B] mr-1">炸板</span>
              <b className="num text-[#F59E0B]">{zbCount}</b>
            </span>
            <span>
              <span className="text-[#64748B] mr-1">跌停</span>
              <b className="num text-[#10B981]">{dtCount}</b>
            </span>
            <span>
              <span className="text-[#64748B] mr-1">封板率</span>
              <b className="num text-[#F1F5F9]">
                {sealRatePct != null ? `${fmtNum(sealRatePct, 1)}%` : '--'}
              </b>
            </span>
          </div>

          {/* THS Big Deal Buy Ratio Bar */}
          {bigDealStats.ratio != null && (
            <div
              title={`同花顺大单买盘 ${formatWan(bigDealStats.buyWan, false)} / 卖盘 ${formatWan(bigDealStats.sellWan, false)}`}
              className="hidden lg:flex items-center gap-1.5 rounded border border-white/[0.06] bg-[#0C0F16] px-2.5 h-[26px] text-[11px]"
            >
              <span className="text-[#64748B]">大单买比</span>
              <div className="h-1.5 w-16 rounded-sm bg-[#10B981]/55 overflow-hidden">
                <div
                  className="h-full bg-[#F43F5E]"
                  style={{ width: `${bigDealStats.ratio}%` }}
                />
              </div>
              <span className={`num font-semibold ${bigDealStats.ratio >= 50 ? 'text-[#F43F5E]' : 'text-[#10B981]'}`}>
                {fmtNum(bigDealStats.ratio, 0)}%
              </span>
            </div>
          )}

          {/* Timing Risk Quick Strip */}
          <div className="flex items-center gap-1.5 text-[11px]">
            {allowNew === false ? (
              <span className="inline-flex h-[24px] items-center gap-1 rounded border border-[#F43F5E]/40 bg-[#F43F5E]/15 px-2 font-semibold text-[#FDA4AF]">
                <ShieldAlert className="h-3 w-3 text-[#F43F5E]" strokeWidth={1.75} />
                禁开新仓
              </span>
            ) : (
              <span className="inline-flex h-[24px] items-center gap-1 rounded border border-[#10B981]/30 bg-[#10B981]/10 px-2 font-medium text-[#6EE7B7]">
                <ShieldCheck className="h-3 w-3 text-[#10B981]" strokeWidth={1.75} />
                {formatRiskLevel(riskLevel)}
              </span>
            )}
            <span className="hidden 2xl:inline text-[#94A3B8]">
              总仓<b className="num text-[#F1F5F9] mx-0.5">{maxTotalPos != null ? `${fmtNum(maxTotalPos, 0)}%` : '--'}</b>
              单票<b className="num text-[#F1F5F9] mx-0.5">{maxSinglePos != null ? `${fmtNum(maxSinglePos, 0)}%` : '--'}</b>
              {maxBoardLimit != null && (
                <>
                  限<b className="num text-[#F59E0B] mx-0.5">{maxBoardLimit}板</b>
                </>
              )}
            </span>
          </div>
        </div>

        {/* Right: Data Source Badge + Actions */}
        <div className="flex items-center gap-1.5 shrink-0">
          <span
            className={`inline-flex h-[24px] items-center gap-1 rounded border px-2 text-[10.5px] font-medium ${
              feed?.is_live
                ? 'border-[#10B981]/30 bg-[#10B981]/10 text-[#10B981]'
                : 'border-white/[0.08] bg-[#0C0F16] text-[#94A3B8]'
            }`}
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                feed?.is_live ? 'bg-[#10B981] animate-pulse-dot' : 'bg-[#64748B]'
              }`}
            />
            {feed?.is_live ? '同花顺/东财实时' : '本地收盘'}
          </span>

          {backfillProgress && (
            <span className="hidden md:inline text-[11px] text-[#3B82F6]">{backfillProgress}</span>
          )}
          <button
            type="button"
            disabled={backfillMutation.isPending}
            onClick={() => backfillMutation.mutate()}
            title="基于本地 K 线回填近 180 日涨停板与情绪周期"
            className="inline-flex h-[26px] items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 text-[11px] text-[#94A3B8] hover:border-white/[0.2] hover:text-[#F1F5F9] disabled:opacity-50 cursor-pointer"
          >
            <History className="h-3 w-3" strokeWidth={1.5} />
            <span className="hidden sm:inline">{backfillMutation.isPending ? '回填中' : '回填'}</span>
          </button>
          <button
            type="button"
            onClick={handleRefreshAll}
            className="inline-flex h-[26px] items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 text-[11px] text-[#94A3B8] hover:border-white/[0.2] hover:text-[#F1F5F9] cursor-pointer"
          >
            <RefreshCw
              className={`h-3 w-3 ${feedQuery.isFetching || dabanQuery.isFetching ? 'animate-spin text-[#3B82F6]' : ''}`}
              strokeWidth={1.5}
            />
            刷新
          </button>
        </div>
      </section>

      {/* ── Main 3-Column Single-Screen WarRoom Grid ── */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3 items-start">
        {/* ══ LEFT COLUMN (xl:col-span-3): Sector Flows + THS Big Deals ══ */}
        <div className="xl:col-span-3 space-y-3 min-w-0">
          {/* Upper Card: THS Concept / Industry Capital Flow */}
          <section className="terminal-panel p-2.5 flex flex-col">
            <div className="flex items-center justify-between gap-2 pb-2 border-b border-white/[0.06]">
              <div className="flex items-center gap-1.5 min-w-0">
                <TrendingUp className="h-3.5 w-3.5 text-[#F43F5E] shrink-0" strokeWidth={1.5} />
                <h2 className="text-[12px] font-semibold text-[#F1F5F9] truncate">同花顺主线资金</h2>
              </div>
              <div className="flex items-center gap-0.5 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5 shrink-0">
                {(
                  [
                    ['concept', '概念'],
                    ['industry', '行业'],
                  ] as Array<[FlowMode, string]>
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setFlowMode(k)}
                    className={`rounded px-2 py-0.5 text-[10.5px] font-medium cursor-pointer ${
                      flowMode === k
                        ? 'bg-[#171D2A] text-[#F1F5F9]'
                        : 'text-[#64748B] hover:text-[#94A3B8]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            <div className="mt-1.5 max-h-[300px] overflow-y-auto space-y-1 pr-0.5">
              {sectorFlows.length === 0 ? (
                <div className="py-10 text-center text-[11px] text-[#64748B]">
                  暂无{flowMode === 'concept' ? '概念' : '行业'}主力资金流
                </div>
              ) : (
                sectorFlows.map((item) => {
                  const isActive = selectedTheme === item.name;
                  const ztNum =
                    'zt_num' in item && typeof item.zt_num === 'number' ? item.zt_num : null;
                  return (
                    <button
                      key={`${flowMode}-${item.name}`}
                      type="button"
                      onClick={() => setSelectedTheme((prev) => (prev === item.name ? '' : item.name))}
                      className={`w-full text-left rounded border px-2 py-1.5 transition-colors cursor-pointer ${
                        isActive
                          ? 'border-[#3B82F6]/60 bg-[#3B82F6]/12'
                          : 'border-white/[0.05] bg-[#0C0F16] hover:border-white/[0.14]'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-1.5">
                        <div className="flex items-center gap-1 min-w-0">
                          <span className="text-[11.5px] font-medium text-[#F1F5F9] truncate">
                            {safeText(item.name, '--')}
                          </span>
                          {ztNum != null && ztNum > 0 && (
                            <span className="num shrink-0 rounded bg-[#F43F5E]/15 px-1 text-[9.5px] font-semibold text-[#F43F5E]">
                              {ztNum}板
                            </span>
                          )}
                        </div>
                        <span className={`num text-[11px] font-semibold shrink-0 ${chgTextClass(item.pct_chg)}`}>
                          {fmtSignedPct(item.pct_chg)}
                        </span>
                      </div>
                      <div className="mt-0.5 flex items-center justify-between gap-1.5 text-[10.5px]">
                        <span className="truncate text-[#64748B]">
                          {item.leader ? (
                            <>
                              领涨 <span className="text-[#94A3B8]">{safeText(item.leader, '')}</span>
                              {item.leader_pct_chg != null && (
                                <span className={`num ml-1 ${chgTextClass(item.leader_pct_chg)}`}>
                                  {fmtSignedPct(item.leader_pct_chg, 1)}
                                </span>
                              )}
                            </>
                          ) : (
                            `${item.company_num ?? '--'} 家`
                          )}
                        </span>
                        <span className={`num font-medium shrink-0 ${chgTextClass(item.net_yi)}`}>
                          净 {item.net_yi != null ? `${item.net_yi > 0 ? '+' : ''}${fmtNum(item.net_yi, 2)}亿` : '--'}
                        </span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
            {selectedTheme && (
              <div className="mt-1.5 flex items-center justify-between rounded border border-[#3B82F6]/30 bg-[#3B82F6]/10 px-2 py-1 text-[10.5px] text-[#93C5FD]">
                <span className="truncate">已联动过滤：{selectedTheme}</span>
                <button
                  type="button"
                  onClick={() => setSelectedTheme('')}
                  className="shrink-0 hover:text-white cursor-pointer"
                >
                  清除
                </button>
              </div>
            )}
          </section>

          {/* Lower Card: THS Realtime Big Deal Tape */}
          <section className="terminal-panel p-2.5 flex flex-col">
            <div className="flex flex-wrap items-center justify-between gap-1.5 pb-2 border-b border-white/[0.06]">
              <div className="flex items-center gap-1.5">
                <Zap className="h-3.5 w-3.5 text-[#F59E0B] shrink-0" strokeWidth={1.5} />
                <h2 className="text-[12px] font-semibold text-[#F1F5F9]">同花顺即时大单</h2>
              </div>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => setOnlyBuyDeals((v) => !v)}
                  className={`rounded border px-1.5 py-0.5 text-[10px] font-medium cursor-pointer ${
                    onlyBuyDeals
                      ? 'border-[#F43F5E]/45 bg-[#F43F5E]/15 text-[#FDA4AF]'
                      : 'border-white/[0.08] bg-[#0C0F16] text-[#64748B] hover:text-[#94A3B8]'
                  }`}
                >
                  仅买盘
                </button>
                <button
                  type="button"
                  onClick={() => setMin300Wan((v) => !v)}
                  className={`rounded border px-1.5 py-0.5 text-[10px] font-medium cursor-pointer ${
                    min300Wan
                      ? 'border-[#F59E0B]/45 bg-[#F59E0B]/15 text-[#FCD34D]'
                      : 'border-white/[0.08] bg-[#0C0F16] text-[#64748B] hover:text-[#94A3B8]'
                  }`}
                >
                  ≥300万
                </button>
              </div>
            </div>

            <div className="mt-1.5 max-h-[380px] overflow-y-auto space-y-1 pr-0.5">
              {filteredBigDeals.length === 0 ? (
                <div className="py-10 text-center text-[11px] text-[#64748B]">
                  当前筛选无即时大单记录
                </div>
              ) : (
                filteredBigDeals.slice(0, 60).map((deal, idx) => {
                  const sideRaw = (deal.side || deal.side_label || '').toLowerCase();
                  const isBuy = sideRaw.includes('buy') || sideRaw.includes('买');
                  const isSell = sideRaw.includes('sell') || sideRaw.includes('卖');
                  const selected = focusedSymbol === deal.symbol;
                  return (
                    <button
                      key={`${deal.symbol}-${deal.full_time || deal.time}-${idx}`}
                      type="button"
                      onClick={() => selectStock(deal.symbol, deal.name)}
                      className={`w-full text-left rounded border px-2 py-1 transition-colors cursor-pointer ${
                        selected
                          ? 'border-[#3B82F6]/60 bg-[#3B82F6]/12'
                          : 'border-white/[0.04] bg-[#0C0F16] hover:border-white/[0.12]'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-1.5 text-[11px]">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="num text-[10px] text-[#64748B] shrink-0">
                            {(() => {
                              const raw = safeText(deal.time, '--');
                              return raw.length >= 19 ? raw.slice(11, 19) : raw.slice(0, 8);
                            })()}
                          </span>
                          <span className="font-medium text-[#F1F5F9] truncate">
                            {safeText(deal.name, deal.symbol)}
                          </span>
                          <span className="num text-[10px] text-[#64748B] hidden 2xl:inline shrink-0">
                            {deal.symbol}
                          </span>
                        </div>
                        <span
                          className={`num font-semibold shrink-0 ${
                            (deal.amount_wan ?? 0) >= 1000 ? 'text-[#F59E0B]' : 'text-[#F1F5F9]'
                          }`}
                        >
                          {deal.amount_wan != null ? formatWan(deal.amount_wan, false) : '--'}
                        </span>
                      </div>
                      <div className="mt-0.5 flex items-center justify-between gap-1.5 text-[10px]">
                        <span
                          className={`rounded px-1 py-0.2 font-medium ${
                            isBuy
                              ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                              : isSell
                                ? 'bg-[#10B981]/15 text-[#10B981]'
                                : 'bg-white/[0.06] text-[#94A3B8]'
                          }`}
                        >
                          {safeText(deal.side_label, isBuy ? '买盘' : isSell ? '卖盘' : '大单')}
                        </span>
                        <span className="num text-[#64748B]">
                          {deal.price != null ? fmtNum(deal.price, 2) : '--'}
                        </span>
                        <span className={`num font-medium ${chgTextClass(deal.pct_chg)}`}>
                          {fmtSignedPct(deal.pct_chg)}
                        </span>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </section>
        </div>

        {/* ══ CENTER COLUMN (xl:col-span-6): Compact Ladder + 6-View Tactical Table ══ */}
        <div className="xl:col-span-6 space-y-3 min-w-0">
          {/* Upper Card: Compact Consecutive Board Pyramid */}
          <section className="terminal-panel p-2.5 space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <Layers className="h-3.5 w-3.5 text-[#F59E0B]" strokeWidth={1.5} />
                <h2 className="text-[12px] font-semibold text-[#F1F5F9]">连板天梯金字塔</h2>
                <span className="num text-[10.5px] text-[#64748B]">{effectiveDate}</span>
              </div>
              <span className="text-[10.5px] text-[#64748B]">单击看五档 · 双击/图标开 360° K线</span>
            </div>

            {pyramidTiers.every((t) => t.count === 0) ? (
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] py-5 text-center text-[11px] text-[#64748B]">
                当日暂无连板天梯数据，可切换交易日或点击右上角「回填」
              </div>
            ) : (
              <div className="space-y-1.5">
                {pyramidTiers.map((tier) => {
                  const promoPct =
                    tier.promotionRatio !== null
                      ? Math.min(
                          100,
                          Math.max(
                            0,
                            tier.promotionRatio <= 1.5
                              ? tier.promotionRatio * 100
                              : tier.promotionRatio,
                          ),
                        )
                      : null;
                  return (
                    <div
                      key={tier.key}
                      className="rounded border border-white/[0.06] bg-[#0C0F16] px-2 py-1.5 flex items-start gap-2"
                    >
                      {/* Tier Label */}
                      <div className="w-[74px] shrink-0 space-y-1 pt-0.5">
                        <div className="flex items-center gap-1">
                          <span
                            className="num inline-flex h-[18px] items-center justify-center rounded px-1.5 text-[10.5px] font-bold"
                            style={{
                              color: tier.accent,
                              backgroundColor: `${tier.accent}1f`,
                              border: `1px solid ${tier.accent}44`,
                            }}
                          >
                            {tier.label}
                          </span>
                          <span className="num text-[10.5px] text-[#94A3B8]">{tier.count}</span>
                        </div>
                        {tier.fdSum != null && tier.fdSum > 0 && (
                          <div className="num text-[9.5px] text-[#64748B]">
                            封 {fmtAmount(tier.fdSum)}
                          </div>
                        )}
                        {promoPct !== null && (
                          <div className="flex items-center gap-1">
                            <div className="h-1 flex-1 rounded-sm bg-white/[0.06] overflow-hidden">
                              <div
                                className="h-full"
                                style={{ width: `${promoPct}%`, backgroundColor: tier.accent }}
                              />
                            </div>
                            <span className="num text-[9px] text-[#94A3B8]">
                              {promoPct.toFixed(0)}%
                            </span>
                          </div>
                        )}
                      </div>

                      {/* Stock Capsules */}
                      <div className="flex-1 min-w-0 flex flex-wrap gap-1">
                        {tier.stocks.length > 0 ? (
                          <>
                            {tier.stocks.slice(0, tier.key === '1' ? 16 : 24).map((s, idx) => {
                              const active = focusedSymbol === s.symbol;
                              const strong = tier.key === '1' && (s.fdAmount ?? 0) >= 3e8;
                              return (
                                <span
                                  key={`${s.symbol}-${idx}`}
                                  onClick={() => selectStock(s.symbol, s.name)}
                                  onDoubleClick={() => openStockDrawer(s.symbol, s.name)}
                                  title="单击锁定右栏五档盘口 / 双击打开 360° K 线"
                                  className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10.5px] transition-colors cursor-pointer ${
                                    active
                                      ? 'border-[#3B82F6] bg-[#3B82F6]/20 text-white'
                                      : strong
                                        ? 'border-[#F59E0B]/40 border-l-2 border-l-[#F59E0B] bg-[#171D2A] text-[#F1F5F9] hover:border-[#3B82F6]/60'
                                        : 'border-white/[0.08] bg-[#171D2A] text-[#F1F5F9] hover:border-[#3B82F6]/60'
                                  }`}
                                >
                                  <span className="font-medium">{s.name || s.symbol}</span>
                                  {s.level && (
                                    <span className="num text-[9.5px] text-[#F43F5E] font-semibold">
                                      {s.level}B
                                    </span>
                                  )}
                                  {!s.level && strong && s.fdAmount && (
                                    <span className="num text-[9.5px] text-[#F59E0B]">
                                      {(s.fdAmount / 1e8).toFixed(1)}亿
                                    </span>
                                  )}
                                  <button
                                    type="button"
                                    aria-label={`打开 ${s.symbol} 360° K线`}
                                    onClick={(e) => {
                                      e.stopPropagation();
                                      openStockDrawer(s.symbol, s.name);
                                    }}
                                    className="text-[#64748B] hover:text-[#93C5FD] cursor-pointer"
                                  >
                                    <ArrowUpRight className="h-2.5 w-2.5" />
                                  </button>
                                </span>
                              );
                            })}
                            {tier.stocks.length > (tier.key === '1' ? 16 : 24) && (
                              <span className="self-center text-[10px] text-[#64748B] pl-1">
                                +{tier.stocks.length - (tier.key === '1' ? 16 : 24)}
                              </span>
                            )}
                          </>
                        ) : (
                          <span className="text-[10.5px] text-[#64748B] pt-0.5">当日无标的</span>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Lower Card: 6-View Tactical Realtime Table */}
          <section className="terminal-panel p-2.5 space-y-2">
            {/* Tabs & Search Controls */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-0.5 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5">
                {(
                  [
                    ['zt', `实时涨停 (${ztPool.length})`, 'text-[#F43F5E]'],
                    ['ths_top', `主力Top${thsTopFlows.length || 50}`, 'text-[#3B82F6]'],
                    ['zb', `炸板回封 (${zbPool.length})`, 'text-[#F59E0B]'],
                    ['qs', `强势冲板 (${qsPool.length})`, 'text-[#38BDF8]'],
                    ['lhb', '龙虎榜游资', 'text-[#A78BFA]'],
                    ['dt', `跌停预警 (${dtPool.length})`, 'text-[#10B981]'],
                  ] as Array<[CenterTab, string, string]>
                ).map(([k, label, activeCls]) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setCenterTab(k)}
                    className={`rounded px-2 py-1 text-[11px] font-medium transition-colors cursor-pointer whitespace-nowrap ${
                      centerTab === k
                        ? `bg-[#171D2A] ${activeCls}`
                        : 'text-[#64748B] hover:text-[#94A3B8]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {centerTab !== 'lhb' && (
                <div className="flex items-center gap-1.5">
                  {centerTab === 'zt' && (
                    <button
                      type="button"
                      onClick={() => setMinSeal1Yi((v) => !v)}
                      className={`h-[26px] rounded border px-2 text-[10.5px] font-medium cursor-pointer ${
                        minSeal1Yi
                          ? 'border-[#F59E0B]/45 bg-[#F59E0B]/15 text-[#FCD34D]'
                          : 'border-white/[0.09] bg-[#0C0F16] text-[#64748B] hover:text-[#94A3B8]'
                      }`}
                    >
                      封单≥1亿
                    </button>
                  )}
                  <div className="relative w-36 sm:w-44">
                    <Search className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 h-3 w-3 text-[#64748B]" />
                    <input
                      type="text"
                      value={tableFilter}
                      onChange={(e) => setTableFilter(e.target.value)}
                      placeholder="搜代码/名称/题材"
                      className="h-[26px] w-full rounded border border-white/[0.09] bg-[#0C0F16] pl-6 pr-2 text-[11px] text-[#F1F5F9] placeholder-[#64748B] focus:border-[#3B82F6] focus:outline-none"
                    />
                  </div>
                </div>
              )}
            </div>

            {selectedTheme && centerTab !== 'ths_top' && centerTab !== 'lhb' && (
              <div className="flex items-center gap-1.5 text-[11px]">
                <span className="inline-flex items-center gap-1 rounded border border-[#3B82F6]/35 bg-[#3B82F6]/12 px-2 py-0.5 text-[#93C5FD]">
                  题材过滤：{selectedTheme}
                  <button
                    type="button"
                    onClick={() => setSelectedTheme('')}
                    aria-label="清除题材过滤"
                    className="hover:text-white cursor-pointer"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </span>
              </div>
            )}

            {/* Table Views */}
            {centerTab === 'zt' && (
              <PoolTable
                rows={filteredZtRows}
                mode="zt"
                focusedSymbol={focusedSymbol}
                thsNetMap={thsNetMap}
                bigDealHitMap={bigDealHitMap}
                onSelect={selectStock}
                onOpenDrawer={openStockDrawer}
                onQuickBuy={(symbol, name) =>
                  paperBuyMutation.mutate({ symbol, name, qty: 100 })
                }
                buyingSymbol={paperBuyMutation.isPending ? paperBuyMutation.variables?.symbol : undefined}
                emptyText="当前无符合条件的涨停股"
              />
            )}

            {centerTab === 'ths_top' && (
              <div className="max-h-[455px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
                {filteredThsTopRows.length === 0 ? (
                  <div className="py-12 text-center text-xs text-[#64748B]">
                    暂无同花顺个股主力净流入榜
                  </div>
                ) : (
                  <table className="terminal-table">
                    <thead>
                      <tr>
                        <th className="text-left w-10">#</th>
                        <th className="text-left">代码/名称</th>
                        <th className="text-right">现价/涨幅</th>
                        <th className="text-right">主力净额</th>
                        <th className="text-right">流入/流出</th>
                        <th className="text-right">换手</th>
                        <th className="text-right">成交额</th>
                        <th className="text-right">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredThsTopRows.map((row, idx) => {
                        const selected = focusedSymbol === row.symbol;
                        return (
                          <tr
                            key={`${row.symbol}-${idx}`}
                            onClick={() => selectStock(row.symbol, row.name)}
                            className={`cursor-pointer ${selected ? 'row-selected' : ''}`}
                          >
                            <td className="num text-[11px] text-[#64748B]">
                              {row.rank ?? idx + 1}
                            </td>
                            <td>
                              <div className="flex items-center gap-1.5">
                                <span className="text-xs font-medium text-[#F1F5F9]">
                                  {safeText(row.name, row.symbol)}
                                </span>
                                {row.is_limit_up && (
                                  <span className="rounded bg-[#F43F5E]/20 px-1 py-0.2 text-[9.5px] font-semibold text-[#F43F5E]">
                                    涨停
                                  </span>
                                )}
                              </div>
                              <div className="num text-[10px] text-[#64748B]">{row.symbol}</div>
                            </td>
                            <td className="text-right">
                              <div className={`num text-xs font-medium ${chgTextClass(row.pct_chg)}`}>
                                {fmtNum(row.price, 2)}
                              </div>
                              <div className={`num text-[10px] ${chgTextClass(row.pct_chg)}`}>
                                {fmtSignedPct(row.pct_chg)}
                              </div>
                            </td>
                            <td className={`num text-right text-xs font-semibold ${chgTextClass(row.net_yi)}`}>
                              {row.net_yi != null ? `${row.net_yi > 0 ? '+' : ''}${fmtNum(row.net_yi, 2)}亿` : '--'}
                            </td>
                            <td className="num text-right text-[10.5px]">
                              <div className="text-[#F43F5E]">
                                {row.inflow_yi != null ? `${fmtNum(row.inflow_yi, 2)}亿` : '--'}
                              </div>
                              <div className="text-[#10B981]">
                                {row.outflow_yi != null ? `${fmtNum(row.outflow_yi, 2)}亿` : '--'}
                              </div>
                            </td>
                            <td className="num text-right text-xs text-[#94A3B8]">
                              {row.turnover_rate != null ? `${fmtNum(row.turnover_rate, 1)}%` : '--'}
                            </td>
                            <td className="num text-right text-xs text-[#F1F5F9]">
                              {row.amount_yi != null ? `${fmtNum(row.amount_yi, 2)}亿` : '--'}
                            </td>
                            <td className="text-right">
                              <div className="inline-flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    paperBuyMutation.mutate({ symbol: row.symbol, name: row.name ?? undefined, qty: 100 });
                                  }}
                                  className="rounded border border-[#F43F5E]/40 bg-[#F43F5E]/15 px-1.5 py-0.5 text-[10px] font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 cursor-pointer"
                                >
                                  买
                                </button>
                                <button
                                  type="button"
                                  title="360° K线"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    openStockDrawer(row.symbol, row.name ?? undefined);
                                  }}
                                  className="rounded border border-white/[0.08] bg-[#171D2A] px-1 py-0.5 text-[10px] text-[#94A3B8] hover:border-[#3B82F6]/60 hover:text-[#93C5FD] cursor-pointer"
                                >
                                  <LineChart className="h-3 w-3" />
                                </button>
                              </div>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {centerTab === 'zb' && (
              <PoolTable
                rows={filteredZbRows}
                mode="zb"
                focusedSymbol={focusedSymbol}
                thsNetMap={thsNetMap}
                bigDealHitMap={bigDealHitMap}
                onSelect={selectStock}
                onOpenDrawer={openStockDrawer}
                onQuickBuy={(symbol, name) =>
                  paperBuyMutation.mutate({ symbol, name, qty: 100 })
                }
                buyingSymbol={paperBuyMutation.isPending ? paperBuyMutation.variables?.symbol : undefined}
                emptyText="当前无炸板股"
              />
            )}

            {centerTab === 'qs' && (
              <PoolTable
                rows={filteredQsRows}
                mode="qs"
                focusedSymbol={focusedSymbol}
                thsNetMap={thsNetMap}
                bigDealHitMap={bigDealHitMap}
                onSelect={selectStock}
                onOpenDrawer={openStockDrawer}
                onQuickBuy={(symbol, name) =>
                  paperBuyMutation.mutate({ symbol, name, qty: 100 })
                }
                buyingSymbol={paperBuyMutation.isPending ? paperBuyMutation.variables?.symbol : undefined}
                emptyText="当前无强势冲板股"
              />
            )}

            {centerTab === 'dt' && (
              <PoolTable
                rows={filteredDtRows}
                mode="dt"
                focusedSymbol={focusedSymbol}
                thsNetMap={thsNetMap}
                bigDealHitMap={bigDealHitMap}
                onSelect={selectStock}
                onOpenDrawer={openStockDrawer}
                onQuickBuy={(symbol, name) =>
                  paperBuyMutation.mutate({ symbol, name, qty: 100 })
                }
                buyingSymbol={paperBuyMutation.isPending ? paperBuyMutation.variables?.symbol : undefined}
                emptyText="当前无跌停预警标的"
              />
            )}

            {/* LHB & HotMoney Sub-Panel (React Error #31 permanently fixed) */}
            {centerTab === 'lhb' && (
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-[#94A3B8]">
                    <Users className="h-3.5 w-3.5 text-[#A78BFA]" strokeWidth={1.5} />
                    <span>龙虎榜 & 游资席位</span>
                  </div>
                  <div className="flex items-center gap-0.5 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5">
                    {(
                      [
                        ['seats', `游资活跃 (${activeSeats.length})`],
                        ['signals', `T+1信号 (${followSignals?.accepted?.length ?? 0})`],
                        ['records', `上榜标的 (${lhbRecords.length})`],
                      ] as Array<[LhbSubTab, string]>
                    ).map(([k, label]) => (
                      <button
                        key={k}
                        type="button"
                        onClick={() => setLhbTab(k)}
                        className={`rounded px-2 py-0.5 text-[10.5px] font-medium cursor-pointer ${
                          lhbTab === k
                            ? 'bg-[#171D2A] text-[#F1F5F9]'
                            : 'text-[#64748B] hover:text-[#94A3B8]'
                        }`}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="max-h-[420px] overflow-y-auto space-y-2 pr-0.5">
                  {lhbTab === 'seats' && (
                    activeSeats.length > 0 ? (
                      activeSeats.slice(0, 20).map((seat, idx) => {
                        const name = safeText(seat.seat_name, '');
                        const label = safeText(seat.hot_money_label, '').trim();
                        const cat =
                          seat.seat_category ||
                          (name.includes('机构专用')
                            ? 'institution'
                            : name.includes('沪股通') || name.includes('深股通') || name.includes('北向')
                              ? 'northbound'
                              : name.includes('中小投资者') || name.includes('自然人')
                                ? 'retail'
                                : label && label !== name
                                  ? 'hotmoney'
                                  : 'broker');

                        const roleBadge =
                          cat === 'hotmoney'
                            ? { text: label && label !== name ? label : '知名游资', cls: 'bg-[#F59E0B]/15 border-[#F59E0B]/35 text-[#F59E0B]' }
                            : cat === 'institution'
                              ? { text: '机构', cls: 'bg-[#3B82F6]/15 border-[#3B82F6]/35 text-[#93C5FD]' }
                              : cat === 'northbound'
                                ? { text: '陆股通', cls: 'bg-[#38BDF8]/15 border-[#38BDF8]/35 text-[#38BDF8]' }
                                : cat === 'retail'
                                  ? { text: '自然人', cls: 'bg-white/[0.04] border-white/[0.08] text-[#64748B]' }
                                  : { text: '活跃席位', cls: 'bg-white/[0.06] border-white/[0.1] text-[#94A3B8]' };

                        return (
                          <div
                            key={`${name}-${idx}`}
                            className={`rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-1.5 ${
                              cat === 'retail' ? 'opacity-65' : ''
                            }`}
                          >
                            <div className="flex items-start justify-between gap-2">
                              <div className="min-w-0 flex items-center gap-1.5">
                                <span className={`shrink-0 rounded border px-1.5 py-0.2 text-[10px] font-semibold ${roleBadge.cls}`}>
                                  {roleBadge.text}
                                </span>
                                <span className="text-xs font-medium text-[#F1F5F9] truncate max-w-[260px]" title={name}>
                                  {name}
                                </span>
                              </div>
                              <span className={`num text-xs font-semibold shrink-0 ${chgTextClass(seat.net_amount)}`}>
                                净{' '}
                                {seat.net_amount_wan != null
                                  ? `${seat.net_amount_wan > 0 ? '+' : ''}${fmtNum(seat.net_amount_wan, 0)}万`
                                  : fmtSignedAmount(seat.net_amount)}
                              </span>
                            </div>
                            {seat.stocks && seat.stocks.length > 0 && (
                              <div className="flex flex-wrap gap-1">
                                {seat.stocks.slice(0, 6).map((st, sIdx) => (
                                  <StockBadge
                                    key={`${st.symbol}-${sIdx}`}
                                    symbol={st.symbol}
                                    name={st.name}
                                    compact
                                  />
                                ))}
                              </div>
                            )}
                          </div>
                        );
                      })
                    ) : (
                      <div className="py-12 text-center text-xs text-[#64748B]">
                        当日暂无龙虎榜游资席位明细（需盘后同步）
                      </div>
                    )
                  )}

                  {lhbTab === 'signals' && (
                    <FollowSignalsPanel
                      summary={followSignals?.summary}
                      accepted={followSignals?.accepted ?? []}
                      avoided={followSignals?.avoided ?? []}
                      disclaimer={followSignals?.disclaimer}
                      onSelectStock={selectStock}
                      onOpenDrawer={openStockDrawer}
                    />
                  )}

                  {lhbTab === 'records' && (
                    lhbRecords.length > 0 ? (
                      <div className="rounded border border-white/[0.06] overflow-hidden bg-[#0C0F16]">
                        <table className="terminal-table">
                          <thead>
                            <tr>
                              <th className="text-left">标的</th>
                              <th className="text-right">涨跌幅</th>
                              <th className="text-right">净买入</th>
                              <th className="text-left">上榜原因</th>
                            </tr>
                          </thead>
                          <tbody>
                            {lhbRecords.map((r, i) => (
                              <tr
                                key={`${r.symbol}-${i}`}
                                onClick={() => selectStock(r.symbol, r.name)}
                                onDoubleClick={() => openStockDrawer(r.symbol, r.name ?? undefined)}
                                className={`cursor-pointer ${focusedSymbol === r.symbol ? 'row-selected' : ''}`}
                              >
                                <td>
                                  <div className="text-xs font-medium text-[#F1F5F9]">
                                    {safeText(r.name, r.symbol)}
                                  </div>
                                  <div className="num text-[10px] text-[#64748B]">{r.symbol}</div>
                                </td>
                                <td className={`num text-right text-xs ${chgTextClass(r.pct_change)}`}>
                                  {fmtSignedPct(r.pct_change)}
                                </td>
                                <td className={`num text-right text-xs font-medium ${chgTextClass(r.net_amount)}`}>
                                  {fmtSignedAmount(r.net_amount)}
                                </td>
                                <td className="text-[11px] text-[#94A3B8] max-w-[180px] truncate" title={safeText(r.reason, '')}>
                                  {safeText(r.reason, '--')}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ) : (
                      <div className="py-12 text-center text-xs text-[#64748B]">
                        当日暂无龙虎榜上榜标的
                      </div>
                    )
                  )}
                </div>
              </div>
            )}
          </section>
        </div>

        {/* ══ RIGHT COLUMN (xl:col-span-3): Realtime 5-Level Orderbook + Alerts Radar ══ */}
        <div className="xl:col-span-3 space-y-3 min-w-0">
          {/* Upper Card: Realtime 5-Level Orderbook & Super-Large Order Flow */}
          <section className="terminal-panel p-2.5 space-y-2">
            <div className="flex items-start justify-between gap-2 pb-1.5 border-b border-white/[0.06]">
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <h2 className="text-[13px] font-semibold text-[#F1F5F9] truncate">
                    {safeText(ob?.name, focusedName || focusedSymbol || '未选标的')}
                  </h2>
                  <span className="num rounded bg-white/[0.06] px-1 py-0.2 text-[10px] text-[#94A3B8] shrink-0">
                    {focusedSymbol || '--'}
                  </span>
                </div>
                <div className="mt-0.5 flex items-baseline gap-1.5">
                  <span className={`num text-[17px] font-bold ${chgTextClass(ob?.pct_chg)}`}>
                    {ob?.price != null ? fmtNum(ob.price, 2) : '--'}
                  </span>
                  <span className={`num rounded px-1 py-0.2 text-[10.5px] font-medium ${chgBgClass(ob?.pct_chg)}`}>
                    {fmtSignedPct(ob?.pct_chg)}
                  </span>
                </div>
              </div>

              <div className="text-right shrink-0 space-y-0.5">
                <span className="inline-block rounded bg-white/[0.05] px-1.5 py-0.2 text-[9.5px] text-[#64748B]">
                  {formatPriceSource(ob?.source)}
                </span>
                <div className="text-[10.5px] text-[#94A3B8]">
                  涨停 <b className="num text-[#F43F5E]">{ob?.up_limit != null ? fmtNum(ob.up_limit, 2) : '--'}</b>
                </div>
                <div className="num text-[10px] text-[#64748B]">
                  距涨停{' '}
                  <span className={ob?.dist_to_limit_pct != null && ob.dist_to_limit_pct <= 0.1 ? 'text-[#F43F5E] font-semibold' : 'text-[#94A3B8]'}>
                    {ob?.dist_to_limit_pct != null
                      ? ob.dist_to_limit_pct <= 0.01
                        ? '已封板'
                        : `${fmtNum(ob.dist_to_limit_pct, 2)}%`
                      : '--'}
                  </span>
                </div>
              </div>
            </div>

            {/* Bid1 Seal Highlight Capsule */}
            <div className="flex items-center justify-between rounded border border-[#F59E0B]/30 bg-[#F59E0B]/10 px-2.5 py-1.5 text-[11px]">
              <span className="font-medium text-[#FCD34D]">
                {ob?.source === 'em_live' ? '买一封单额' : '收盘封单额'}
              </span>
              <span className="num font-bold text-[#F59E0B]">
                {ob?.bid1_seal_yi != null && ob.bid1_seal_yi > 0
                  ? `${fmtNum(ob.bid1_seal_yi, 2)} 亿`
                  : upFdMap.has(focusedSymbol)
                    ? `${fmtNum((upFdMap.get(focusedSymbol) ?? 0) / 1e8, 2)} 亿`
                    : ob?.source === 'em_live'
                      ? '未封板 / --'
                      : '盘后无五档'}
              </span>
            </div>

            {/* 5-Level Asks & Bids Depth Bars */}
            {focusedSymbol && ob ? (
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-1.5 space-y-0.5 text-[11px]">
                {obAsks.length > 0 ? (
                  obAsks.map((a) => (
                    <OrderbookRow
                      key={`ask-${a.level}`}
                      label={`卖${a.level}`}
                      level={a}
                      side="ask"
                      prevClose={ob.prev_close}
                      maxVol={maxObVol}
                    />
                  ))
                ) : (
                  <div className="py-2 text-center text-[10.5px] text-[#64748B]">暂无卖盘五档</div>
                )}

                <div className="my-1 border-t border-white/[0.08]" />

                {obBids.length > 0 ? (
                  obBids.map((b) => (
                    <OrderbookRow
                      key={`bid-${b.level}`}
                      label={`买${b.level}`}
                      level={b}
                      side="bid"
                      prevClose={ob.prev_close}
                      maxVol={maxObVol}
                    />
                  ))
                ) : (
                  <div className="py-2 text-center text-[10.5px] text-[#64748B]">暂无买盘五档</div>
                )}
              </div>
            ) : (
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] py-8 text-center text-[11px] text-[#64748B]">
                {orderbookQuery.isLoading ? '正在加载五档盘口...' : '点击左侧或中间任意标的查看五档盘口'}
              </div>
            )}

            {/* Main / Super-Large / Large Net Flow */}
            <div className="grid grid-cols-3 gap-1.5 text-center">
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] px-1.5 py-1.5">
                <div className="text-[9.5px] text-[#64748B]">主力净额</div>
                <div className={`num text-[11px] font-semibold mt-0.5 ${chgTextClass(ob?.main_net_wan)}`}>
                  {formatWan(ob?.main_net_wan)}
                </div>
              </div>
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] px-1.5 py-1.5">
                <div className="text-[9.5px] text-[#64748B]">超大单</div>
                <div className={`num text-[11px] font-semibold mt-0.5 ${chgTextClass(ob?.super_large_net_wan)}`}>
                  {formatWan(ob?.super_large_net_wan)}
                </div>
              </div>
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] px-1.5 py-1.5">
                <div className="text-[9.5px] text-[#64748B]">大单净额</div>
                <div className={`num text-[11px] font-semibold mt-0.5 ${chgTextClass(ob?.large_net_wan)}`}>
                  {formatWan(ob?.large_net_wan)}
                </div>
              </div>
            </div>

            {/* Outer / Inner / Weibi */}
            <div className="flex items-center justify-between px-1 text-[10.5px] text-[#94A3B8]">
              <span>
                外盘 <b className="num text-[#F43F5E]">{fmtVolume(ob?.outer_vol)}</b>
              </span>
              <span>
                内盘 <b className="num text-[#10B981]">{fmtVolume(ob?.inner_vol)}</b>
              </span>
              <span>
                委比{' '}
                <b className={`num ${chgTextClass(ob?.weibi)}`}>
                  {ob?.weibi != null ? `${ob.weibi > 0 ? '+' : ''}${fmtNum(ob.weibi, 1)}%` : '--'}
                </b>
              </span>
            </div>

            {/* 3 Quick Live Action Buttons */}
            <div className="grid grid-cols-3 gap-1.5 pt-0.5">
              <button
                type="button"
                disabled={!focusedSymbol}
                onClick={() => openStockDrawer(focusedSymbol, ob?.name || focusedName)}
                className="inline-flex h-[28px] items-center justify-center gap-1 rounded border border-white/[0.1] bg-[#171D2A] text-[10.5px] font-medium text-[#F1F5F9] hover:border-[#3B82F6]/60 hover:text-[#93C5FD] disabled:opacity-40 cursor-pointer"
              >
                <LineChart className="h-3 w-3" strokeWidth={1.5} />
                360° K线
              </button>
              <button
                type="button"
                disabled={!focusedSymbol || enrollMutation.isPending}
                onClick={() =>
                  enrollMutation.mutate({ symbol: focusedSymbol, name: ob?.name || focusedName })
                }
                className="inline-flex h-[28px] items-center justify-center gap-1 rounded border border-[#3B82F6]/40 bg-[#3B82F6]/15 text-[10.5px] font-medium text-[#93C5FD] hover:bg-[#3B82F6]/25 disabled:opacity-40 cursor-pointer"
              >
                <PlusCircle className="h-3 w-3" strokeWidth={1.5} />
                加重点池
              </button>
              <button
                type="button"
                disabled={!focusedSymbol || paperBuyMutation.isPending}
                onClick={() =>
                  paperBuyMutation.mutate({
                    symbol: focusedSymbol,
                    name: ob?.name || focusedName,
                    qty: 100,
                  })
                }
                className="inline-flex h-[28px] items-center justify-center gap-1 rounded bg-[#F43F5E] text-[10.5px] font-semibold text-white hover:bg-[#E11D48] disabled:opacity-40 cursor-pointer"
              >
                <ShoppingCart className="h-3 w-3" strokeWidth={1.5} />
                打板100股
              </button>
            </div>
          </section>

          {/* Lower Card: Intraday Alerts Radar */}
          <section className="terminal-panel p-2.5 space-y-2">
            <div className="flex items-center justify-between gap-1.5 pb-1.5 border-b border-white/[0.06]">
              <div className="flex items-center gap-1.5">
                <Radio className="h-3.5 w-3.5 text-[#38BDF8]" strokeWidth={1.5} />
                <h2 className="text-[12px] font-semibold text-[#F1F5F9]">盘口异动雷达</h2>
              </div>
              <div className="flex items-center gap-0.5 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5">
                {(
                  [
                    ['all', '全部'],
                    ['bullish', '仅冲板利多'],
                  ] as Array<[AlertFilter, string]>
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => setAlertFilter(k)}
                    className={`rounded px-1.5 py-0.5 text-[10px] font-medium cursor-pointer ${
                      alertFilter === k
                        ? 'bg-[#171D2A] text-[#F1F5F9]'
                        : 'text-[#64748B] hover:text-[#94A3B8]'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            <div className="max-h-[250px] overflow-y-auto space-y-1 pr-0.5">
              {filteredAlerts.length === 0 ? (
                <div className="py-8 text-center text-[11px] text-[#64748B]">
                  暂无盘口异动播报
                </div>
              ) : (
                filteredAlerts.slice(0, 50).map((al, idx) => (
                  <AlertRow
                    key={`${al.symbol}-${al.time}-${idx}`}
                    item={al}
                    selected={focusedSymbol === al.symbol}
                    onSelect={() => selectStock(al.symbol, al.name)}
                  />
                ))
              )}
            </div>

            {/* Compact Collapsible Risk Red-Line Strip */}
            <div className="rounded border border-white/[0.07] bg-[#0C0F16]">
              <button
                type="button"
                onClick={() => setRiskExpanded((v) => !v)}
                className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-[11px] cursor-pointer hover:bg-white/[0.02]"
              >
                <span className="flex items-center gap-1.5 font-medium text-[#94A3B8] truncate">
                  <AlertOctagon className="h-3 w-3 text-[#F43F5E] shrink-0" strokeWidth={1.5} />
                  情绪择时风控红线
                </span>
                {riskExpanded ? (
                  <ChevronUp className="h-3.5 w-3.5 text-[#64748B] shrink-0" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5 text-[#64748B] shrink-0" />
                )}
              </button>
              {riskExpanded && (
                <div className="border-t border-white/[0.06] px-2.5 py-2 space-y-1.5 text-[10.5px]">
                  <p className="text-[#F1F5F9] leading-relaxed">{adviceText}</p>
                  {timingPlan?.actions && timingPlan.actions.length > 0 && (
                    <ul className="space-y-0.5 text-[#6EE7B7]">
                      {timingPlan.actions.slice(0, 3).map((a, idx) => (
                        <li key={idx}>• {safeText(a, '')}</li>
                      ))}
                    </ul>
                  )}
                  {dedupedForbidden.length > 0 && (
                    <ul className="space-y-0.5 text-[#FDA4AF]">
                      {dedupedForbidden.slice(0, 3).map((f, idx) => (
                        <li key={idx}>× {f}</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}

/* ── Sub-Components ── */

function OrderbookRow({
  label,
  level,
  side,
  prevClose,
  maxVol,
}: {
  label: string;
  level: OrderbookLevel;
  side: 'ask' | 'bid';
  prevClose?: number | null;
  maxVol: number;
}) {
  const vol = level.vol ?? 0;
  const widthPct = Math.min(100, Math.max(0, (vol / maxVol) * 100));
  const priceCls =
    prevClose != null && level.price != null
      ? level.price > prevClose
        ? 'text-[#F43F5E]'
        : level.price < prevClose
          ? 'text-[#10B981]'
          : 'text-[#F1F5F9]'
      : 'text-[#F1F5F9]';

  return (
    <div className="relative flex items-center justify-between px-1.5 py-[2px] rounded-sm overflow-hidden">
      <div
        className={`pointer-events-none absolute right-0 top-0 bottom-0 ${
          side === 'ask' ? 'bg-[#10B981]/14' : 'bg-[#F43F5E]/14'
        }`}
        style={{ width: `${widthPct}%` }}
      />
      <span className="relative z-10 w-8 text-[10.5px] text-[#64748B]">{label}</span>
      <span className={`relative z-10 num flex-1 text-center font-medium ${priceCls}`}>
        {level.price != null ? fmtNum(level.price, 2) : '--'}
      </span>
      <span className="relative z-10 num w-16 text-right text-[#F1F5F9]">
        {fmtVolume(vol)}
      </span>
    </div>
  );
}

function AlertRow({
  item,
  selected,
  onSelect,
}: {
  item: IntradayAlertItem;
  selected: boolean;
  onSelect: () => void;
}) {
  const sent = (item.sentiment || '').toLowerCase();
  const isBull = sent === 'bullish' || sent === 'positive';
  const isBear = sent === 'bearish' || sent === 'negative';
  const badgeCls = isBull
    ? 'bg-[#F43F5E]/15 text-[#F43F5E] border-[#F43F5E]/30'
    : isBear
      ? 'bg-[#10B981]/15 text-[#10B981] border-[#10B981]/30'
      : 'bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/30';

  return (
    <button
      type="button"
      onClick={onSelect}
      className={`w-full text-left rounded border px-2 py-1 transition-colors cursor-pointer ${
        selected
          ? 'border-[#3B82F6]/60 bg-[#3B82F6]/12'
          : 'border-white/[0.04] bg-[#0C0F16] hover:border-white/[0.12]'
      }`}
    >
      <div className="flex items-center justify-between gap-1.5 text-[10.5px]">
        <div className="flex items-center gap-1 min-w-0">
          <span className="num text-[10px] text-[#64748B] shrink-0">
            {safeText(item.time, '--').slice(0, 8)}
          </span>
          <span className={`shrink-0 rounded border px-1 py-0.2 text-[9.5px] font-medium ${badgeCls}`}>
            {safeText(item.type_label, '异动')}
          </span>
          <span className="font-medium text-[#F1F5F9] truncate">
            {safeText(item.name, item.symbol)}
          </span>
        </div>
      </div>
      {item.info && (
        <div className="mt-0.5 truncate text-[10px] text-[#64748B]" title={safeText(item.info, '')}>
          {safeText(item.info, '')}
        </div>
      )}
    </button>
  );
}

function PoolTable({
  rows,
  mode,
  focusedSymbol,
  thsNetMap,
  bigDealHitMap,
  onSelect,
  onOpenDrawer,
  onQuickBuy,
  buyingSymbol,
  emptyText,
}: {
  rows: LivePoolStockItem[];
  mode: 'zt' | 'zb' | 'qs' | 'dt';
  focusedSymbol: string;
  thsNetMap: Map<string, number>;
  bigDealHitMap: Map<string, number>;
  onSelect: (symbol: string, name?: string | null) => void;
  onOpenDrawer: (symbol: string, name?: string) => void;
  onQuickBuy: (symbol: string, name?: string) => void;
  buyingSymbol?: string;
  emptyText: string;
}) {
  return (
    <div className="max-h-[455px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
      {rows.length === 0 ? (
        <div className="py-12 text-center text-xs text-[#64748B]">{emptyText}</div>
      ) : (
        <table className="terminal-table">
          <thead>
            <tr>
              <th className="text-left">代码/名称</th>
              {(mode === 'zt' || mode === 'zb') && <th className="text-right">连板</th>}
              <th className="text-right">现价/涨幅</th>
              {mode === 'zt' && <th className="text-right">封单额</th>}
              {mode === 'zt' && <th className="text-right">封成比</th>}
              <th className="text-right">{mode === 'zb' ? '首封/炸' : '首封/开'}</th>
              <th className="text-right">主力净流</th>
              <th className="text-right">换手</th>
              <th className="text-left">题材</th>
              <th className="text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((item, idx) => {
              const selected = focusedSymbol === item.symbol;
              const thsNet = item.ths_net_yi ?? thsNetMap.get(item.symbol) ?? null;
              const hits = item.big_deal_hits ?? bigDealHitMap.get(item.symbol) ?? 0;
              return (
                <tr
                  key={`${mode}-${item.symbol}-${idx}`}
                  onClick={() => onSelect(item.symbol, item.name)}
                  className={`cursor-pointer ${selected ? 'row-selected' : ''}`}
                >
                  <td>
                    <div className="flex items-center gap-1">
                      <span className="text-xs font-medium text-[#F1F5F9]">
                        {safeText(item.name, item.symbol)}
                      </span>
                      {hits > 0 && (
                        <span
                          title={`同花顺大单命中 ${hits} 笔`}
                          className="num rounded bg-[#F59E0B]/15 px-1 text-[9px] font-semibold text-[#F59E0B]"
                        >
                          {hits}单
                        </span>
                      )}
                    </div>
                    <div className="num text-[10px] text-[#64748B]">{item.symbol}</div>
                  </td>
                  {(mode === 'zt' || mode === 'zb') && (
                    <td className="text-right">
                      {item.limit_times ? (
                        <span className="num inline-flex items-center gap-0.5 rounded bg-[#F59E0B]/15 px-1.5 py-0.5 text-[10px] font-semibold text-[#F59E0B]">
                          {item.limit_times >= 3 && <Flame className="h-2.5 w-2.5" />}
                          {item.limit_times}板
                        </span>
                      ) : (
                        <span className="num text-[11px] text-[#64748B]">--</span>
                      )}
                    </td>
                  )}
                  <td className="text-right">
                    <div className={`num text-xs font-medium ${chgTextClass(item.pct_chg)}`}>
                      {item.price != null ? fmtNum(item.price, 2) : '--'}
                    </div>
                    <div className={`num text-[10px] ${chgTextClass(item.pct_chg)}`}>
                      {fmtSignedPct(item.pct_chg)}
                    </div>
                  </td>
                  {mode === 'zt' && (
                    <td className="num text-right text-xs font-medium text-[#F1F5F9]">
                      {item.fd_amount_yi != null ? `${fmtNum(item.fd_amount_yi, 2)}亿` : '--'}
                    </td>
                  )}
                  {mode === 'zt' && (
                    <td className="num text-right text-[11px] text-[#94A3B8]">
                      {item.seal_to_amount_pct != null ? `${fmtNum(item.seal_to_amount_pct, 0)}%` : '--'}
                    </td>
                  )}
                  <td className="num text-right text-[10.5px]">
                    <div className="text-[#94A3B8]">{safeText(item.first_time, '--')}</div>
                    <div className={mode === 'zb' ? 'text-[#F59E0B] font-semibold' : 'text-[#64748B]'}>
                      {item.open_times != null ? `${item.open_times}次` : '--'}
                    </div>
                  </td>
                  <td className={`num text-right text-xs font-medium ${chgTextClass(thsNet)}`}>
                    {thsNet != null ? `${thsNet > 0 ? '+' : ''}${fmtNum(thsNet, 2)}亿` : '--'}
                  </td>
                  <td className="num text-right text-[11px] text-[#94A3B8]">
                    {item.turnover_rate != null ? `${fmtNum(item.turnover_rate, 1)}%` : '--'}
                  </td>
                  <td
                    className="text-[11px] text-[#94A3B8] max-w-[115px] truncate"
                    title={safeText(item.theme || item.industry, '')}
                  >
                    {safeText(item.theme || item.industry, '--')}
                  </td>
                  <td className="text-right">
                    <div className="inline-flex items-center gap-1">
                      {mode !== 'dt' && (
                        <button
                          type="button"
                          disabled={buyingSymbol === item.symbol}
                          onClick={(e) => {
                            e.stopPropagation();
                            onQuickBuy(item.symbol, item.name ?? undefined);
                          }}
                          title="快捷模拟打板 100股"
                          className="rounded border border-[#F43F5E]/40 bg-[#F43F5E]/15 px-1.5 py-0.5 text-[10px] font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 disabled:opacity-50 cursor-pointer"
                        >
                          买
                        </button>
                      )}
                      <button
                        type="button"
                        title="查看 360° K线"
                        onClick={(e) => {
                          e.stopPropagation();
                          onOpenDrawer(item.symbol, item.name ?? undefined);
                        }}
                        className="rounded border border-white/[0.08] bg-[#171D2A] px-1 py-0.5 text-[10px] text-[#94A3B8] hover:border-[#3B82F6]/60 hover:text-[#93C5FD] cursor-pointer"
                      >
                        <LineChart className="h-3 w-3" />
                      </button>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </div>
  );
}

/** Safely render follow_signals summary (object or string) & candidates — ZERO risk of React Error #31 */
function FollowSignalsPanel({
  summary,
  accepted,
  avoided,
  disclaimer,
  onSelectStock,
  onOpenDrawer,
}: {
  summary?: string | FollowSignalsSummaryObj | null;
  accepted: FollowCandidate[];
  avoided: FollowAvoidedItem[];
  disclaimer?: string;
  onSelectStock: (symbol: string, name?: string | null) => void;
  onOpenDrawer: (symbol: string, name?: string) => void;
}) {
  const summaryObj = isPlainObject(summary) ? (summary as FollowSignalsSummaryObj) : null;
  const summaryStr = typeof summary === 'string' ? summary : null;

  const profileSummaryEntries = useMemo(() => {
    const ps = summaryObj?.profile_summary;
    if (!isPlainObject(ps)) return [];
    return Object.entries(ps)
      .filter(([, v]) => typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean')
      .slice(0, 6);
  }, [summaryObj]);

  return (
    <div className="space-y-2">
      {/* Summary: structured 4-cell grid when object, plain box when string */}
      {summaryObj ? (
        <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-2">
          <div className="grid grid-cols-4 gap-1.5 text-center">
            <div className="rounded border border-white/[0.06] bg-[#11151E] py-1.5 px-1">
              <div className="text-[10px] text-[#64748B]">候选</div>
              <div className="num text-xs font-bold text-[#F1F5F9]">
                {safeText(summaryObj.candidates_total, '0')}
              </div>
            </div>
            <div className="rounded border border-[#10B981]/25 bg-[#10B981]/10 py-1.5 px-1">
              <div className="text-[10px] text-[#6EE7B7]">通过</div>
              <div className="num text-xs font-bold text-[#10B981]">
                {safeText(summaryObj.accepted, String(accepted.length))}
              </div>
            </div>
            <div className="rounded border border-white/[0.06] bg-[#11151E] py-1.5 px-1">
              <div className="text-[10px] text-[#64748B]">拒绝</div>
              <div className="num text-xs font-bold text-[#94A3B8]">
                {safeText(summaryObj.rejected, '0')}
              </div>
            </div>
            <div className="rounded border border-[#F59E0B]/25 bg-[#F59E0B]/10 py-1.5 px-1">
              <div className="text-[10px] text-[#FCD34D]">回避</div>
              <div className="num text-xs font-bold text-[#F59E0B]">
                {safeText(summaryObj.avoided, String(avoided.length))}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] text-[#94A3B8]">
            <span>
              入场口径：<b className="text-[#F1F5F9]">{safeText(summaryObj.entry_scene, 'T+1开盘')}</b>
            </span>
            {summaryObj.exit_scene && (
              <span>
                离场：<b className="text-[#F1F5F9]">{safeText(summaryObj.exit_scene, '--')}</b>
              </span>
            )}
            {summaryObj.hold_days != null && (
              <span>
                持有：<b className="num text-[#F1F5F9]">{safeText(summaryObj.hold_days, '--')}日</b>
              </span>
            )}
          </div>

          {summaryObj.pit_note && (
            <div className="rounded border border-[#3B82F6]/25 bg-[#3B82F6]/8 px-2 py-1 text-[10.5px] text-[#93C5FD]">
              {safeText(summaryObj.pit_note, '')}
            </div>
          )}

          {profileSummaryEntries.length > 0 && (
            <div className="flex flex-wrap gap-1.5 text-[10px] text-[#64748B]">
              {profileSummaryEntries.map(([k, v]) => (
                <span
                  key={k}
                  className="rounded border border-white/[0.06] bg-[#11151E] px-1.5 py-0.5"
                >
                  {k}: <b className="num text-[#94A3B8]">{safeText(v, '--')}</b>
                </span>
              ))}
            </div>
          )}
          {typeof summaryObj.profile_summary === 'string' && summaryObj.profile_summary && (
            <div className="text-[10.5px] text-[#94A3B8]">{summaryObj.profile_summary}</div>
          )}
        </div>
      ) : summaryStr ? (
        <div className="rounded border border-white/[0.06] bg-[#0C0F16] px-2.5 py-2 text-xs text-[#94A3B8]">
          {summaryStr}
        </div>
      ) : null}

      {/* Accepted Candidates */}
      {accepted.length > 0 ? (
        accepted.map((sig, i) => {
          const scoreVal = sig.follow_score ?? sig.score;
          const reasonText = safeText(sig.reasons ?? sig.reason, '知名游资主买净流入');
          const seatText = formatSeatList(sig.seats) || safeText(sig.seat_name, '');
          return (
            <div
              key={`${sig.symbol}-${i}`}
              onClick={() => onSelectStock(sig.symbol, sig.name)}
              onDoubleClick={() => onOpenDrawer(sig.symbol, sig.name)}
              className="rounded border border-[#10B981]/25 bg-[#0C0F16] p-2.5 space-y-1 cursor-pointer hover:border-[#3B82F6]/60"
            >
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 min-w-0">
                  <span className="num text-[11px] text-[#94A3B8]">{sig.symbol}</span>
                  <span className="text-xs font-semibold text-[#F1F5F9] truncate">
                    {safeText(sig.name, sig.symbol)}
                  </span>
                  <span className="shrink-0 rounded bg-[#10B981]/15 px-1.5 py-0.2 text-[10px] text-[#10B981]">
                    T+1 观察
                  </span>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  {scoreVal != null && (
                    <span className="num rounded bg-[#F59E0B]/15 px-1.5 py-0.2 text-[10.5px] font-semibold text-[#F59E0B]">
                      {fmtNum(scoreVal, 1)}分
                    </span>
                  )}
                  {sig.net_amount != null && (
                    <span className={`num text-xs font-medium ${chgTextClass(sig.net_amount)}`}>
                      {fmtSignedAmount(sig.net_amount)}
                    </span>
                  )}
                </div>
              </div>
              <div className="text-[11px] text-[#94A3B8]">
                {seatText ? `${seatText} · ` : ''}
                {reasonText}
              </div>
            </div>
          );
        })
      ) : (
        <div className="py-8 text-center text-xs text-[#64748B]">
          当日无通过风控筛查的游资 T+1 跟随信号
        </div>
      )}

      {/* Avoided List */}
      {avoided.length > 0 && (
        <div className="space-y-1 pt-1">
          <div className="text-[10.5px] font-medium text-[#F59E0B]">已回避风险标的（{avoided.length}）</div>
          {avoided.slice(0, 8).map((av, i) => (
            <div
              key={`av-${av.symbol}-${i}`}
              onClick={() => onSelectStock(av.symbol, av.name)}
              className="flex items-center justify-between gap-2 rounded border border-[#F59E0B]/20 bg-[#0C0F16] px-2 py-1.5 text-[11px] cursor-pointer hover:border-white/[0.15]"
            >
              <div className="flex items-center gap-1.5 min-w-0">
                <span className="num text-[#64748B]">{av.symbol}</span>
                <span className="font-medium text-[#F1F5F9] truncate">{safeText(av.name, av.symbol)}</span>
              </div>
              <span className="truncate max-w-[210px] text-[#FCD34D]">
                {safeText(av.reasons ?? av.reason, '风控回避')}
              </span>
            </div>
          ))}
        </div>
      )}

      {(disclaimer || summaryObj?.disclaimer) && (
        <p className="text-[10px] text-[#64748B] px-1">
          {safeText(disclaimer || summaryObj?.disclaimer, '')}
        </p>
      )}
    </div>
  );
}
