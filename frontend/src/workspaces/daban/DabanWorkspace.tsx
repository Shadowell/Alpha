import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertOctagon,
  Calendar,
  Flame,
  History,
  Layers,
  LineChart,
  RefreshCw,
  Search,
  ShieldAlert,
  ShieldCheck,
  Users,
} from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard, SkeletonTable } from '@/components/common/Skeleton';
import { StockBadge } from '@/components/common/StockBadge';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest, apiRequestJob, formatJobProgress } from '@/lib/api';
import {
  chgTextClass,
  fmtAmount,
  fmtNum,
  fmtRatioPct,
  fmtSignedAmount,
  fmtSignedPct,
  formatRiskLevel,
  getRegimeStyle,
} from '@/lib/format';
import type {
  DabanOverviewResponse,
  DragonTigerRecord,
  HotMoneySummaryResponse,
  LimitBoardItem,
  LimitLadderLevel,
  TimingPlanResponse,
} from '@/lib/types';

type BoardFilter = 'U' | 'Z' | 'D';
type LhbSubTab = 'seats' | 'signals' | 'records';

async function fetchDabanWithFallback(tradeDate: string): Promise<DabanOverviewResponse> {
  const qs = tradeDate ? `?trade_date=${encodeURIComponent(tradeDate)}` : '';
  try {
    return await apiRequest<DabanOverviewResponse>(`/api/daban/overview${qs}`);
  } catch {
    // Graceful fallback using atomic endpoints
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
  const { openStockDrawer, pushToast } = useTerminal();
  const queryClient = useQueryClient();
  const [selectedDate, setSelectedDate] = useState<string>('');
  const [boardTab, setBoardTab] = useState<BoardFilter>('U');
  const [lhbTab, setLhbTab] = useState<LhbSubTab>('seats');
  const [tableFilter, setTableFilter] = useState('');
  const [backfillProgress, setBackfillProgress] = useState<string | null>(null);

  const dabanQuery = useQuery({
    queryKey: ['daban-overview', selectedDate],
    queryFn: () => fetchDabanWithFallback(selectedDate),
    staleTime: 30_000,
    retry: 1,
  });

  const backfillMutation = useMutation({
    mutationFn: async () => {
      setBackfillProgress('已提交 180 天打板历史回填任务...');
      return apiRequestJob<{
        trade_dates_processed?: number;
        limit_board_inserted?: number;
        sentiment_upserted?: number;
      }>(
        '/api/jobs/daban-backfill?days=180',
        { method: 'POST' },
        {
          intervalMs: 1800,
          onProgress: (job) => setBackfillProgress(`回填进度：${formatJobProgress(job)}`),
        },
      );
    },
    onSuccess: (res) => {
      setBackfillProgress(null);
      pushToast(
        `历史打板回填完成：处理 ${res?.trade_dates_processed ?? '--'} 个交易日，情绪入库 ${res?.sentiment_upserted ?? '--'} 条`,
        'success',
      );
      queryClient.invalidateQueries({ queryKey: ['daban-overview'] });
      queryClient.invalidateQueries({ queryKey: ['dashboard-overview'] });
    },
    onError: (err: Error) => {
      setBackfillProgress(null);
      pushToast(`打板历史回填失败：${err.message}`, 'error');
    },
  });

  const data = dabanQuery.data;
  const effectiveDate = data?.trade_date || selectedDate || '--';
  const availableDates = data?.available_dates ?? [];
  const timingPlan = data?.timing_plan;
  const sentiment = data?.sentiment;
  const regimeStyle = getRegimeStyle(timingPlan?.regime ?? sentiment?.regime);

  // Map symbol -> fd_amount from limit_board.up for tiering 1-board capsules
  const upFdMap = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of data?.limit_board?.up ?? []) {
      const fd = item.fd_amount ?? (item.fd_amount_yi != null ? item.fd_amount_yi * 1e8 : null);
      if (fd != null && fd > 0) map.set(item.symbol, fd);
    }
    return map;
  }, [data?.limit_board?.up]);

  // Deduplicate conflicting high-board forbidden lines
  const dedupedForbidden = useMemo(() => {
    const raw = timingPlan?.forbidden ?? [];
    const out: string[] = [];
    let hasHighBoardRule = false;
    for (const line of raw) {
      const trimmed = line.trim();
      if (!trimmed) continue;
      if (/禁止.*板/.test(trimmed)) {
        if (hasHighBoardRule) continue;
        hasHighBoardRule = true;
      }
      if (!out.includes(trimmed)) out.push(trimmed);
    }
    return out;
  }, [timingPlan?.forbidden]);

  // Pyramid tiers: group ladder levels into 4板+, 3板, 2板, 1板
  const pyramidTiers = useMemo(() => {
    const raw = data?.limit_ladder ?? [];
    const highLevels = raw.filter((l) => l.ladder_level >= 4).sort((a, b) => b.ladder_level - a.ladder_level);
    const tier3 = raw.find((l) => l.ladder_level === 3);
    const tier2 = raw.find((l) => l.ladder_level === 2);
    const tier1 = raw.find((l) => l.ladder_level === 1);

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
        label: '4板及以上 · 高标梯队',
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
      // Sort 1-board stocks by sealed amount descending so strong leaders stand out first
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

    pushSingle(tier3, '3', '3板 · 空间龙争霸', '#F59E0B');
    pushSingle(tier2, '2', '2板 · 换手晋级梯队', '#3B82F6');
    pushSingle(tier1, '1', '1板 · 首板试错池', '#94A3B8');

    return tiers;
  }, [data?.limit_ladder, upFdMap]);

  const currentBoardItems = useMemo(() => {
    const lb = data?.limit_board;
    if (!lb) return [];
    const list = boardTab === 'U' ? lb.up : boardTab === 'Z' ? lb.broken : lb.down;
    const q = tableFilter.trim().toLowerCase();
    if (!q) return list ?? [];
    return (list ?? []).filter(
      (item) =>
        item.symbol.toLowerCase().includes(q) ||
        (item.name || '').toLowerCase().includes(q) ||
        (item.theme || '').toLowerCase().includes(q) ||
        (item.limit_reason || '').toLowerCase().includes(q),
    );
  }, [data?.limit_board, boardTab, tableFilter]);

  const hotMoney = data?.hotmoney_summary;
  const activeSeats = hotMoney?.active_seats ?? [];
  const followSignals = hotMoney?.follow_signals;
  const lhbRecords = data?.dragon_tiger?.items ?? [];

  if (dabanQuery.isLoading) {
    return (
      <div className="space-y-3">
        <SkeletonCard lines={2} />
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
          <SkeletonCard lines={8} className="xl:col-span-7" />
          <SkeletonCard lines={8} className="xl:col-span-5" />
        </div>
        <SkeletonTable rows={8} />
      </div>
    );
  }

  if (dabanQuery.isError && !data) {
    return (
      <ErrorBlock
        title="打板复盘数据加载失败"
        message={(dabanQuery.error as Error).message}
        onRetry={() => dabanQuery.refetch()}
      />
    );
  }

  return (
    <div className="space-y-3">
      {/* Top Toolbar: Trade Date Switcher + Backfill Trigger */}
      <section className="terminal-panel px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-1.5 text-xs font-medium text-[#94A3B8]">
            <Calendar className="h-3.5 w-3.5 text-[#3B82F6]" strokeWidth={1.5} />
            <span>复盘交易日</span>
          </div>

          {availableDates.length > 0 ? (
            <select
              aria-label="选择复盘交易日"
              value={selectedDate || data?.trade_date || ''}
              onChange={(e) => setSelectedDate(e.target.value)}
              className="num rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#F1F5F9] focus:border-[#3B82F6] focus:outline-none"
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
              aria-label="选择复盘日期"
              value={selectedDate || (effectiveDate !== '--' ? effectiveDate : '')}
              onChange={(e) => setSelectedDate(e.target.value)}
              className="num rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#F1F5F9]"
            />
          )}

          <span
            className="rounded px-2 py-0.5 text-[11px] font-semibold"
            style={{
              color: regimeStyle.color,
              backgroundColor: regimeStyle.bg,
              border: `1px solid ${regimeStyle.border}`,
            }}
          >
            情绪：{regimeStyle.label}
            {timingPlan?.sentiment_score != null && ` ${fmtNum(timingPlan.sentiment_score, 1)}分`}
          </span>

          <div className="hidden md:flex items-center gap-3 pl-2 text-xs">
            <span>
              <span className="text-[#64748B] mr-1">涨停</span>
              <b className="num text-[#F43F5E]">{data?.limit_board?.counts?.U ?? 0}</b>
            </span>
            <span>
              <span className="text-[#64748B] mr-1">炸板</span>
              <b className="num text-[#F59E0B]">{data?.limit_board?.counts?.Z ?? 0}</b>
            </span>
            <span>
              <span className="text-[#64748B] mr-1">跌停</span>
              <b className="num text-[#10B981]">{data?.limit_board?.counts?.D ?? 0}</b>
            </span>
            {sentiment?.broken_board_rate != null && (
              <span>
                <span className="text-[#64748B] mr-1">炸板率</span>
                <b className="num text-[#F1F5F9]">{fmtRatioPct(sentiment.broken_board_rate, 1)}</b>
              </span>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2">
          {backfillProgress && (
            <span className="text-[11px] text-[#3B82F6]">{backfillProgress}</span>
          )}
          <button
            type="button"
            disabled={backfillMutation.isPending}
            onClick={() => backfillMutation.mutate()}
            title="基于本地 K 线重新回填近 180 日涨停板与情绪周期数据"
            className="inline-flex items-center gap-1.5 rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#94A3B8] hover:border-white/[0.2] hover:text-[#F1F5F9] disabled:opacity-50 cursor-pointer"
          >
            <History className="h-3.5 w-3.5" strokeWidth={1.5} />
            {backfillMutation.isPending ? '回填中...' : '回填历史数据'}
          </button>
          <button
            type="button"
            onClick={() => dabanQuery.refetch()}
            className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${dabanQuery.isFetching ? 'animate-spin text-[#3B82F6]' : ''}`}
              strokeWidth={1.5}
            />
            刷新
          </button>
        </div>
      </section>

      {/* Main 2-Column Top Grid: Consecutive Board Pyramid + Timing Risk Plan */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Left: Consecutive Board Pyramid */}
        <section className="terminal-panel p-3.5 xl:col-span-8 space-y-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Layers className="h-4 w-4 text-[#F59E0B]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">连板天梯金字塔</h2>
              <span className="num text-[11px] text-[#64748B]">{effectiveDate}</span>
            </div>
            <span className="text-[11px] text-[#64748B]">点击任意股票胶囊直达 360° K 线档案</span>
          </div>

          <div className="space-y-2">
            {pyramidTiers.every((t) => t.count === 0) ? (
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] py-10 px-4 text-center space-y-2">
                <div className="text-xs font-medium text-[#94A3B8]">
                  当日（{effectiveDate}）暂无连板天梯数据
                </div>
                <div className="text-[11px] text-[#64748B]">
                  可切换历史交易日，或点击右上角「一键回填180日历史」基于本地 520 万行 K 线即时生成
                </div>
              </div>
            ) : (
              pyramidTiers.map((tier) => {
                const promoPct =
                  tier.promotionRatio !== null
                    ? Math.min(100, Math.max(0, tier.promotionRatio <= 1.5 ? tier.promotionRatio * 100 : tier.promotionRatio))
                    : null;
                return (
                  <div
                    key={tier.key}
                    className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-2"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span
                          className="inline-flex h-5 min-w-[36px] items-center justify-center rounded px-1.5 text-[11px] font-bold num"
                          style={{
                            color: tier.accent,
                            backgroundColor: `${tier.accent}1f`,
                            border: `1px solid ${tier.accent}44`,
                          }}
                        >
                          {tier.key}板
                        </span>
                        <span className="text-xs font-medium text-[#F1F5F9]">{tier.label}</span>
                        <span className="num text-xs text-[#94A3B8]">{tier.count} 家</span>
                      </div>

                      <div className="flex items-center gap-3 text-[11px]">
                        {tier.fdSum !== null && (
                          <span className="text-[#94A3B8]">
                            封单合计 <b className="num text-[#F1F5F9]">{fmtAmount(tier.fdSum)}</b>
                          </span>
                        )}
                        {promoPct !== null && (
                          <div className="flex items-center gap-1.5">
                            <span className="text-[#64748B]">晋级率</span>
                            <div className="h-1.5 w-16 rounded-sm bg-white/[0.06] overflow-hidden">
                              <div
                                className="h-full rounded-sm"
                                style={{ width: `${promoPct}%`, backgroundColor: tier.accent }}
                              />
                            </div>
                            <span className="num font-medium text-[#F1F5F9]">
                              {promoPct.toFixed(1)}%
                            </span>
                          </div>
                        )}
                      </div>
                    </div>

                    {tier.stocks.length > 0 ? (
                      <div className="flex flex-wrap gap-1.5">
                        {tier.stocks.slice(0, tier.key === '1' ? 28 : 40).map((s, idx) => {
                          const strongFirstBoard = tier.key === '1' && (s.fdAmount ?? 0) >= 3e8;
                          const extraLabel = s.level
                            ? `${s.level}板`
                            : strongFirstBoard && s.fdAmount
                              ? `${(s.fdAmount / 1e8).toFixed(1)}亿`
                              : undefined;
                          return (
                            <div
                              key={`${s.symbol}-${idx}`}
                              className={strongFirstBoard ? 'rounded border-l-2 border-l-[#F59E0B]' : ''}
                            >
                              <StockBadge
                                symbol={s.symbol}
                                name={s.name}
                                extra={extraLabel}
                                compact
                              />
                            </div>
                          );
                        })}
                        {tier.stocks.length > (tier.key === '1' ? 28 : 40) && (
                          <span className="self-center text-[11px] text-[#64748B] pl-1">
                            +{tier.stocks.length - (tier.key === '1' ? 28 : 40)} 只（见下方全量表）
                          </span>
                        )}
                      </div>
                    ) : (
                      <div className="text-[11px] text-[#64748B]">该层级当日无标的</div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </section>

        {/* Right: Sentiment Timing Risk Control Card */}
        <section className="terminal-panel p-3.5 xl:col-span-4 flex flex-col gap-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              {timingPlan?.allow_new_positions === false ? (
                <ShieldAlert className="h-4 w-4 text-[#F43F5E]" strokeWidth={1.5} />
              ) : (
                <ShieldCheck className="h-4 w-4 text-[#10B981]" strokeWidth={1.5} />
              )}
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">情绪择时风控矩阵</h2>
            </div>
            <span className="rounded bg-white/[0.06] px-2 py-0.5 text-[10.5px] text-[#94A3B8]">
              风险级别：{formatRiskLevel(timingPlan?.risk_level)}
            </span>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5">
              <div className="text-[10.5px] text-[#64748B]">建议总仓位上限</div>
              <div className="num mt-0.5 text-[18px] font-bold text-[#F1F5F9]">
                {timingPlan?.max_total_position_pct != null
                  ? `${fmtNum(timingPlan.max_total_position_pct, 0)}%`
                  : '--'}
              </div>
            </div>
            <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5">
              <div className="text-[10.5px] text-[#64748B]">单票仓位上限</div>
              <div className="num mt-0.5 text-[18px] font-bold text-[#F1F5F9]">
                {timingPlan?.max_single_position_pct != null
                  ? `${fmtNum(timingPlan.max_single_position_pct, 0)}%`
                  : '--'}
              </div>
            </div>
            <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2">
              <div className="text-[10.5px] text-[#64748B]">最多新开仓 / 持有</div>
              <div className="num mt-0.5 text-xs font-semibold text-[#F1F5F9]">
                {timingPlan?.max_new_positions ?? '--'} / {timingPlan?.max_hold_positions ?? '--'} 只
              </div>
            </div>
            <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2">
              <div className="text-[10.5px] text-[#64748B]">接力板高上限</div>
              <div className="num mt-0.5 text-xs font-semibold text-[#F59E0B]">
                {timingPlan?.ban_high_board
                  ? '禁追高标'
                  : timingPlan?.max_board_height != null
                    ? `≤ ${timingPlan.max_board_height} 板`
                    : '--'}
              </div>
            </div>
          </div>

          <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-1.5 text-xs">
            <div className="text-[11px] font-medium text-[#94A3B8]">核心择时指引</div>
            <p className="leading-relaxed text-[#F1F5F9]">
              {timingPlan?.advice || regimeStyle.hint}
            </p>
            {timingPlan?.allowed_board_types && timingPlan.allowed_board_types.length > 0 && (
              <div className="flex flex-wrap gap-1 pt-1">
                {timingPlan.allowed_board_types.map((bt) => (
                  <span
                    key={bt}
                    className="rounded bg-[#3B82F6]/15 border border-[#3B82F6]/30 px-1.5 py-0.5 text-[10.5px] text-[#93C5FD]"
                  >
                    允许: {bt}
                  </span>
                ))}
              </div>
            )}
          </div>

          {(timingPlan?.actions?.length || dedupedForbidden.length) ? (
            <div className="space-y-2 text-[11px]">
              {timingPlan?.actions && timingPlan.actions.length > 0 && (
                <div className="space-y-1">
                  <div className="font-medium text-[#10B981]">推荐动作</div>
                  <ul className="space-y-1 text-[#94A3B8]">
                    {timingPlan.actions.map((a, idx) => (
                      <li key={idx} className="flex items-start gap-1.5">
                        <span className="text-[#10B981]">•</span>
                        <span>{a}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {dedupedForbidden.length > 0 && (
                <div className="space-y-1">
                  <div className="font-medium text-[#F43F5E] flex items-center gap-1">
                    <AlertOctagon className="h-3 w-3" /> 风控红线
                  </div>
                  <ul className="space-y-1 text-[#FDA4AF]/90">
                    {dedupedForbidden.map((f, idx) => (
                      <li key={idx} className="flex items-start gap-1.5">
                        <span className="text-[#F43F5E]">×</span>
                        <span>{f}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          ) : null}
        </section>
      </div>

      {/* Bottom 2-Column Split: Limit Board Table + Dragon-Tiger & Hot Money Seats */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Left: Limit-Up / Broken / Limit-Down Table */}
        <section className="terminal-panel p-3.5 xl:col-span-7 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-1 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5">
              {(
                [
                  ['U', `涨停 (${data?.limit_board?.counts?.U ?? 0})`, 'text-[#F43F5E]'],
                  ['Z', `炸板 (${data?.limit_board?.counts?.Z ?? 0})`, 'text-[#F59E0B]'],
                  ['D', `跌停 (${data?.limit_board?.counts?.D ?? 0})`, 'text-[#10B981]'],
                ] as Array<[BoardFilter, string, string]>
              ).map(([key, label, activeTxt]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setBoardTab(key)}
                  className={`rounded px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer ${
                    boardTab === key
                      ? `bg-[#171D2A] ${activeTxt}`
                      : 'text-[#64748B] hover:text-[#94A3B8]'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="relative w-48">
              <Search className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-[#64748B]" />
              <input
                type="text"
                value={tableFilter}
                onChange={(e) => setTableFilter(e.target.value)}
                placeholder="筛选代码 / 名称 / 题材"
                className="w-full rounded border border-white/[0.09] bg-[#0C0F16] pl-7 pr-2.5 py-1 text-xs text-[#F1F5F9] placeholder-[#64748B] focus:border-[#3B82F6] focus:outline-none"
              />
            </div>
          </div>

          <div className="max-h-[440px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {currentBoardItems.length === 0 ? (
              <div className="py-12 text-center text-xs text-[#64748B]">
                当前日期无符合条件的{boardTab === 'U' ? '涨停' : boardTab === 'Z' ? '炸板' : '跌停'}记录
              </div>
            ) : (
              <table className="terminal-table">
                <thead>
                  <tr>
                    <th className="text-left">代码</th>
                    <th className="text-left">名称</th>
                    <th className="text-right">连板</th>
                    <th className="text-right">涨跌幅</th>
                    <th className="text-right">首封</th>
                    <th className="text-right">炸板</th>
                    <th className="text-right">封单额</th>
                    <th className="text-right">换手率</th>
                    <th className="text-left">题材 / 原因</th>
                    <th className="text-right">K线</th>
                  </tr>
                </thead>
                <tbody>
                  {currentBoardItems.map((item) => (
                    <tr
                      key={`${item.symbol}-${item.trade_date}-${item.limit_flag}`}
                      onClick={() => openStockDrawer(item.symbol, item.name ?? undefined)}
                      className="cursor-pointer group"
                    >
                      <td className="num text-xs text-[#94A3B8]">{item.symbol}</td>
                      <td className="text-xs font-medium text-[#F1F5F9]">
                        {item.name || item.symbol}
                      </td>
                      <td className="text-right">
                        {item.limit_times ? (
                          <span className="num inline-flex items-center gap-0.5 rounded bg-[#F59E0B]/15 px-1.5 py-0.5 text-[10.5px] font-semibold text-[#F59E0B]">
                            {item.limit_times >= 3 && <Flame className="h-2.5 w-2.5" />}
                            {item.limit_times}板
                          </span>
                        ) : (
                          <span className="num text-xs text-[#64748B]">--</span>
                        )}
                      </td>
                      <td className={`num text-right text-xs font-medium ${chgTextClass(item.pct_chg)}`}>
                        {fmtSignedPct(item.pct_chg)}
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
                      <td className="num text-right text-xs text-[#94A3B8]">
                        {item.turnover_ratio != null ? `${fmtNum(item.turnover_ratio, 1)}%` : '--'}
                      </td>
                      <td
                        className="text-[11px] text-[#94A3B8] max-w-[155px] truncate"
                        title={item.theme || item.limit_reason || ''}
                      >
                        {item.theme || item.limit_reason || '--'}
                      </td>
                      <td className="text-right">
                        <span
                          title="查看 360° K 线档案"
                          className="inline-flex items-center gap-0.5 rounded border border-white/[0.08] bg-[#171D2A] px-1.5 py-0.5 text-[10px] text-[#94A3B8] group-hover:border-[#3B82F6]/60 group-hover:text-[#93C5FD]"
                        >
                          <LineChart className="h-2.5 w-2.5" />
                          360°
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </section>

        {/* Right: Dragon-Tiger & Hot Money Leaderboard */}
        <section className="terminal-panel p-3.5 xl:col-span-5 space-y-2.5">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Users className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">龙虎榜 & 游资席位</h2>
            </div>
            <div className="flex items-center gap-1 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5">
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
                  className={`rounded px-2 py-0.5 text-[11px] font-medium cursor-pointer ${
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

          <div className="max-h-[440px] overflow-y-auto space-y-2 pr-0.5">
            {lhbTab === 'seats' && (
              activeSeats.length > 0 ? (
                activeSeats.slice(0, 20).map((seat, idx) => {
                  const name = seat.seat_name || '';
                  const label = (seat.hot_money_label || '').trim();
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

                  const isRetail = cat === 'retail';
                  return (
                    <div
                      key={`${seat.seat_name}-${idx}`}
                      className={`rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-1.5 ${
                        isRetail ? 'opacity-65' : ''
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 flex items-center gap-1.5">
                          <span
                            className={`shrink-0 rounded border px-1.5 py-0.2 text-[10px] font-semibold ${roleBadge.cls}`}
                          >
                            {roleBadge.text}
                          </span>
                          <span
                            className="text-xs font-medium text-[#F1F5F9] truncate max-w-[240px]"
                            title={name}
                          >
                            {name}
                          </span>
                        </div>
                        <span className={`num text-xs font-semibold shrink-0 ${chgTextClass(seat.net_amount)}`}>
                          净 {seat.net_amount_wan != null ? `${seat.net_amount_wan > 0 ? '+' : ''}${fmtNum(seat.net_amount_wan, 0)}万` : fmtSignedAmount(seat.net_amount)}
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
                  当日暂无龙虎榜游资席位明细（Tushare 龙虎榜数据需盘后同步）
                </div>
              )
            )}

            {lhbTab === 'signals' && (
              <div className="space-y-2">
                {followSignals?.summary && (
                  <div className="rounded border border-white/[0.06] bg-[#0C0F16] px-2.5 py-2 text-xs text-[#94A3B8]">
                    {followSignals.summary}
                  </div>
                )}
                {(followSignals?.accepted ?? []).length > 0 ? (
                  (followSignals?.accepted ?? []).map((sig, i) => (
                    <div
                      key={`${sig.symbol}-${i}`}
                      onClick={() => openStockDrawer(sig.symbol, sig.name)}
                      className="rounded border border-[#10B981]/25 bg-[#0C0F16] p-2.5 space-y-1 cursor-pointer hover:border-[#3B82F6]/60"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex items-center gap-2">
                          <span className="num text-xs text-[#94A3B8]">{sig.symbol}</span>
                          <span className="text-xs font-semibold text-[#F1F5F9]">
                            {sig.name || sig.symbol}
                          </span>
                          <span className="rounded bg-[#10B981]/15 px-1.5 py-0.2 text-[10px] text-[#10B981]">
                            T+1 观察
                          </span>
                        </div>
                        {sig.net_amount != null && (
                          <span className={`num text-xs font-medium ${chgTextClass(sig.net_amount)}`}>
                            {fmtSignedAmount(sig.net_amount)}
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-[#94A3B8]">
                        {sig.seat_name ? `${sig.seat_name} · ` : ''}
                        {sig.reason || '知名游资主买净流入'}
                      </div>
                    </div>
                  ))
                ) : (
                  <div className="py-10 text-center text-xs text-[#64748B]">
                    当日无通过风控筛查的游资 T+1 跟随信号
                  </div>
                )}
                {followSignals?.disclaimer && (
                  <p className="text-[10.5px] text-[#64748B] px-1">{followSignals.disclaimer}</p>
                )}
              </div>
            )}

            {lhbTab === 'records' && (
              lhbRecords.length > 0 ? (
                <div className="rounded border border-white/[0.06] overflow-hidden">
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
                          onClick={() => openStockDrawer(r.symbol, r.name ?? undefined)}
                          className="cursor-pointer"
                        >
                          <td>
                            <div className="text-xs font-medium text-[#F1F5F9]">
                              {r.name || r.symbol}
                            </div>
                            <div className="num text-[10.5px] text-[#64748B]">{r.symbol}</div>
                          </td>
                          <td className={`num text-right text-xs ${chgTextClass(r.pct_change)}`}>
                            {fmtSignedPct(r.pct_change)}
                          </td>
                          <td className={`num text-right text-xs font-medium ${chgTextClass(r.net_amount)}`}>
                            {fmtSignedAmount(r.net_amount)}
                          </td>
                          <td className="text-[11px] text-[#94A3B8] max-w-[160px] truncate" title={r.reason}>
                            {r.reason || '--'}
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
        </section>
      </div>
    </div>
  );
}
