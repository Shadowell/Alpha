import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  ArrowRight,
  Calendar,
  Copy,
  FlaskConical,
  Play,
  Plus,
  Save,
  ShoppingCart,
  Star,
  Trash2,
  X,
} from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest, apiRequestJob, formatJobProgress } from '@/lib/api';
import { chgTextClass, fmtInt, fmtNum, fmtSignedPct } from '@/lib/format';
import type {
  CustomStrategyItem,
  FunnelResponse,
  PoolName,
  StockCard,
  StrategyBacktestResult,
  StrategyRuleSpec,
  StrategyScanSnapshot,
} from '@/lib/types';

const CAT_LABELS: Record<string, string> = {
  filter: '过滤条件',
  price: '价格',
  volume: '量能',
  pattern: '形态',
  trend: '趋势',
};
const CAT_ORDER = ['filter', 'price', 'volume', 'pattern', 'trend'];

function defaultParamsOf(spec: StrategyRuleSpec): Record<string, number | boolean | string> {
  const out: Record<string, number | boolean | string> = {};
  for (const p of spec.params ?? []) {
    out[p.key] = p.default;
  }
  return out;
}

export function StrategyChannel() {
  const { openStockDrawer, pushToast, updateServerSession } = useTerminal();
  const queryClient = useQueryClient();

  const [selectedStrategyId, setSelectedStrategyId] = useState<string | null>(null);
  const [draft, setDraft] = useState<CustomStrategyItem | null>(null);
  const [rulesExpanded, setRulesExpanded] = useState(false);
  const [scanStatusText, setScanStatusText] = useState<string | null>(null);
  const [btResult, setBtResult] = useState<StrategyBacktestResult | null>(null);
  const [btHoldDays, setBtHoldDays] = useState(3);
  const [btTpPct, setBtTpPct] = useState(8);
  const [btSlPct, setBtSlPct] = useState(-5);
  const [historyDate, setHistoryDate] = useState<string>('');

  const rulesQuery = useQuery({
    queryKey: ['strategy-rules'],
    queryFn: () => apiRequest<{ rules: StrategyRuleSpec[] }>('/api/strategy/rules'),
    staleTime: 5 * 60_000,
  });

  const strategiesQuery = useQuery({
    queryKey: ['strategy-custom-list'],
    queryFn: () =>
      apiRequest<{ items: CustomStrategyItem[]; default_id: string | null }>('/api/strategy/custom'),
    staleTime: 60_000,
  });

  const historyDatesQuery = useQuery({
    queryKey: ['funnel-history-dates'],
    queryFn: async () => {
      try {
        const res = await apiRequest<{ dates?: string[]; items?: string[] } | string[]>(
          '/api/funnel/history/dates',
        );
        if (Array.isArray(res)) return res;
        return res.dates ?? res.items ?? [];
      } catch {
        return [] as string[];
      }
    },
    staleTime: 5 * 60_000,
    retry: false,
  });

  const funnelQuery = useQuery({
    queryKey: ['funnel', historyDate],
    queryFn: () =>
      apiRequest<FunnelResponse>(
        historyDate ? `/api/funnel?trade_date=${encodeURIComponent(historyDate)}` : '/api/funnel',
      ),
    staleTime: 25_000,
  });

  useEffect(() => {
    if (funnelQuery.data?.market_session || funnelQuery.data?.china_time) {
      updateServerSession(funnelQuery.data.market_session, funnelQuery.data.china_time);
    }
  }, [funnelQuery.data, updateServerSession]);

  const rules = rulesQuery.data?.rules ?? [];
  const strategies = strategiesQuery.data?.items ?? [];

  // Initialize selected strategy & draft
  useEffect(() => {
    if (!selectedStrategyId && strategies.length > 0) {
      setSelectedStrategyId(strategiesQuery.data?.default_id ?? strategies[0].id);
    }
  }, [strategies, selectedStrategyId, strategiesQuery.data?.default_id]);

  useEffect(() => {
    if (!selectedStrategyId) return;
    const found = strategies.find((s) => s.id === selectedStrategyId);
    if (!found) return;
    const existingCodes = new Set(found.rules.map((r) => r.rule_code));
    const mergedRules = [
      ...found.rules.map((r) => ({ ...r, params: { ...r.params } })),
      ...rules
        .filter((spec) => !existingCodes.has(spec.code))
        .map((spec) => ({
          rule_code: spec.code,
          enabled: false,
          params: defaultParamsOf(spec),
        })),
    ];
    setDraft({ ...found, rules: mergedRules });
  }, [selectedStrategyId, strategies, rules]);

  const scanSnapQuery = useQuery({
    queryKey: ['strategy-scan-snap', selectedStrategyId],
    queryFn: () =>
      apiRequest<StrategyScanSnapshot>(
        `/api/strategy/custom/${encodeURIComponent(selectedStrategyId!)}/scan`,
      ),
    enabled: Boolean(selectedStrategyId),
    staleTime: 30_000,
  });

  /* ── Mutations ── */

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!draft || !draft.name.trim()) throw new Error('请填写策略名称');
      const enabledOrAll = draft.rules.filter((r) => r.rule_code);
      return apiRequest<{ success: boolean; strategy: CustomStrategyItem }>(
        '/api/strategy/custom',
        {
          method: 'POST',
          body: JSON.stringify({
            id: draft.id || undefined,
            name: draft.name.trim(),
            description: draft.description.trim(),
            rules: enabledOrAll,
            is_default: Boolean(draft.is_default),
          }),
        },
      );
    },
    onSuccess: (res) => {
      pushToast(`策略「${res.strategy.name}」已保存`, 'success');
      setSelectedStrategyId(res.strategy.id);
      queryClient.invalidateQueries({ queryKey: ['strategy-custom-list'] });
    },
    onError: (err: Error) => pushToast(`保存失败：${err.message}`, 'error'),
  });

  const deleteMutation = useMutation({
    mutationFn: async (id: string) =>
      apiRequest(`/api/strategy/custom/${encodeURIComponent(id)}`, { method: 'DELETE' }),
    onSuccess: () => {
      pushToast('策略已删除', 'success');
      setSelectedStrategyId(null);
      queryClient.invalidateQueries({ queryKey: ['strategy-custom-list'] });
    },
    onError: (err: Error) => pushToast(`删除失败：${err.message}`, 'error'),
  });

  const defaultMutation = useMutation({
    mutationFn: async (id: string) =>
      apiRequest(`/api/strategy/custom/${encodeURIComponent(id)}/default`, { method: 'POST' }),
    onSuccess: () => {
      pushToast('已设为默认策略', 'success');
      queryClient.invalidateQueries({ queryKey: ['strategy-custom-list'] });
    },
    onError: (err: Error) => pushToast(`设置默认失败：${err.message}`, 'error'),
  });

  const scanMutation = useMutation({
    mutationFn: async (id: string) => {
      setScanStatusText('提交全 A 股扫描任务...');
      return apiRequestJob<StrategyScanSnapshot>(
        `/api/strategy/custom/${encodeURIComponent(id)}/scan`,
        { method: 'POST' },
        {
          intervalMs: 1200,
          onProgress: (job) => setScanStatusText(`扫描进度：${formatJobProgress(job)}`),
        },
      );
    },
    onSuccess: (snap) => {
      setScanStatusText(null);
      const data = (snap as unknown as { snapshot?: StrategyScanSnapshot }).snapshot ?? snap;
      queryClient.setQueryData(['strategy-scan-snap', selectedStrategyId], data);
      pushToast(`扫描完成：命中 ${data?.total_hits ?? 0} 只标的`, 'success');
    },
    onError: (err: Error) => {
      setScanStatusText(null);
      pushToast(`扫描失败：${err.message}`, 'error');
    },
  });

  const backtestMutation = useMutation({
    mutationFn: async (id: string) => {
      setScanStatusText('提交 180 天历史回测...');
      return apiRequestJob<StrategyBacktestResult>(
        `/api/strategy/custom/${encodeURIComponent(id)}/backtest?history_days=180&hold_days=${btHoldDays}&tp_pct=${btTpPct}&sl_pct=${btSlPct}`,
        { method: 'POST' },
        {
          intervalMs: 1500,
          onProgress: (job) => setScanStatusText(`回测进度：${formatJobProgress(job)}`),
        },
      );
    },
    onSuccess: (res) => {
      setScanStatusText(null);
      setBtResult(res);
      pushToast(`回测完成：${res.total_signals} 次信号 · 胜率 ${fmtNum(res.hit_rate, 1)}%`, 'success');
    },
    onError: (err: Error) => {
      setScanStatusText(null);
      pushToast(`回测失败：${err.message}`, 'error');
    },
  });

  const enrollMutation = useMutation({
    mutationFn: async ({ symbol, name }: { symbol: string; name?: string }) =>
      apiRequest<{ success: boolean; message?: string }>('/api/pool/enroll', {
        method: 'POST',
        body: JSON.stringify({
          symbol,
          name: name || symbol,
          source: 'strategy_scan',
          target_pool: 'focus',
        }),
      }),
    onSuccess: (res, vars) => {
      pushToast(res.message || `${vars.name || vars.symbol} 已加入重点关注池`, 'success');
      queryClient.invalidateQueries({ queryKey: ['funnel'] });
    },
    onError: (err: Error) => pushToast(`入池失败：${err.message}`, 'error'),
  });

  const movePoolMutation = useMutation({
    mutationFn: async ({ symbol, targetPool }: { symbol: string; targetPool: PoolName }) =>
      apiRequest<{ success: boolean; message?: string }>('/api/pool/move', {
        method: 'POST',
        body: JSON.stringify({ symbol, target_pool: targetPool }),
      }),
    onSuccess: (res) => {
      pushToast(res.message || '调池成功', 'success');
      queryClient.invalidateQueries({ queryKey: ['funnel'] });
    },
    onError: (err: Error) => pushToast(`调池失败：${err.message}`, 'error'),
  });

  const removePoolMutation = useMutation({
    mutationFn: async (symbol: string) =>
      apiRequest<{ success: boolean; message?: string }>(
        `/api/pool/${encodeURIComponent(symbol)}`,
        { method: 'DELETE' },
      ),
    onSuccess: (res, symbol) => {
      pushToast(res.message || `已将 ${symbol} 移出选股池`, 'success');
      queryClient.invalidateQueries({ queryKey: ['funnel'] });
    },
    onError: (err: Error) => pushToast(`移出选股池失败：${err.message}`, 'error'),
  });

  const paperBuyMutation = useMutation({
    mutationFn: async ({ symbol, name }: { symbol: string; name: string }) =>
      apiRequest<{ success: boolean; realtime_price?: number }>('/api/paper/buy', {
        method: 'POST',
        body: JSON.stringify({ symbol, name, qty: 100 }),
      }),
    onSuccess: (res, vars) => {
      pushToast(`模拟买入 ${vars.name} 100股 @ ${fmtNum(res.realtime_price, 2)}`, 'success');
      queryClient.invalidateQueries({ queryKey: ['paper-summary'] });
      queryClient.invalidateQueries({ queryKey: ['paper-positions'] });
    },
    onError: (err: Error) => pushToast(`模拟买入失败：${err.message}`, 'error'),
  });

  const rulesByCat = useMemo(() => {
    const map: Record<string, StrategyRuleSpec[]> = {};
    for (const r of rules) {
      if (!map[r.category]) map[r.category] = [];
      map[r.category].push(r);
    }
    return map;
  }, [rules]);

  const enabledRuleSpecs = useMemo(() => {
    const enabledCodes = new Set((draft?.rules ?? []).filter((r) => r.enabled).map((r) => r.rule_code));
    return rules.filter((r) => enabledCodes.has(r.code));
  }, [draft?.rules, rules]);

  const enabledRulesCount = enabledRuleSpecs.length;
  const scanHits = scanSnapQuery.data?.hits ?? [];
  const funnel = funnelQuery.data;
  const historyDates = historyDatesQuery.data ?? [];

  const updateRuleEnabled = (code: string, enabled: boolean) => {
    setDraft((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        rules: prev.rules.map((r) => (r.rule_code === code ? { ...r, enabled } : r)),
      };
    });
  };

  const updateRuleParam = (code: string, key: string, value: number | boolean | string) => {
    setDraft((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        rules: prev.rules.map((r) =>
          r.rule_code === code ? { ...r, params: { ...r.params, [key]: value } } : r,
        ),
      };
    });
  };

  const renderPoolCard = (stock: StockCard, pool: PoolName) => (
    <div
      key={stock.symbol}
      onClick={() => openStockDrawer(stock.symbol, stock.name)}
      className="rounded border border-white/[0.07] bg-[#0C0F16] p-2.5 space-y-1.5 hover:border-[#3B82F6]/50 transition-colors cursor-pointer"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0 flex items-center gap-1.5">
          <span className="truncate text-xs font-semibold text-[#F1F5F9]">{stock.name}</span>
          <span className="num text-[11px] text-[#64748B]">{stock.symbol}</span>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <span className={`num text-xs font-medium ${chgTextClass(stock.pct_change)}`}>
            {fmtSignedPct(stock.pct_change)}
          </span>
          <span className="num rounded bg-[#3B82F6]/15 px-1.5 py-0.5 text-[11px] font-semibold text-[#93C5FD]">
            {fmtNum(stock.score, 1)}
          </span>
        </div>
      </div>

      {stock.concept_tags && stock.concept_tags.length > 0 && (
        <div className="flex flex-wrap gap-1">
          {stock.concept_tags.slice(0, 3).map((t) => (
            <span
              key={t.name}
              className="rounded bg-[#171D2A] px-1.5 py-0.2 text-[10px] text-[#94A3B8]"
            >
              {t.name}
            </span>
          ))}
        </div>
      )}

      {stock.reasons && stock.reasons.length > 0 && (
        <div className="text-[11px] text-[#94A3B8] line-clamp-2">
          {stock.reasons.slice(0, 2).join(' · ')}
        </div>
      )}

      {!historyDate && (
        <div className="flex items-center justify-between gap-1 pt-1 border-t border-white/[0.05]">
          <div className="flex items-center gap-1">
            {pool === 'candidate' && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  movePoolMutation.mutate({ symbol: stock.symbol, targetPool: 'focus' });
                }}
                className="inline-flex items-center gap-0.5 rounded bg-[#3B82F6]/15 border border-[#3B82F6]/35 px-2 py-0.5 text-[10.5px] text-[#93C5FD] hover:bg-[#3B82F6]/25 cursor-pointer"
              >
                晋升重点 <ArrowRight className="h-2.5 w-2.5" />
              </button>
            )}
            {pool === 'focus' && (
              <>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    movePoolMutation.mutate({ symbol: stock.symbol, targetPool: 'candidate' });
                  }}
                  className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
                >
                  退回候选
                </button>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    movePoolMutation.mutate({ symbol: stock.symbol, targetPool: 'buy' });
                  }}
                  className="inline-flex items-center gap-0.5 rounded bg-[#F59E0B]/15 border border-[#F59E0B]/35 px-2 py-0.5 text-[10.5px] text-[#F59E0B] hover:bg-[#F59E0B]/25 cursor-pointer"
                >
                  晋升买入 <ArrowRight className="h-2.5 w-2.5" />
                </button>
              </>
            )}
            {pool === 'buy' && (
              <>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    movePoolMutation.mutate({ symbol: stock.symbol, targetPool: 'focus' });
                  }}
                  className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
                >
                  降级重点
                </button>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    paperBuyMutation.mutate({ symbol: stock.symbol, name: stock.name });
                  }}
                  className="inline-flex items-center gap-1 rounded bg-[#F43F5E]/15 border border-[#F43F5E]/35 px-2 py-0.5 text-[10.5px] font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 cursor-pointer"
                >
                  <ShoppingCart className="h-2.5 w-2.5" /> 模拟买入
                </button>
              </>
            )}
          </div>

          <button
            type="button"
            title="移出选股池"
            onClick={(e) => {
              e.stopPropagation();
              removePoolMutation.mutate(stock.symbol);
            }}
            className="rounded p-1 text-[#64748B] hover:bg-[#F43F5E]/15 hover:text-[#F43F5E] cursor-pointer"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  );

  return (
    <div className="space-y-3">
      {/* Strategy Engine Control Panel */}
      <section className="terminal-panel p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="选择策略"
              value={selectedStrategyId ?? ''}
              onChange={(e) => setSelectedStrategyId(e.target.value || null)}
              className="rounded border border-white/[0.12] bg-[#0C0F16] px-2.5 py-1.5 text-xs font-medium text-[#F1F5F9] min-w-[200px]"
            >
              {strategies.map((s) => {
                const suffixes: string[] = [];
                if (s.is_default) suffixes.push('默认');
                if (s.is_builtin && !s.name.includes('内置')) suffixes.push('内置');
                return (
                  <option key={s.id ?? s.name} value={s.id ?? ''}>
                    {suffixes.length ? `${s.name} · ${suffixes.join('/')}` : s.name}
                  </option>
                );
              })}
              {!selectedStrategyId && <option value="">-- 未保存的新策略 --</option>}
            </select>

            <button
              type="button"
              disabled={rules.length === 0}
              onClick={() => {
                setSelectedStrategyId(null);
                setDraft({
                  id: null,
                  name: '新建自定义策略',
                  description: '',
                  is_builtin: false,
                  is_default: false,
                  rules: rules.map((spec) => ({
                    rule_code: spec.code,
                    enabled: false,
                    params: defaultParamsOf(spec),
                  })),
                });
                setRulesExpanded(true);
              }}
              className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1.5 text-xs text-[#94A3B8] hover:text-[#F1F5F9] disabled:opacity-40 cursor-pointer"
            >
              <Plus className="h-3.5 w-3.5" /> 新建
            </button>
            <button
              type="button"
              disabled={!draft}
              onClick={() => {
                if (!draft) return;
                setSelectedStrategyId(null);
                setDraft({
                  ...draft,
                  id: null,
                  name: `${draft.name} · 副本`,
                  is_builtin: false,
                  is_default: false,
                });
                setRulesExpanded(true);
              }}
              className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1.5 text-xs text-[#94A3B8] hover:text-[#F1F5F9] disabled:opacity-40 cursor-pointer"
            >
              <Copy className="h-3.5 w-3.5" /> 克隆
            </button>
            <button
              type="button"
              disabled={!draft || saveMutation.isPending}
              onClick={() => saveMutation.mutate()}
              className="inline-flex items-center gap-1 rounded bg-[#3B82F6]/20 border border-[#3B82F6]/45 px-2.5 py-1.5 text-xs font-medium text-[#93C5FD] hover:bg-[#3B82F6]/30 disabled:opacity-40 cursor-pointer"
            >
              <Save className="h-3.5 w-3.5" /> 保存
            </button>
            {draft?.id && !draft.is_default && (
              <button
                type="button"
                onClick={() => defaultMutation.mutate(draft.id!)}
                className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1.5 text-xs text-[#94A3B8] hover:text-[#F59E0B] cursor-pointer"
              >
                <Star className="h-3.5 w-3.5" /> 设默认
              </button>
            )}
            {draft?.id && !draft.is_builtin && (
              <button
                type="button"
                onClick={() => deleteMutation.mutate(draft.id!)}
                className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-1.5 text-xs text-[#94A3B8] hover:text-[#F43F5E] cursor-pointer"
              >
                <Trash2 className="h-3.5 w-3.5" /> 删除
              </button>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => setRulesExpanded((v) => !v)}
              className="rounded border border-white/[0.1] bg-[#171D2A] px-2.5 py-1.5 text-xs text-[#F1F5F9] hover:border-[#3B82F6]/50 cursor-pointer"
            >
              {rulesExpanded ? '收起规则编排' : `展开规则参数 (${enabledRulesCount}/${rules.length})`}
            </button>
            <button
              type="button"
              disabled={!draft?.id || scanMutation.isPending}
              onClick={() => draft?.id && scanMutation.mutate(draft.id)}
              className="inline-flex items-center gap-1.5 rounded bg-[#3B82F6] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
            >
              <Play className="h-3.5 w-3.5" />
              {scanMutation.isPending ? '扫描中...' : '全 A 股极速扫描'}
            </button>
            {/* Grouped Backtest Parameters + Trigger */}
            <div className="flex flex-wrap items-center gap-1.5 rounded border border-white/[0.08] bg-[#0C0F16] px-2 py-1 text-[11px] text-[#94A3B8]">
              <span className="text-[10.5px] font-medium text-[#64748B]">回测参数</span>
              <label className="flex items-center gap-1">
                <span>持有</span>
                <input
                  type="number"
                  min={1}
                  max={20}
                  value={btHoldDays}
                  onChange={(e) => setBtHoldDays(Number(e.target.value) || 3)}
                  className="num w-10 rounded border border-white/[0.1] bg-[#11151E] px-1 py-0.5 text-center text-[#F1F5F9]"
                />
                <span>天</span>
              </label>
              <label className="flex items-center gap-1">
                <span>止盈</span>
                <input
                  type="number"
                  value={btTpPct}
                  onChange={(e) => setBtTpPct(Number(e.target.value) || 8)}
                  className="num w-11 rounded border border-white/[0.1] bg-[#11151E] px-1 py-0.5 text-center text-[#F43F5E]"
                />
                <span>%</span>
              </label>
              <label className="flex items-center gap-1">
                <span>止损</span>
                <input
                  type="number"
                  value={btSlPct}
                  onChange={(e) => setBtSlPct(Number(e.target.value) || -5)}
                  className="num w-11 rounded border border-white/[0.1] bg-[#11151E] px-1 py-0.5 text-center text-[#10B981]"
                />
                <span>%</span>
              </label>
              <button
                type="button"
                disabled={!draft?.id || backtestMutation.isPending}
                onClick={() => draft?.id && backtestMutation.mutate(draft.id)}
                className="ml-1 inline-flex items-center gap-1 rounded border border-[#F59E0B]/40 bg-[#F59E0B]/12 px-2 py-0.5 text-xs font-medium text-[#F59E0B] hover:bg-[#F59E0B]/20 disabled:opacity-50 cursor-pointer"
              >
                <FlaskConical className="h-3 w-3" />
                {backtestMutation.isPending ? '回测中...' : '回测 180 天'}
              </button>
            </div>
          </div>
        </div>

        {/* Scan Meta & Active Rule Chips */}
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[#94A3B8] border-t border-white/[0.06] pt-2">
          <div>
            {scanStatusText ? (
              <span className="text-[#3B82F6] font-medium">{scanStatusText}</span>
            ) : scanSnapQuery.data?.generated_at ? (
              <span>
                最近扫描 <b className="num text-[#F1F5F9]">{scanSnapQuery.data.generated_at.replace('T', ' ').slice(0, 19)}</b>
                {' · '}扫描 <b className="num text-[#F1F5F9]">{fmtInt(scanSnapQuery.data.total_scanned)}</b> 只
                {' · '}命中 <b className="num text-[#F59E0B]">{fmtInt(scanSnapQuery.data.total_hits)}</b> 只
                {scanSnapQuery.data.elapsed_seconds != null && (
                  <> · 耗时 <b className="num text-[#10B981]">{fmtNum(scanSnapQuery.data.elapsed_seconds, 2)}s</b></>
                )}
              </span>
            ) : (
              <span>点击「全 A 股极速扫描」运行向量化策略引擎（5,000+ 股约 20ms）</span>
            )}
          </div>
          {enabledRuleSpecs.length > 0 && (
            <div className="flex flex-wrap items-center gap-1">
              <span className="text-[10.5px] text-[#64748B]">已启用规则：</span>
              {enabledRuleSpecs.slice(0, 5).map((r) => (
                <span
                  key={r.code}
                  className="rounded border border-[#3B82F6]/30 bg-[#3B82F6]/10 px-1.5 py-0.2 text-[10.5px] text-[#93C5FD]"
                >
                  {r.title}
                </span>
              ))}
              {enabledRuleSpecs.length > 5 && (
                <span className="text-[10.5px] text-[#64748B]">+{enabledRuleSpecs.length - 5}</span>
              )}
            </div>
          )}
        </div>

        {/* Collapsible AND Rule Visual Parameter Builder */}
        {rulesExpanded && draft && (
          <div className="border-t border-white/[0.07] pt-3 space-y-3">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
              <input
                type="text"
                value={draft.name}
                onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                placeholder="策略名称"
                className="rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9]"
              />
              <input
                type="text"
                value={draft.description}
                onChange={(e) => setDraft({ ...draft, description: e.target.value })}
                placeholder="策略逻辑描述（可选）"
                className="rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1.5 text-xs text-[#F1F5F9]"
              />
            </div>

            <div className="space-y-3 max-h-[340px] overflow-y-auto pr-1">
              {CAT_ORDER.filter((cat) => rulesByCat[cat]?.length).map((cat) => (
                <div key={cat} className="space-y-1.5">
                  <div className="text-[11px] font-semibold text-[#94A3B8]">
                    {CAT_LABELS[cat] || cat}
                  </div>
                  <div className="grid grid-cols-1 lg:grid-cols-2 gap-2">
                    {rulesByCat[cat].map((spec) => {
                      const cfg = draft.rules.find((r) => r.rule_code === spec.code) ?? {
                        rule_code: spec.code,
                        enabled: false,
                        params: defaultParamsOf(spec),
                      };
                      return (
                        <div
                          key={spec.code}
                          className={`rounded border p-2.5 space-y-2 ${
                            cfg.enabled
                              ? 'border-[#3B82F6]/45 bg-[#171D2A]/70'
                              : 'border-white/[0.06] bg-[#0C0F16]'
                          }`}
                        >
                          <label className="flex items-start gap-2 cursor-pointer">
                            <input
                              type="checkbox"
                              checked={cfg.enabled}
                              onChange={(e) => updateRuleEnabled(spec.code, e.target.checked)}
                              className="mt-0.5 accent-[#3B82F6]"
                            />
                            <div className="min-w-0">
                              <div className="text-xs font-medium text-[#F1F5F9]">{spec.title}</div>
                              {spec.description && (
                                <div className="text-[10.5px] text-[#64748B]">{spec.description}</div>
                              )}
                            </div>
                          </label>
                          {spec.params.length > 0 && (
                            <div className="flex flex-wrap gap-2 pl-5">
                              {spec.params.map((p) => {
                                const val = cfg.params[p.key] ?? p.default;
                                if (p.type === 'bool') {
                                  return (
                                    <label
                                      key={p.key}
                                      className="inline-flex items-center gap-1 text-[11px] text-[#94A3B8]"
                                    >
                                      <input
                                        type="checkbox"
                                        checked={Boolean(val)}
                                        onChange={(e) =>
                                          updateRuleParam(spec.code, p.key, e.target.checked)
                                        }
                                        className="accent-[#3B82F6]"
                                      />
                                      {p.label}
                                    </label>
                                  );
                                }
                                return (
                                  <label
                                    key={p.key}
                                    className="inline-flex items-center gap-1 text-[11px] text-[#94A3B8]"
                                  >
                                    <span>{p.label}</span>
                                    <input
                                      type={p.type === 'text' ? 'text' : 'number'}
                                      value={String(val)}
                                      step={p.step ?? 'any'}
                                      onChange={(e) => {
                                        const next =
                                          p.type === 'text'
                                            ? e.target.value
                                            : p.type === 'int'
                                              ? parseInt(e.target.value, 10) || 0
                                              : parseFloat(e.target.value) || 0;
                                        updateRuleParam(spec.code, p.key, next);
                                      }}
                                      className="num w-20 rounded border border-white/[0.1] bg-[#090B10] px-1.5 py-0.5 text-[11px] text-[#F1F5F9]"
                                    />
                                  </label>
                                );
                              })}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Backtest Result Summary */}
        {btResult && (
          <div className="rounded border border-[#F59E0B]/30 bg-[#0C0F16] p-3 space-y-2.5">
            <div className="flex items-center justify-between">
              <div className="text-xs font-semibold text-[#F1F5F9]">
                180 天回测结果 · {btResult.params?.strategy_name || draft?.name}
              </div>
              <button
                type="button"
                onClick={() => setBtResult(null)}
                className="text-[11px] text-[#64748B] hover:text-[#F1F5F9] cursor-pointer"
              >
                关闭
              </button>
            </div>
            <div className="grid grid-cols-3 sm:grid-cols-6 gap-2 text-xs">
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">总信号</div>
                <div className="num font-semibold text-[#F1F5F9]">{fmtInt(btResult.total_signals)}</div>
              </div>
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">胜 / 负</div>
                <div className="num font-semibold text-[#F1F5F9]">
                  {btResult.wins} / {btResult.losses}
                </div>
              </div>
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">胜率</div>
                <div className="num font-semibold text-[#3B82F6]">{fmtNum(btResult.hit_rate, 1)}%</div>
              </div>
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">累计收益</div>
                <div className={`num font-semibold ${chgTextClass(btResult.total_pnl_pct)}`}>
                  {fmtSignedPct(btResult.total_pnl_pct)}
                </div>
              </div>
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">最大回撤</div>
                <div className="num font-semibold text-[#10B981]">
                  {fmtNum(btResult.max_drawdown_pct, 2)}%
                </div>
              </div>
              <div className="rounded bg-[#11151E] p-2">
                <div className="text-[10px] text-[#64748B]">平均持有</div>
                <div className="num font-semibold text-[#F1F5F9]">
                  {fmtNum(btResult.avg_hold_days, 1)}d
                </div>
              </div>
            </div>
            {btResult.samples && btResult.samples.length > 0 && (
              <div className="max-h-[160px] overflow-auto rounded border border-white/[0.06]">
                <table className="terminal-table">
                  <thead>
                    <tr>
                      <th className="text-left">标的</th>
                      <th className="text-left">信号日</th>
                      <th className="text-right">持有</th>
                      <th className="text-right">收益率</th>
                      <th className="text-left">出场原因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {btResult.samples.slice(0, 12).map((s, idx) => (
                      <tr
                        key={`${s.symbol}-${s.signal_date}-${idx}`}
                        onClick={() => openStockDrawer(s.symbol, s.name)}
                        className="cursor-pointer"
                      >
                        <td className="text-xs">
                          <span className="num text-[#94A3B8] mr-1.5">{s.symbol}</span>
                          <span className="text-[#F1F5F9]">{s.name || ''}</span>
                        </td>
                        <td className="num text-[11px] text-[#94A3B8]">{s.signal_date}</td>
                        <td className="num text-right text-xs text-[#94A3B8]">{s.hold_days}d</td>
                        <td className={`num text-right text-xs font-medium ${chgTextClass(s.pnl_pct)}`}>
                          {fmtSignedPct(s.pnl_pct)}
                        </td>
                        <td className="text-[11px] text-[#94A3B8]">{s.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>

      {/* Unified 3-Pool Workflow + Historical Archive Switcher */}
      <section className="space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2 px-0.5">
          <div className="flex items-center gap-2 text-xs">
            <span className="font-semibold text-[#F1F5F9]">三池漏斗协同工作流</span>
            <span className="num text-[#64748B]">
              交易日：{funnel?.trade_date || '--'}
            </span>
            {historyDate && (
              <span className="rounded bg-[#F59E0B]/15 px-1.5 py-0.5 text-[10.5px] text-[#F59E0B]">
                历史快照只读模式
              </span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <Calendar className="h-3.5 w-3.5 text-[#64748B]" strokeWidth={1.5} />
            <select
              aria-label="切换三池历史归档日期"
              value={historyDate}
              onChange={(e) => setHistoryDate(e.target.value)}
              className="num rounded border border-white/[0.1] bg-[#11151E] px-2 py-1 text-xs text-[#F1F5F9]"
            >
              <option value="">最新实时三池</option>
              {historyDates.map((d) => (
                <option key={d} value={d}>
                  归档快照 · {d}
                </option>
              ))}
            </select>
          </div>
        </div>

        {funnelQuery.isLoading ? (
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
            <SkeletonCard lines={6} />
            <SkeletonCard lines={6} />
            <SkeletonCard lines={6} />
          </div>
        ) : funnelQuery.isError ? (
          <ErrorBlock
            title="三池数据加载失败"
            message={(funnelQuery.error as Error).message}
            onRetry={() => funnelQuery.refetch()}
          />
        ) : (
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
            {/* Column 1: Composite Candidate Pool (Strategy Hits + System Candidates) */}
            <div className="terminal-panel p-3 flex flex-col gap-2.5">
              <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#3B82F6]" />
                  <h3 className="text-xs font-semibold text-[#F1F5F9]">复合候选池</h3>
                </div>
                <span className="num text-[11px] text-[#94A3B8]">
                  策略命中 {scanHits.length} + 系统 {(funnel?.pools?.candidate ?? []).length}
                </span>
              </div>

              <div className="space-y-2 max-h-[540px] overflow-y-auto pr-0.5">
                {!historyDate && scanHits.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-[10.5px] font-medium text-[#3B82F6] px-0.5">
                      策略最新命中 ({scanHits.length})
                    </div>
                    {scanHits.slice(0, 30).map((hit) => (
                      <div
                        key={`hit-${hit.symbol}`}
                        onClick={() => openStockDrawer(hit.symbol, hit.name)}
                        className="rounded border border-[#3B82F6]/25 bg-[#0C0F16] p-2 space-y-1.5 hover:border-[#3B82F6]/60 cursor-pointer"
                      >
                        <div className="flex items-center justify-between">
                          <div className="flex items-center gap-1.5 min-w-0">
                            <span className="truncate text-xs font-medium text-[#F1F5F9]">
                              {hit.name || hit.symbol}
                            </span>
                            <span className="num text-[11px] text-[#64748B]">{hit.symbol}</span>
                          </div>
                          <span
                            className={`num text-xs font-medium ${chgTextClass(
                              hit.pct_change ?? hit.change_pct,
                            )}`}
                          >
                            {fmtSignedPct(hit.pct_change ?? hit.change_pct)}
                          </span>
                        </div>
                        <div className="flex items-center justify-between">
                          <span className="num text-[11px] text-[#64748B]">
                            收 {fmtNum(hit.close, 2)} · 量比 {fmtNum(hit.volume_ratio, 2)}
                          </span>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              enrollMutation.mutate({ symbol: hit.symbol, name: hit.name });
                            }}
                            className="inline-flex items-center gap-0.5 rounded bg-[#3B82F6]/18 border border-[#3B82F6]/40 px-2 py-0.5 text-[10.5px] text-[#93C5FD] hover:bg-[#3B82F6]/30 cursor-pointer"
                          >
                            入重点池 <ArrowRight className="h-2.5 w-2.5" />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}

                {(funnel?.pools?.candidate ?? []).length > 0 && (
                  <div className="space-y-1.5">
                    <div className="text-[10.5px] font-medium text-[#94A3B8] px-0.5">
                      系统候选 ({(funnel?.pools?.candidate ?? []).length})
                    </div>
                    {(funnel?.pools?.candidate ?? []).map((st) => renderPoolCard(st, 'candidate'))}
                  </div>
                )}

                {scanHits.length === 0 && (funnel?.pools?.candidate ?? []).length === 0 && (
                  <div className="flex flex-col items-center justify-center gap-2.5 rounded border border-dashed border-white/[0.08] bg-[#0C0F16]/60 py-10 px-4 text-center">
                    <div className="text-xs font-medium text-[#94A3B8]">
                      当前交易日暂无策略命中或候选标的
                    </div>
                    {!historyDate && draft?.id && (
                      <button
                        type="button"
                        disabled={scanMutation.isPending}
                        onClick={() => scanMutation.mutate(draft.id!)}
                        className="inline-flex items-center gap-1.5 rounded bg-[#3B82F6] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
                      >
                        <Play className="h-3.5 w-3.5" />
                        全 A 股极速扫描（~20ms）
                      </button>
                    )}
                  </div>
                )}
              </div>
            </div>

            {/* Column 2: Focus Pool */}
            <div className="terminal-panel p-3 flex flex-col gap-2.5">
              <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#F59E0B]" />
                  <h3 className="text-xs font-semibold text-[#F1F5F9]">重点关注池</h3>
                </div>
                <span className="num text-[11px] text-[#F59E0B]">
                  {(funnel?.pools?.focus ?? []).length} 只
                </span>
              </div>
              <div className="space-y-2 max-h-[540px] overflow-y-auto pr-0.5">
                {(funnel?.pools?.focus ?? []).length > 0 ? (
                  (funnel?.pools?.focus ?? []).map((st) => renderPoolCard(st, 'focus'))
                ) : (
                  <div className="py-10 text-center text-xs text-[#64748B]">
                    从候选池晋升标的至重点跟踪
                  </div>
                )}
              </div>
            </div>

            {/* Column 3: Buy Pool */}
            <div className="terminal-panel p-3 flex flex-col gap-2.5">
              <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
                <div className="flex items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[#F43F5E]" />
                  <h3 className="text-xs font-semibold text-[#F1F5F9]">买入执行池</h3>
                </div>
                <span className="num text-[11px] text-[#F43F5E]">
                  {(funnel?.pools?.buy ?? []).length} 只
                </span>
              </div>
              <div className="space-y-2 max-h-[540px] overflow-y-auto pr-0.5">
                {(funnel?.pools?.buy ?? []).length > 0 ? (
                  (funnel?.pools?.buy ?? []).map((st) => renderPoolCard(st, 'buy'))
                ) : (
                  <div className="py-10 text-center text-xs text-[#64748B]">
                    严控买入池数量，由重点池精选晋升
                  </div>
                )}
              </div>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
