import { useTerminal } from '@/context/TerminalContext';
import { chgTextClass, fmtSignedPct } from '@/lib/format';

interface StockBadgeProps {
  symbol: string;
  name?: string | null;
  pctChg?: number | null;
  extra?: string;
  compact?: boolean;
}

export function StockBadge({
  symbol,
  name,
  pctChg,
  extra,
  compact = false,
}: StockBadgeProps) {
  const { openStockDrawer } = useTerminal();

  return (
    <button
      type="button"
      onClick={(e) => {
        e.stopPropagation();
        openStockDrawer(symbol, name ?? undefined);
      }}
      title={`查看 ${name || symbol} (${symbol}) 360° 档案`}
      className={`inline-flex items-center gap-1.5 rounded border border-white/[0.08] bg-[#171D2A] text-left transition-colors hover:border-[#3B82F6]/60 hover:bg-[#1E2638] cursor-pointer ${
        compact ? 'px-1.5 py-0.5 text-[11px]' : 'px-2 py-1 text-xs'
      }`}
    >
      <span className="num text-[#94A3B8]">{symbol}</span>
      {name && <span className="font-medium text-[#F1F5F9]">{name}</span>}
      {pctChg !== undefined && pctChg !== null && (
        <span className={`num font-medium ${chgTextClass(pctChg)}`}>
          {fmtSignedPct(pctChg)}
        </span>
      )}
      {extra && (
        <span className="rounded bg-[#F59E0B]/15 px-1 py-0.2 text-[10px] font-medium text-[#F59E0B]">
          {extra}
        </span>
      )}
    </button>
  );
}
