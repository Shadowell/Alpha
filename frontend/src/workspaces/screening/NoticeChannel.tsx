import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRight, ExternalLink, Play, ShoppingCart, Tag } from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import { fmtNum, safeUrl } from '@/lib/format';
import type { NoticeFunnelResponse, NoticeItem, PoolName } from '@/lib/types';

export function NoticeChannel() {
  const { openStockDrawer, pushToast } = useTerminal();
  const queryClient = useQueryClient();
  const [activeKeywords, setActiveKeywords] = useState<string[]>([]);
  const [screenLimit, setScreenLimit] = useState(15);

  const keywordsQuery = useQuery({
    queryKey: ['notice-keywords'],
    queryFn: () =>
      apiRequest<{ keywords: Array<{ tag: string; weight: number }> }>('/api/notice/keywords'),
    staleTime: 10 * 60_000,
  });

  const funnelQuery = useQuery({
    queryKey: ['notice-funnel'],
    queryFn: () => apiRequest<NoticeFunnelResponse>('/api/notice/funnel'),
    staleTime: 30_000,
  });

  const screenMutation = useMutation({
    mutationFn: () => {
      const qs = new URLSearchParams({ limit: String(screenLimit) });
      if (activeKeywords.length > 0) qs.set('keywords', activeKeywords.join(','));
      return apiRequest(`/api/jobs/notice-screen?${qs.toString()}`, { method: 'POST' });
    },
    onSuccess: () => {
      pushToast('公告选股筛选完成', 'success');
      queryClient.invalidateQueries({ queryKey: ['notice-funnel'] });
    },
    onError: (err: Error) => pushToast(`公告筛选失败：${err.message}`, 'error'),
  });

  const moveMutation = useMutation({
    mutationFn: ({ symbol, targetPool }: { symbol: string; targetPool: PoolName }) =>
      apiRequest('/api/notice/pool/move', {
        method: 'POST',
        body: JSON.stringify({ symbol, target_pool: targetPool }),
      }),
    onSuccess: () => {
      pushToast('公告池迁移成功', 'success');
      queryClient.invalidateQueries({ queryKey: ['notice-funnel'] });
    },
    onError: (err: Error) => pushToast(`迁移失败：${err.message}`, 'error'),
  });

  const paperBuyMutation = useMutation({
    mutationFn: ({ symbol, name }: { symbol: string; name: string }) =>
      apiRequest<{ realtime_price?: number }>('/api/paper/buy', {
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

  const toggleKeyword = (tag: string) => {
    setActiveKeywords((prev) =>
      prev.includes(tag) ? prev.filter((k) => k !== tag) : [...prev, tag],
    );
  };

  const filteredPools = useMemo(() => {
    const raw = funnelQuery.data?.pools ?? { candidate: [], focus: [], buy: [] };
    if (activeKeywords.length === 0) return raw;
    const match = (item: NoticeItem) => {
      const hay = `${item.title} ${item.reason || ''}`.toLowerCase();
      return activeKeywords.some((kw) => hay.includes(kw.toLowerCase()));
    };
    return {
      candidate: (raw.candidate ?? []).filter(match),
      focus: (raw.focus ?? []).filter(match),
      buy: (raw.buy ?? []).filter(match),
    };
  }, [funnelQuery.data?.pools, activeKeywords]);

  if (funnelQuery.isLoading) {
    return (
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        <SkeletonCard lines={6} />
        <SkeletonCard lines={6} />
        <SkeletonCard lines={6} />
      </div>
    );
  }

  if (funnelQuery.isError) {
    return (
      <ErrorBlock
        title="公告驱动数据加载失败"
        message={(funnelQuery.error as Error).message}
        onRetry={() => funnelQuery.refetch()}
      />
    );
  }

  const keywords = keywordsQuery.data?.keywords ?? [];
  const nf = funnelQuery.data;

  const renderNoticeCard = (item: NoticeItem, pool: PoolName) => {
    const href = safeUrl(item.url);
    return (
      <div
        key={`${item.symbol}-${item.notice_date}`}
        onClick={() => openStockDrawer(item.symbol, item.name)}
        className="rounded border border-white/[0.07] bg-[#0C0F16] p-2.5 space-y-1.5 hover:border-[#3B82F6]/55 transition-colors cursor-pointer"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <span className="truncate text-xs font-semibold text-[#F1F5F9]">{item.name}</span>
            <span className="num text-[11px] text-[#64748B]">{item.symbol}</span>
          </div>
          <span className="num rounded bg-[#3B82F6]/15 px-1.5 py-0.5 text-[11px] font-semibold text-[#93C5FD]">
            {fmtNum(item.score, 1)}
          </span>
        </div>

        <div className="text-xs text-[#F1F5F9] leading-snug line-clamp-2">{item.title}</div>
        <div className="flex items-center justify-between text-[10.5px] text-[#64748B]">
          <span>
            {item.notice_type} · {item.notice_date}
          </span>
          {href && (
            <a
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              className="inline-flex items-center gap-0.5 text-[#3B82F6] hover:underline"
            >
              原文 <ExternalLink className="h-2.5 w-2.5" />
            </a>
          )}
        </div>

        {item.reason && (
          <div className="text-[11px] text-[#94A3B8] line-clamp-2">逻辑：{item.reason}</div>
        )}
        {item.risk && (
          <div className="text-[11px] text-[#F59E0B]/85 line-clamp-1">风险：{item.risk}</div>
        )}

        <div className="flex items-center gap-1.5 pt-1 border-t border-white/[0.05]">
          {pool === 'candidate' && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                moveMutation.mutate({ symbol: item.symbol, targetPool: 'focus' });
              }}
              className="inline-flex items-center gap-0.5 rounded bg-[#3B82F6]/15 border border-[#3B82F6]/35 px-2 py-0.5 text-[10.5px] text-[#93C5FD] cursor-pointer"
            >
              加入重点 <ArrowRight className="h-2.5 w-2.5" />
            </button>
          )}
          {pool === 'focus' && (
            <>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  moveMutation.mutate({ symbol: item.symbol, targetPool: 'candidate' });
                }}
                className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] cursor-pointer"
              >
                移回候选
              </button>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  moveMutation.mutate({ symbol: item.symbol, targetPool: 'buy' });
                }}
                className="inline-flex items-center gap-0.5 rounded bg-[#F59E0B]/15 border border-[#F59E0B]/35 px-2 py-0.5 text-[10.5px] text-[#F59E0B] cursor-pointer"
              >
                加入买入 <ArrowRight className="h-2.5 w-2.5" />
              </button>
            </>
          )}
          {pool === 'buy' && (
            <>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  moveMutation.mutate({ symbol: item.symbol, targetPool: 'focus' });
                }}
                className="rounded border border-white/[0.09] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8] cursor-pointer"
              >
                降级重点
              </button>
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  paperBuyMutation.mutate({ symbol: item.symbol, name: item.name });
                }}
                className="inline-flex items-center gap-1 rounded bg-[#F43F5E]/15 border border-[#F43F5E]/35 px-2 py-0.5 text-[10.5px] text-[#FDA4AF] cursor-pointer"
              >
                <ShoppingCart className="h-2.5 w-2.5" /> 模拟买入
              </button>
            </>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-3">
      {/* Keyword Filter & Trigger Header */}
      <section className="terminal-panel p-3.5 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5 text-xs">
            <Tag className="h-3.5 w-3.5 text-[#3B82F6]" strokeWidth={1.5} />
            <span className="font-medium text-[#F1F5F9]">利好公告关键词过滤</span>
            <span className="text-[#94A3B8]">
              评分引擎：{nf?.source === 'llm' ? 'AI 智能评分' : '规则打分'} · AI{' '}
              {nf?.llm_enabled ? '已启用' : '未启用'}
            </span>
          </div>

          <div className="flex items-center gap-2">
            <label className="inline-flex items-center gap-1 text-xs text-[#94A3B8]">
              <span>筛选数</span>
              <input
                type="number"
                min={5}
                max={100}
                value={screenLimit}
                onChange={(e) => setScreenLimit(Math.max(5, parseInt(e.target.value, 10) || 15))}
                className="num w-14 rounded border border-white/[0.1] bg-[#0C0F16] px-1.5 py-1 text-center text-xs text-[#F1F5F9]"
              />
            </label>
            <button
              type="button"
              disabled={screenMutation.isPending}
              onClick={() => screenMutation.mutate()}
              className="inline-flex items-center gap-1.5 rounded bg-[#3B82F6] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
            >
              <Play className="h-3.5 w-3.5" />
              {screenMutation.isPending ? '筛选中...' : '运行公告筛选'}
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => setActiveKeywords([])}
            className={`rounded border px-2.5 py-0.5 text-[11px] font-medium transition-colors cursor-pointer ${
              activeKeywords.length === 0
                ? 'border-[#3B82F6] bg-[#3B82F6]/20 text-[#93C5FD]'
                : 'border-white/[0.08] bg-[#0C0F16] text-[#94A3B8] hover:text-[#F1F5F9]'
            }`}
          >
            全部
          </button>
          {keywords.map((kw) => {
            const active = activeKeywords.includes(kw.tag);
            return (
              <button
                key={kw.tag}
                type="button"
                aria-pressed={active}
                onClick={() => toggleKeyword(kw.tag)}
                className={`rounded border px-2.5 py-0.5 text-[11px] transition-colors cursor-pointer ${
                  active
                    ? 'border-[#3B82F6] bg-[#3B82F6]/25 text-[#F1F5F9] font-medium shadow-xs'
                    : 'border-white/[0.08] bg-[#0C0F16] text-[#94A3B8] hover:border-white/[0.18] hover:text-[#F1F5F9]'
                }`}
              >
                {kw.tag}
              </button>
            );
          })}
          {activeKeywords.length > 0 && (
            <span className="text-[11px] text-[#3B82F6] pl-1">
              已选 {activeKeywords.length} 项过滤
            </span>
          )}
        </div>
      </section>

      {/* 3-Pool Notice Kanban */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        {(
          [
            ['candidate', '公告候选池', '#3B82F6', filteredPools.candidate],
            ['focus', '公告重点池', '#F59E0B', filteredPools.focus],
            ['buy', '公告买入池', '#F43F5E', filteredPools.buy],
          ] as Array<[PoolName, string, string, NoticeItem[]]>
        ).map(([poolKey, title, dot, list]) => (
          <div key={poolKey} className="terminal-panel p-3 space-y-2.5">
            <div className="flex items-center justify-between border-b border-white/[0.06] pb-2">
              <div className="flex items-center gap-2">
                <span className="h-2 w-2 rounded-full" style={{ backgroundColor: dot }} />
                <h3 className="text-xs font-semibold text-[#F1F5F9]">{title}</h3>
              </div>
              <span className="num text-[11px] text-[#94A3B8]">{list.length} 条</span>
            </div>
            <div className="space-y-2 max-h-[540px] overflow-y-auto pr-0.5">
              {list.length > 0 ? (
                list.map((item) => renderNoticeCard(item, poolKey))
              ) : (
                <div className="flex flex-col items-center justify-center gap-2 rounded border border-dashed border-white/[0.07] bg-[#0C0F16]/60 py-10 px-4 text-center">
                  <div className="text-xs text-[#94A3B8]">
                    {activeKeywords.length > 0 ? '当前关键词下无匹配公告' : '暂无公告标的'}
                  </div>
                  {poolKey === 'candidate' && activeKeywords.length === 0 && (
                    <button
                      type="button"
                      disabled={screenMutation.isPending}
                      onClick={() => screenMutation.mutate()}
                      className="inline-flex items-center gap-1 rounded border border-[#3B82F6]/40 bg-[#3B82F6]/15 px-2.5 py-1 text-[11px] font-medium text-[#93C5FD] hover:bg-[#3B82F6]/25 cursor-pointer"
                    >
                      <Play className="h-3 w-3" /> 立即运行公告筛选
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
