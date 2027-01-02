import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, ArrowRight, Play, RefreshCw, Sparkles } from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import { chgTextClass, fmtNum, fmtShortTime, fmtSignedPct } from '@/lib/format';
import type { HotStockAIEntry, HotStockAISnapshot, PoolName } from '@/lib/types';

const DECISION_MAP: Record<string, { label: string; cls: string }> = {
  BUY: { label: '买入', cls: 'bg-[#F43F5E]/15 text-[#F43F5E] border-[#F43F5E]/35' },
  OVERWEIGHT: { label: '增配', cls: 'bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/35' },
  HOLD: { label: '观望', cls: 'bg-white/[0.06] text-[#94A3B8] border-white/[0.1]' },
  UNDERWEIGHT: { label: '减配', cls: 'bg-[#10B981]/15 text-[#10B981] border-[#10B981]/35' },
  SELL: { label: '回避', cls: 'bg-[#10B981]/20 text-[#10B981] border-[#10B981]/40' },
};

export function HotAiChannel() {
  const { openStockDrawer, pushToast } = useTerminal();
  const queryClient = useQueryClient();

  const snapQuery = useQuery({
    queryKey: ['hot-stock-ai'],
    queryFn: () => apiRequest<HotStockAISnapshot>('/api/strategy/hot-stock-ai'),
    refetchInterval: (q) => (q.state.data?.running ? 3000 : 60_000),
    refetchIntervalInBackground: false,
    staleTime: 20_000,
  });

  const runMutation = useMutation({
    mutationFn: () => apiRequest('/api/strategy/hot-stock-ai/run', { method: 'POST' }),
    onSuccess: () => {
      pushToast('热门股票 AI 智能分析已启动', 'info');
      queryClient.invalidateQueries({ queryKey: ['hot-stock-ai'] });
    },
    onError: (err: Error) => pushToast(`启动失败：${err.message}`, 'error'),
  });

  const toggleAutoMutation = useMutation({
    mutationFn: (enabled: boolean) =>
      apiRequest('/api/strategy/hot-stock-ai/config', {
        method: 'POST',
        body: JSON.stringify({ auto_refresh_enabled: enabled }),
      }),
    onSuccess: (_, enabled) => {
      pushToast(`热门智能自动刷新已${enabled ? '开启' : '关闭'}`, 'success');
      queryClient.invalidateQueries({ queryKey: ['hot-stock-ai'] });
    },
    onError: (err: Error) => pushToast(`配置更新失败：${err.message}`, 'error'),
  });

  const moveMutation = useMutation({
    mutationFn: ({ symbol, targetPool }: { symbol: string; targetPool: PoolName }) =>
      apiRequest<{ success: boolean; snapshot?: HotStockAISnapshot; message?: string }>(
        '/api/strategy/hot-stock-ai/pool/move',
        {
          method: 'POST',
          body: JSON.stringify({ symbol, target_pool: targetPool }),
        },
      ),
    onSuccess: (res) => {
      if (res.snapshot) queryClient.setQueryData(['hot-stock-ai'], res.snapshot);
      else queryClient.invalidateQueries({ queryKey: ['hot-stock-ai'] });
      pushToast(res.message || '迁池成功', 'success');
    },
    onError: (err: Error) => pushToast(`迁池失败：${err.message}`, 'error'),
  });

  if (snapQuery.isLoading) {
    return (
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        <SkeletonCard lines={6} />
        <SkeletonCard lines={6} />
        <SkeletonCard lines={6} />
      </div>
    );
  }

  if (snapQuery.isError) {
    return (
      <ErrorBlock
        title="热门智能 AI 快照加载失败"
        message={(snapQuery.error as Error).message}
        onRetry={() => snapQuery.refetch()}
      />
    );
  }

  const snap = snapQuery.data;
  const meta = (snap?.meta ?? {}) as Record<string, unknown>;
  const cfg = (snap?.config ?? {}) as Record<string, unknown>;
  const pools = snap?.pools ?? { candidate: [], focus: [], buy: [] };
  const running = Boolean(snap?.running);
  const autoEnabled = Boolean(cfg.auto_refresh_enabled);

  // Freshness / staleness warning
  const staleSkipped = Number(meta.stale_skipped_count ?? 0);
  const degradedReasons = Array.isArray(meta.tier_degradations)
    ? (meta.tier_degradations as string[])
    : [];

  const renderCard = (e: HotStockAIEntry, pool: PoolName) => {
    const ta = e.tradingagents;
    const decKey = String(ta?.decision || '').toUpperCase();
    const dec = DECISION_MAP[decKey];
    const summary = ta?.summary || ta?.discussion || '';

    return (
      <div
        key={e.symbol}
        onClick={() => openStockDrawer(e.symbol, e.name)}
        className="rounded border border-white/[0.07] bg-[#0C0F16] p-2.5 space-y-2 hover:border-[#3B82F6]/55 transition-colors cursor-pointer"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="truncate text-xs font-semibold text-[#F1F5F9]">
              {e.name || e.symbol}
            </span>
            <span className="num text-[11px] text-[#64748B]">{e.symbol}</span>
            {e.rank != null && (
              <span className="num rounded bg-white/[0.05] px-1 text-[10px] text-[#94A3B8]">
                #{e.rank}
              </span>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {e.latest_price != null && (
              <span className="num text-xs text-[#F1F5F9]">{fmtNum(e.latest_price, 2)}</span>
            )}
            <span className={`num text-xs font-medium ${chgTextClass(e.change_pct)}`}>
              {fmtSignedPct(e.change_pct)}
            </span>
          </div>
        </div>

        {/* 4-Dimension Monospace Micro-Pill Score Strip */}
        <div className="grid grid-cols-4 gap-1 text-[10.5px]">
          <div className="rounded bg-[#11151E] border border-white/[0.05] px-1.5 py-1 text-center">
            <div className="text-[9.5px] text-[#64748B]">综合</div>
            <div className="num font-semibold text-[#F59E0B]">{fmtNum(e.score, 1)}</div>
          </div>
          <div className="rounded bg-[#11151E] border border-white/[0.05] px-1.5 py-1 text-center">
            <div className="text-[9.5px] text-[#64748B]">热度</div>
            <div className="num font-medium text-[#F1F5F9]">
              {fmtNum(e.score_breakdown?.popularity, 1)}
            </div>
          </div>
          <div className="rounded bg-[#11151E] border border-white/[0.05] px-1.5 py-1 text-center">
            <div className="text-[9.5px] text-[#64748B]">趋势</div>
            <div className="num font-medium text-[#F1F5F9]">
              {fmtNum(e.score_breakdown?.trend, 1)}
            </div>
          </div>
          <div className="rounded bg-[#11151E] border border-white/[0.05] px-1.5 py-1 text-center">
            <div className="text-[9.5px] text-[#64748B]">量额比</div>
            <div className="num font-medium text-[#3B82F6]">{fmtNum(e.amount_ratio_20d, 2)}</div>
          </div>
        </div>

        {/* TradingAgents Pill — only render per-card when an active decision or error exists */}
        {ta && (dec || ta.status === 'failed') && (
          <div className="flex items-center justify-between gap-1.5">
            {dec ? (
              <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10.5px] font-medium ${dec.cls}`}>
                <Sparkles className="h-2.5 w-2.5" />
                多代理决议 · {dec.label}
              </span>
            ) : (
              <span className="rounded bg-[#F43F5E]/10 px-1.5 py-0.5 text-[10.5px] text-[#FDA4AF]">
                多代理调用失败
              </span>
            )}
            {e.tradingagents_bonus != null && e.tradingagents_bonus !== 0 && (
              <span className={`num text-[11px] font-medium ${chgTextClass(e.tradingagents_bonus)}`}>
                {e.tradingagents_bonus > 0 ? '+' : ''}
                {fmtNum(e.tradingagents_bonus, 1)}分
              </span>
            )}
          </div>
        )}

        {(summary || e.analysis) && (
          <p className="text-[11px] leading-relaxed text-[#94A3B8] line-clamp-3">
            {summary || e.analysis}
          </p>
        )}

        <div className="flex items-center gap-1.5 pt-1 border-t border-white/[0.05]">
          {pool === 'candidate' && (
            <button
              type="button"
              onClick={(ev) => {
                ev.stopPropagation();
                moveMutation.mutate({ symbol: e.symbol, targetPool: 'focus' });
              }}
              className="inline-flex items-center gap-0.5 rounded bg-[#3B82F6]/15 border border-[#3B82F6]/35 px-2 py-0.5 text-[10.5px] text-[#93C5FD] hover:bg-[#3B82F6]/25 cursor-pointer"
            >
              加入重点 <ArrowRight className="h-2.5 w-2.5" />
            </button>
          )}
          {pool === 'focus' && (
            <>
              <button
                type="button"
                onClick={(ev) => {
                  ev.stopPropagation();
                  moveMutation.mutate({ symbol: e.symbol, targetPool: 'candidate' });
                }}
                className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
              >
                移回候选
              </button>
              <button
                type="button"
                onClick={(ev) => {
                  ev.stopPropagation();
                  moveMutation.mutate({ symbol: e.symbol, targetPool: 'buy' });
                }}
                className="inline-flex items-center gap-0.5 rounded bg-[#F59E0B]/15 border border-[#F59E0B]/35 px-2 py-0.5 text-[10.5px] text-[#F59E0B] hover:bg-[#F59E0B]/25 cursor-pointer"
              >
                加入买入 <ArrowRight className="h-2.5 w-2.5" />
              </button>
            </>
          )}
          {pool === 'buy' && (
            <button
              type="button"
              onClick={(ev) => {
                ev.stopPropagation();
                moveMutation.mutate({ symbol: e.symbol, targetPool: 'focus' });
              }}
              className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
            >
              降级重点
            </button>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-3">
      {/* Control Header */}
      <section className="terminal-panel px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <span className="text-[#94A3B8]">
            交易日 <b className="num text-[#F1F5F9]">{snap?.trade_date || '--'}</b>
          </span>
          <span className="text-[#94A3B8]">
            扫描 <b className="num text-[#F1F5F9]">{String(meta.stocks_scanned ?? 0)}</b> 只
          </span>
          <span
            className={`rounded border px-2 py-0.5 text-[11px] font-medium ${
              Boolean(meta.runtime_tradingagents_enabled ?? cfg.tradingagents_enabled)
                ? 'border-[#3B82F6]/35 bg-[#3B82F6]/12 text-[#93C5FD]'
                : 'border-white/[0.08] bg-[#0C0F16] text-[#94A3B8]'
            }`}
          >
            多代理讨论：
            {Boolean(meta.runtime_tradingagents_enabled ?? cfg.tradingagents_enabled)
              ? `已启用 · 讨论 ${String(meta.tradingagents_discussed ?? 0)} 只`
              : '未启用'}
          </span>
          <span className="text-[#94A3B8]">
            更新 <b className="num text-[#F1F5F9]">{fmtShortTime(snap?.updated_at)}</b>
          </span>
        </div>

        <div className="flex items-center gap-2.5">
          <label className="inline-flex items-center gap-1.5 text-xs text-[#94A3B8] cursor-pointer">
            <input
              type="checkbox"
              checked={autoEnabled}
              onChange={(e) => toggleAutoMutation.mutate(e.target.checked)}
              className="accent-[#3B82F6]"
            />
            自动刷新
          </label>
          <button
            type="button"
            disabled={running || runMutation.isPending}
            onClick={() => runMutation.mutate()}
            className="inline-flex items-center gap-1.5 rounded bg-[#3B82F6] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
          >
            {running ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            {running
              ? `分析中 ${snap?.progress?.current ?? 0}/${snap?.progress?.total ?? 0}`
              : '立即触发 AI 分析'}
          </button>
        </div>
      </section>

      {/* Freshness / Degradation Warning Banner */}
      {(staleSkipped > 0 || degradedReasons.length > 0 || snap?.progress?.error) && (
        <div className="flex items-start gap-2 rounded border border-[#F59E0B]/35 bg-[#F59E0B]/10 px-3 py-2 text-xs text-[#FCD34D]">
          <AlertTriangle className="h-4 w-4 shrink-0 text-[#F59E0B] mt-0.5" strokeWidth={1.5} />
          <div className="space-y-0.5">
            {staleSkipped > 0 && (
              <div>数据新鲜度告警：有 {staleSkipped} 只标的因本地 K 线滞后被跳过</div>
            )}
            {degradedReasons.length > 0 && (
              <div>分层降级：{degradedReasons.join('；')}</div>
            )}
            {snap?.progress?.error && <div>上次运行报错：{snap.progress.error}</div>}
          </div>
        </div>
      )}

      {/* 3-Pool Kanban */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        {(
          [
            ['candidate', 'AI 候选池', '#3B82F6', pools.candidate ?? []],
            ['focus', 'AI 重点关注', '#F59E0B', pools.focus ?? []],
            ['buy', 'AI 买入池', '#F43F5E', pools.buy ?? []],
          ] as Array<[PoolName, string, string, HotStockAIEntry[]]>
        ).map(([poolKey, label, dotColor, list]) => (
          <div key={poolKey} className="terminal-panel p-3 space-y-2.5">
            <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
              <div className="flex items-center gap-2">
                <span className="h-2 w-2 rounded-full" style={{ backgroundColor: dotColor }} />
                <h3 className="text-xs font-semibold text-[#F1F5F9]">{label}</h3>
              </div>
              <span className="num text-[11px] text-[#94A3B8]">{list.length} 只</span>
            </div>
            <div
              className={`space-y-2 max-h-[540px] overflow-y-auto pr-0.5 ${
                list.length > 3 ? 'scroll-fade-bottom' : ''
              }`}
            >
              {list.length > 0 ? (
                list.map((e) => renderCard(e, poolKey))
              ) : (
                <div className="py-10 text-center text-xs text-[#64748B]">暂无标的</div>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
