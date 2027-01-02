export type MarketSessionName = 'pre' | 'open' | 'lunch' | 'closed' | 'holiday';

export interface MarketSessionInfo {
  session: MarketSessionName;
  label: string;
  isOpen: boolean;
  clock: string;
  source: 'server' | 'local';
}

const CHINA_TZ = 'Asia/Shanghai';

export function isFiniteNum(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v);
}

export function toNum(v: unknown): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

export function fmtNum(v: unknown, decimals = 2, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  return n.toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

export function fmtInt(v: unknown, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  return Math.round(n).toLocaleString('en-US');
}

export function fmtSignedPct(v: unknown, decimals = 2, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(decimals)}%`;
}

/** Formats a decimal ratio (e.g. 0.0325 -> +3.25%, or if already > 1.5 treats as percent) */
export function fmtRatioPct(v: unknown, decimals = 1, signed = false, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const pct = Math.abs(n) <= 1.5 ? n * 100 : n;
  const sign = signed && pct > 0 ? '+' : '';
  return `${sign}${pct.toFixed(decimals)}%`;
}

export function fmtAmount(v: unknown, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : '';
  if (abs >= 1e12) return `${sign}${(abs / 1e12).toFixed(2)}万亿`;
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(1)}万`;
  return `${sign}${abs.toFixed(0)}`;
}

export function fmtSignedAmount(v: unknown, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const prefix = n > 0 ? '+' : '';
  return `${prefix}${fmtAmount(n, fallback)}`;
}

export function fmtMoney(v: unknown, decimals = 2, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const abs = Math.abs(n);
  const sign = n < 0 ? '-' : '';
  if (abs >= 1e8) return `${sign}¥${(abs / 1e8).toFixed(2)}亿`;
  return `${sign}¥${abs.toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })}`;
}

export function fmtSignedMoney(v: unknown, decimals = 2, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const prefix = n > 0 ? '+' : '';
  return `${prefix}${fmtMoney(n, decimals, fallback)}`;
}

export function fmtVolume(v: unknown, fallback = '--'): string {
  const n = toNum(v);
  if (n === null) return fallback;
  const abs = Math.abs(n);
  if (abs >= 1e8) return `${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${(abs / 1e4).toFixed(1)}万`;
  return Math.round(abs).toLocaleString('en-US');
}

export function fmtShortTime(iso: unknown): string {
  if (!iso || typeof iso !== 'string') return '--';
  const s = iso.replace('T', ' ').slice(0, 19);
  return s.length >= 16 ? s.slice(5, 16) : s;
}

export function fmtClockTime(iso: unknown): string {
  if (!iso || typeof iso !== 'string') return '--';
  const s = iso.replace('T', ' ');
  return s.length >= 19 ? s.slice(11, 19) : s;
}

export function fmtDate(iso: unknown): string {
  if (!iso || typeof iso !== 'string') return '--';
  const clean = iso.trim();
  if (/^\d{8}$/.test(clean)) {
    return `${clean.slice(0, 4)}-${clean.slice(4, 6)}-${clean.slice(6, 8)}`;
  }
  return clean.slice(0, 10);
}

/** A-share color utility: red up, emerald down */
export function chgTextClass(v: unknown): string {
  const n = toNum(v);
  if (n === null || n === 0) return 'text-[#94A3B8]';
  return n > 0 ? 'text-[#F43F5E]' : 'text-[#10B981]';
}

export function chgBgClass(v: unknown): string {
  const n = toNum(v);
  if (n === null || n === 0) return 'bg-white/[0.04] text-[#94A3B8]';
  return n > 0
    ? 'bg-[#F43F5E]/12 text-[#F43F5E] border border-[#F43F5E]/25'
    : 'bg-[#10B981]/12 text-[#10B981] border border-[#10B981]/25';
}

export function getChinaNowParts(now: Date = new Date()): {
  dateStr: string;
  clock: string;
  weekday: number;
  minutes: number;
} {
  const fmt = new Intl.DateTimeFormat('en-US', {
    timeZone: CHINA_TZ,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    weekday: 'short',
    hour12: false,
  });
  const parts = Object.fromEntries(fmt.formatToParts(now).map((p) => [p.type, p.value]));
  const hour = Number(parts.hour === '24' ? '0' : parts.hour);
  const minute = Number(parts.minute || '0');
  const dayMap: Record<string, number> = {
    Mon: 1,
    Tue: 2,
    Wed: 3,
    Thu: 4,
    Fri: 5,
    Sat: 6,
    Sun: 0,
  };
  return {
    dateStr: `${parts.year}-${parts.month}-${parts.day}`,
    clock: `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`,
    weekday: dayMap[parts.weekday] ?? 1,
    minutes: hour * 60 + minute,
  };
}

const SESSION_LABELS: Record<MarketSessionName, string> = {
  pre: '盘前竞价',
  open: '交易中',
  lunch: '午间休市',
  closed: '已收盘',
  holiday: '休市',
};

export function resolveMarketSessionInfo(
  serverSession?: string | null,
  serverClock?: string | null,
): MarketSessionInfo {
  const local = getChinaNowParts();
  const clock = serverClock ? serverClock.slice(11, 16) || local.clock : local.clock;
  if (
    serverSession &&
    (['pre', 'open', 'lunch', 'closed', 'holiday'] as string[]).includes(serverSession)
  ) {
    const s = serverSession as MarketSessionName;
    return {
      session: s,
      label: SESSION_LABELS[s],
      isOpen: s === 'open',
      clock,
      source: 'server',
    };
  }
  let s: MarketSessionName = 'closed';
  if (local.weekday === 0 || local.weekday === 6) {
    s = 'holiday';
  } else if (local.minutes < 570) {
    s = 'pre';
  } else if (local.minutes < 690) {
    s = 'open';
  } else if (local.minutes < 780) {
    s = 'lunch';
  } else if (local.minutes < 900) {
    s = 'open';
  } else {
    s = 'closed';
  }
  return {
    session: s,
    label: SESSION_LABELS[s],
    isOpen: s === 'open',
    clock: local.clock,
    source: 'local',
  };
}

export function safeUrl(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith('/')) return trimmed;
  try {
    const u = new URL(trimmed);
    if (u.protocol === 'http:' || u.protocol === 'https:') {
      return u.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export interface RegimeStyle {
  label: string;
  color: string;
  bg: string;
  border: string;
  hint: string;
}

const REGIME_STYLES: Record<string, RegimeStyle> = {
  冰点: {
    label: '冰点',
    color: '#38BDF8',
    bg: 'rgba(56, 189, 248, 0.12)',
    border: 'rgba(56, 189, 248, 0.30)',
    hint: '极度低迷 · 防守观望等待冰点试错信号',
  },
  修复: {
    label: '修复',
    color: '#10B981',
    bg: 'rgba(16, 185, 129, 0.12)',
    border: 'rgba(16, 185, 129, 0.30)',
    hint: '情绪回暖 · 关注首板/1进2低吸试错机会',
  },
  发酵: {
    label: '发酵',
    color: '#3B82F6',
    bg: 'rgba(59, 130, 246, 0.14)',
    border: 'rgba(59, 130, 246, 0.35)',
    hint: '主线扩散 · 积极聚焦核心梯队与前排龙头',
  },
  高潮: {
    label: '高潮',
    color: '#F43F5E',
    bg: 'rgba(244, 63, 94, 0.14)',
    border: 'rgba(244, 63, 94, 0.35)',
    hint: '情绪亢奋 · 持筹为主、严控一致性追高风险',
  },
  分歧: {
    label: '分歧',
    color: '#F59E0B',
    bg: 'rgba(245, 158, 11, 0.14)',
    border: 'rgba(245, 158, 11, 0.35)',
    hint: '高位震荡 · 去弱留强，警惕炸板与大面扩散',
  },
  退潮: {
    label: '退潮',
    color: '#A78BFA',
    bg: 'rgba(167, 139, 250, 0.12)',
    border: 'rgba(167, 139, 250, 0.30)',
    hint: '情绪退潮 · 严守回撤红线，大幅收缩仓位',
  },
};

export function getRegimeStyle(regime: unknown): RegimeStyle {
  const key = String(regime || '').trim();
  return (
    REGIME_STYLES[key] ?? {
      label: key || '待计算',
      color: '#94A3B8',
      bg: 'rgba(148, 163, 184, 0.10)',
      border: 'rgba(148, 163, 184, 0.25)',
      hint: '等待收盘或回填计算情绪周期',
    }
  );
}

export const STOCK_CODE_REGEX = /\b((?:00|30|60|68|43|83|87|92)\d{4})\b/g;

export function normalizeSymbol(raw: string): string {
  const s = raw.trim().toUpperCase();
  if (s.includes('.')) {
    const [head, tail] = s.split('.', 2);
    if (/^\d{6}$/.test(head)) return head;
    if (/^\d{6}$/.test(tail)) return tail;
  }
  const stripped = s.replace(/^(SH|SZ|BJ)/, '');
  return stripped;
}
