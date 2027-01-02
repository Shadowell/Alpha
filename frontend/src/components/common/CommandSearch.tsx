import { useEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowRight, CornerDownLeft, Search, X } from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest } from '@/lib/api';
import { chgTextClass, fmtNum, fmtSignedPct } from '@/lib/format';
import type { HotStockItem, StockSearchItem, StockSearchResponse } from '@/lib/types';

function HighlightText({ text, keyword }: { text: string; keyword: string }) {
  const q = keyword.trim();
  if (!q) return <>{text}</>;
  const idx = text.toLowerCase().indexOf(q.toLowerCase());
  if (idx < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, idx)}
      <span className="text-[#60A5FA] font-semibold bg-[#3B82F6]/15 rounded-xs px-0.5">
        {text.slice(idx, idx + q.length)}
      </span>
      {text.slice(idx + q.length)}
    </>
  );
}

export function CommandSearch() {
  const { commandOpen, setCommandOpen, openStockDrawer } = useTerminal();
  const queryClient = useQueryClient();
  const [query, setQuery] = useState('');
  const [debounced, setDebounced] = useState('');
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (commandOpen) {
      setQuery('');
      setDebounced('');
      setSelectedIndex(0);
      window.setTimeout(() => inputRef.current?.focus(), 10);
    }
  }, [commandOpen]);

  useEffect(() => {
    const t = window.setTimeout(() => setDebounced(query.trim()), 160);
    return () => window.clearTimeout(t);
  }, [query]);

  const searchQuery = useQuery({
    queryKey: ['stocks-search', debounced],
    queryFn: () =>
      apiRequest<StockSearchResponse>(
        `/api/stocks/search?q=${encodeURIComponent(debounced)}&limit=20`,
      ),
    enabled: commandOpen && debounced.length > 0,
    staleTime: 30_000,
    retry: false,
  });

  // Fallback quick-pick list from cached hot stocks when input is empty
  const cachedHotStocks = useMemo<StockSearchItem[]>(() => {
    const overview = queryClient.getQueryData<{
      hot_stocks?: { items?: HotStockItem[] };
    }>(['dashboard-overview']);
    const fallbackHot = queryClient.getQueryData<{ items?: HotStockItem[] }>(['hot-stocks']);
    const source = overview?.hot_stocks?.items ?? fallbackHot?.items ?? [];
    return source.slice(0, 12).map((s) => ({
      symbol: s.symbol,
      name: s.name,
      close: s.latest_price,
      pct_chg: s.change_pct,
    }));
  }, [queryClient, commandOpen]);

  const items: StockSearchItem[] = useMemo(() => {
    if (debounced.length === 0) return cachedHotStocks;
    const remote = searchQuery.data?.items ?? [];
    if (remote.length > 0) return remote;
    // If query is 6 digits and backend returned nothing / degraded, offer direct jump
    if (/^\d{6}$/.test(debounced)) {
      return [{ symbol: debounced, name: '直达个股 360° 档案' }];
    }
    // Local fuzzy fallback on cached hot stocks
    const q = debounced.toLowerCase();
    return cachedHotStocks.filter(
      (s) => s.symbol.includes(q) || s.name.toLowerCase().includes(q),
    );
  }, [debounced, searchQuery.data, cachedHotStocks]);

  useEffect(() => {
    setSelectedIndex(0);
  }, [items.length, debounced]);

  if (!commandOpen) return null;

  const pick = (item: StockSearchItem) => {
    setCommandOpen(false);
    openStockDrawer(item.symbol, item.name === '直达个股 360° 档案' ? undefined : item.name);
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="全局股票搜索"
      onClick={() => setCommandOpen(false)}
      className="fixed inset-0 z-[70] flex items-start justify-center bg-black/65 backdrop-blur-sm pt-[12vh] px-4"
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="w-full max-w-[560px] overflow-hidden rounded-lg border border-white/[0.12] bg-[#11151E] shadow-2xl shadow-black/80"
      >
        {/* Search Input Row */}
        <div className="flex items-center gap-2.5 border-b border-white/[0.08] bg-[#0C0F16] px-3.5 py-2.5 transition-colors focus-within:border-[#3B82F6]/65 focus-within:ring-1 focus-within:ring-[#3B82F6]/25">
          <Search className="h-4 w-4 shrink-0 text-[#3B82F6]" strokeWidth={1.5} />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'ArrowDown') {
                e.preventDefault();
                setSelectedIndex((i) => Math.min(i + 1, Math.max(0, items.length - 1)));
              } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                setSelectedIndex((i) => Math.max(0, i - 1));
              } else if (e.key === 'Enter' && items[selectedIndex]) {
                e.preventDefault();
                pick(items[selectedIndex]);
              }
            }}
            placeholder="输入 6 位股票代码或中文名称（如 600519、贵州茅台）..."
            className="flex-1 bg-transparent text-[13px] text-[#F1F5F9] placeholder-[#64748B] outline-none focus:outline-none focus-visible:outline-none"
          />
          {query && (
            <button
              type="button"
              onClick={() => setQuery('')}
              aria-label="清空"
              className="text-[#64748B] hover:text-[#F1F5F9] cursor-pointer"
            >
              <X className="h-3.5 w-3.5" strokeWidth={1.5} />
            </button>
          )}
          <kbd className="num rounded border border-white/[0.1] bg-[#11151E] px-1.5 py-0.5 text-[10px] text-[#64748B]">
            ESC
          </kbd>
        </div>

        {/* Results List */}
        <div className="max-h-[380px] overflow-y-auto py-1.5">
          <div className="px-3.5 py-1 text-[10.5px] font-medium text-[#64748B] flex items-center justify-between">
            <span>
              {debounced ? `搜索结果（${items.length}）` : '热门标的快捷直达'}
            </span>
            {searchQuery.isFetching && <span className="text-[#3B82F6]">检索中...</span>}
          </div>

          {items.length === 0 ? (
            <div className="px-4 py-8 text-center text-xs text-[#64748B]">
              {debounced ? `未匹配到「${debounced}」，可直接输入 6 位代码直达 K 线档案` : '输入股票代码或名称开始检索'}
            </div>
          ) : (
            <ul role="listbox" className="divide-y divide-white/[0.03]">
              {items.map((item, idx) => {
                const active = idx === selectedIndex;
                return (
                  <li key={`${item.symbol}-${idx}`} role="option" aria-selected={active}>
                    <button
                      type="button"
                      onMouseEnter={() => setSelectedIndex(idx)}
                      onClick={() => pick(item)}
                      className={`flex w-full items-center justify-between gap-3 px-3.5 py-2 text-left transition-colors cursor-pointer ${
                        active ? 'bg-[#3B82F6]/15 text-[#F1F5F9]' : 'text-[#F1F5F9] hover:bg-white/[0.03]'
                      }`}
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <span className="num rounded bg-[#0C0F16] border border-white/[0.07] px-1.5 py-0.5 text-[11px] font-medium text-[#94A3B8]">
                          <HighlightText text={item.symbol} keyword={debounced} />
                        </span>
                        <span className="truncate text-[13px] font-medium">
                          <HighlightText text={item.name} keyword={debounced} />
                        </span>
                        {item.trade_date && (
                          <span className="num hidden sm:inline text-[10.5px] text-[#64748B]">
                            {item.trade_date}
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-3 shrink-0">
                        {item.close !== undefined && item.close !== null && (
                          <span className="num text-xs text-[#F1F5F9] w-16 text-right">
                            {fmtNum(item.close, 2)}
                          </span>
                        )}
                        {item.pct_chg !== undefined && item.pct_chg !== null && (
                          <span
                            className={`num text-xs font-medium w-16 text-right ${chgTextClass(
                              item.pct_chg,
                            )}`}
                          >
                            {fmtSignedPct(item.pct_chg)}
                          </span>
                        )}
                        {item.amount_yi !== undefined && item.amount_yi !== null && (
                          <span className="num hidden sm:inline text-[11px] text-[#64748B] w-16 text-right">
                            {fmtNum(item.amount_yi, 1)}亿
                          </span>
                        )}
                        <ArrowRight className="h-3.5 w-3.5 text-[#64748B]" strokeWidth={1.5} />
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {/* Footer Hints */}
        <div className="flex items-center justify-between border-t border-white/[0.07] bg-[#0C0F16] px-3.5 py-1.5 text-[10.5px] text-[#64748B]">
          <span className="flex items-center gap-2">
            <span className="inline-flex items-center gap-1">
              <kbd className="num rounded border border-white/[0.08] px-1">↑↓</kbd> 选择
            </span>
            <span className="inline-flex items-center gap-1">
              <CornerDownLeft className="h-3 w-3" strokeWidth={1.5} /> 打开个股 360° 抽屉
            </span>
          </span>
          <span>覆盖全 A 股本地行情库</span>
        </div>
      </div>
    </div>
  );
}
