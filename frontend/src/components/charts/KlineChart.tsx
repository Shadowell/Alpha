import { useEffect, useMemo, useRef, useState } from 'react';
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  createChart,
  type IChartApi,
  type Time,
} from 'lightweight-charts';
import { chgTextClass, fmtNum, fmtSignedPct, fmtVolume } from '@/lib/format';
import type { StockKlineBar } from '@/lib/types';

interface KlineChartProps {
  bars: StockKlineBar[];
  height?: number;
}

type MaKey = 'ma5' | 'ma10' | 'ma20' | 'ma60';

const MA_CONFIG: Array<{ key: MaKey; label: string; period: number; color: string }> = [
  { key: 'ma5', label: 'MA5', period: 5, color: '#F59E0B' },
  { key: 'ma10', label: 'MA10', period: 10, color: '#38BDF8' },
  { key: 'ma20', label: 'MA20', period: 20, color: '#A78BFA' },
  { key: 'ma60', label: 'MA60', period: 60, color: '#94A3B8' },
];

function computeFallbackMa(bars: StockKlineBar[], period: number): Array<number | null> {
  const out: Array<number | null> = [];
  let sum = 0;
  for (let i = 0; i < bars.length; i++) {
    sum += bars[i].close;
    if (i >= period) sum -= bars[i - period].close;
    out.push(i >= period - 1 ? Number((sum / period).toFixed(3)) : null);
  }
  return out;
}

export function KlineChart({ bars, height = 310 }: KlineChartProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const [visibleMa, setVisibleMa] = useState<Record<MaKey, boolean>>({
    ma5: true,
    ma10: true,
    ma20: true,
    ma60: false,
  });

  // Sort ascending & deduplicate by date for TradingView Lightweight Charts
  const cleanBars = useMemo(() => {
    const map = new Map<string, StockKlineBar>();
    for (const b of bars) {
      if (!b.date) continue;
      const d = b.date.slice(0, 10);
      if (Number.isFinite(b.open) && Number.isFinite(b.close)) {
        map.set(d, { ...b, date: d });
      }
    }
    return Array.from(map.values()).sort((a, b) => a.date.localeCompare(b.date));
  }, [bars]);

  const enrichedBars = useMemo(() => {
    const fb5 = computeFallbackMa(cleanBars, 5);
    const fb10 = computeFallbackMa(cleanBars, 10);
    const fb20 = computeFallbackMa(cleanBars, 20);
    const fb60 = computeFallbackMa(cleanBars, 60);
    return cleanBars.map((b, i) => {
      const prevClose = i > 0 ? cleanBars[i - 1].close : b.open;
      const computedPct = prevClose > 0 ? ((b.close - prevClose) / prevClose) * 100 : 0;
      return {
        ...b,
        pct_chg: b.pct_chg ?? Number(computedPct.toFixed(2)),
        ma5: b.ma5 ?? fb5[i],
        ma10: b.ma10 ?? fb10[i],
        ma20: b.ma20 ?? fb20[i],
        ma60: b.ma60 ?? fb60[i],
      };
    });
  }, [cleanBars]);

  const [hovered, setHovered] = useState<(typeof enrichedBars)[number] | null>(null);
  const displayBar = hovered ?? (enrichedBars.length ? enrichedBars[enrichedBars.length - 1] : null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || enrichedBars.length === 0) return;

    const chart = createChart(el, {
      height,
      width: el.clientWidth,
      layout: {
        attributionLogo: false,
        background: { type: ColorType.Solid, color: '#0C0F16' },
        textColor: '#94A3B8',
        fontFamily: '"JetBrains Mono", monospace',
        fontSize: 11,
      },
      grid: {
        vertLines: { color: 'rgba(255,255,255,0.04)' },
        horzLines: { color: 'rgba(255,255,255,0.04)' },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: 'rgba(148,163,184,0.35)', width: 1, style: 2, labelBackgroundColor: '#1E2638' },
        horzLine: { color: 'rgba(148,163,184,0.35)', width: 1, style: 2, labelBackgroundColor: '#1E2638' },
      },
      rightPriceScale: {
        borderVisible: false,
        scaleMargins: { top: 0.08, bottom: 0.24 },
      },
      timeScale: {
        borderColor: 'rgba(255,255,255,0.07)',
        timeVisible: false,
        rightOffset: 4,
        fixLeftEdge: true,
        fixRightEdge: false,
      },
    });
    chartRef.current = chart;

    // A-share convention: rose red up (#F43F5E), emerald down (#10B981)
    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: '#F43F5E',
      downColor: '#10B981',
      borderVisible: false,
      wickUpColor: '#F43F5E',
      wickDownColor: '#10B981',
    });

    candleSeries.setData(
      enrichedBars.map((b) => ({
        time: b.date as Time,
        open: b.open,
        high: b.high,
        low: b.low,
        close: b.close,
      })),
    );

    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: 'volume' },
      priceScaleId: 'volume',
      lastValueVisible: false,
      priceLineVisible: false,
    });
    chart.priceScale('volume').applyOptions({
      scaleMargins: { top: 0.78, bottom: 0 },
    });
    volumeSeries.setData(
      enrichedBars.map((b) => ({
        time: b.date as Time,
        value: b.volume,
        color: b.close >= b.open ? 'rgba(244,63,94,0.38)' : 'rgba(16,185,129,0.38)',
      })),
    );

    for (const ma of MA_CONFIG) {
      if (!visibleMa[ma.key]) continue;
      const lineSeries = chart.addSeries(LineSeries, {
        color: ma.color,
        lineWidth: 1,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
      });
      const pts = enrichedBars
        .filter((b) => b[ma.key] !== null && b[ma.key] !== undefined)
        .map((b) => ({ time: b.date as Time, value: Number(b[ma.key]) }));
      if (pts.length) lineSeries.setData(pts);
    }

    const barMap = new Map(enrichedBars.map((b) => [b.date, b]));
    chart.subscribeCrosshairMove((param) => {
      if (!param.time) {
        setHovered(null);
        return;
      }
      const found = barMap.get(String(param.time));
      setHovered(found ?? null);
    });

    chart.timeScale().fitContent();

    const observer = new ResizeObserver(() => {
      if (el.clientWidth > 0) {
        chart.applyOptions({ width: el.clientWidth });
      }
    });
    observer.observe(el);

    return () => {
      observer.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [enrichedBars, height, visibleMa]);

  return (
    <div className="rounded border border-white/[0.07] bg-[#0C0F16] overflow-hidden">
      {/* Live Crosshair OHLCV HUD + MA Toggles */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.06] px-2.5 py-1.5 text-[11px]">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          {displayBar ? (
            <>
              <span className="num text-[#94A3B8]">{displayBar.date}</span>
              <span>
                <span className="text-[#64748B] mr-1">开</span>
                <span className="num text-[#F1F5F9]">{fmtNum(displayBar.open, 2)}</span>
              </span>
              <span>
                <span className="text-[#64748B] mr-1">高</span>
                <span className="num text-[#F43F5E]">{fmtNum(displayBar.high, 2)}</span>
              </span>
              <span>
                <span className="text-[#64748B] mr-1">低</span>
                <span className="num text-[#10B981]">{fmtNum(displayBar.low, 2)}</span>
              </span>
              <span>
                <span className="text-[#64748B] mr-1">收</span>
                <span className={`num font-medium ${chgTextClass(displayBar.pct_chg)}`}>
                  {fmtNum(displayBar.close, 2)}
                </span>
              </span>
              <span className={`num font-medium ${chgTextClass(displayBar.pct_chg)}`}>
                {fmtSignedPct(displayBar.pct_chg)}
              </span>
              <span>
                <span className="text-[#64748B] mr-1">量</span>
                <span className="num text-[#94A3B8]">{fmtVolume(displayBar.volume)}</span>
              </span>
            </>
          ) : (
            <span className="text-[#64748B]">暂无 K 线数据</span>
          )}
        </div>

        {/* MA overlay toggle pills */}
        <div className="flex items-center gap-1">
          {MA_CONFIG.map((ma) => {
            const on = visibleMa[ma.key];
            const val = displayBar ? displayBar[ma.key] : null;
            return (
              <button
                key={ma.key}
                type="button"
                title={on ? `点击隐藏 ${ma.label} 均线` : `点击开启 ${ma.label} 均线`}
                onClick={() => setVisibleMa((prev) => ({ ...prev, [ma.key]: !prev[ma.key] }))}
                className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] transition-colors cursor-pointer ${
                  on
                    ? 'border-white/[0.14] bg-white/[0.08] text-[#F1F5F9]'
                    : 'border-white/[0.05] bg-transparent text-[#64748B] opacity-45 line-through hover:opacity-85'
                }`}
              >
                <span
                  className="h-1.5 w-1.5 rounded-full"
                  style={
                    on
                      ? { backgroundColor: ma.color }
                      : { border: `1px solid ${ma.color}`, backgroundColor: 'transparent' }
                  }
                />
                <span>{ma.label}</span>
                {on && val !== null && val !== undefined && (
                  <span className="num text-[#94A3B8]">{fmtNum(val, 2)}</span>
                )}
              </button>
            );
          })}
        </div>
      </div>

      {/* TradingView Canvas */}
      {enrichedBars.length > 0 ? (
        <div ref={containerRef} style={{ height }} className="w-full" />
      ) : (
        <div
          style={{ height }}
          className="flex items-center justify-center text-xs text-[#64748B]"
        >
          该标的暂无历史日 K 缓存，请先在数据运维中心执行同步
        </div>
      )}
    </div>
  );
}
