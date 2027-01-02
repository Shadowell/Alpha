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

/* ── 全站专业中文状态映射（消除任何原始英文枚举暴露）── */

const RISK_LEVEL_LABELS: Record<string, string> = {
  normal: '正常',
  low: '低风险',
  caution: '谨慎',
  medium: '中等',
  warning: '预警',
  high: '高风险',
  halt: '熔断观望',
  stop: '停止开仓',
};

export function formatRiskLevel(level: unknown): string {
  if (!level) return '--';
  const raw = String(level).trim();
  return RISK_LEVEL_LABELS[raw.toLowerCase()] ?? raw;
}

/** Safely convert any unknown payload into renderable text (never return raw objects to React JSX) */
export function safeText(v: unknown, fallback = ''): string {
  if (v === null || v === undefined) return fallback;
  if (typeof v === 'string') return v;
  if (typeof v === 'number') return Number.isFinite(v) ? String(v) : fallback;
  if (typeof v === 'boolean') return v ? '是' : '否';
  if (Array.isArray(v)) {
    const parts = v
      .map((item) => safeText(item, '').trim())
      .filter(Boolean);
    return parts.length > 0 ? parts.join('、') : fallback;
  }
  if (typeof v === 'object') {
    const obj = v as Record<string, unknown>;
    for (const k of ['label', 'name', 'title', 'text', 'summary', 'reason', 'message']) {
      if (typeof obj[k] === 'string' && obj[k]) return obj[k] as string;
    }
    return fallback;
  }
  return fallback;
}

const PRICE_SOURCE_LABELS: Record<string, string> = {
  none: '休市未连接',
  em_live: '东财实时',
  em_realtime: '东财实时',
  ths_live: '同花顺实时',
  ths_realtime: '同花顺实时',
  tencent: '腾讯五档',
  tencent_live: '腾讯实时',
  live: '实时行情',
  db_fallback: '本地收盘',
  pg_fallback: '本地收盘',
  db_fallback_after_timeout: '本地收盘',
  stale_cache: '缓存行情',
  tushare: 'Tushare 收盘',
};

export function formatPriceSource(src: unknown): string {
  if (!src) return '休市未连接';
  const raw = String(src).trim();
  if (PRICE_SOURCE_LABELS[raw]) return PRICE_SOURCE_LABELS[raw];
  if (raw.includes('timeout')) return '本地收盘（兜底）';
  return raw;
}

const STATUS_LABELS: Record<string, string> = {
  ok: '正常',
  success: '正常',
  succeeded: '成功',
  running: '运行中',
  starting: '启动中',
  queued: '排队中',
  idle: '待命',
  none: '未同步',
  partial: '部分成功',
  degraded: '已降级',
  failed: '失败',
  error: '异常',
  timeout: '超时',
  skipped: '已跳过',
  empty: '无数据',
  interrupted: '已中断',
  backing_off: '退避重连',
  stopped: '已停止',
  cancelled: '已取消',
  done: '已退出',
  missing: '未注册',
};

export function formatStatusLabel(status: unknown, context: 'task' | 'dataset' | 'health' = 'dataset'): string {
  if (!status) return '--';
  const key = String(status).trim().toLowerCase();
  if (context === 'task' && (key === 'success' || key === 'succeeded')) return '成功';
  if (context === 'health' && key === 'ok') return '运行正常';
  if (context === 'health' && key === 'degraded') return '部分降级';
  if (context === 'dataset' && key === 'success') return '正常';
  return STATUS_LABELS[key] ?? String(status);
}

const TRIGGER_MODE_LABELS: Record<string, string> = {
  auto: '自动',
  scheduled: '定时',
  manual: '手动',
  initialize: '初始化',
  incremental: '增量',
  manual_incremental: '手动增量',
  auto_incremental: '自动增量',
  backfill: '回填',
};

export function formatTriggerMode(mode: unknown): string {
  if (!mode) return '--';
  const raw = String(mode).trim().toLowerCase();
  if (TRIGGER_MODE_LABELS[raw]) return TRIGGER_MODE_LABELS[raw];
  if (raw.includes('manual')) return '手动';
  if (raw.includes('auto') || raw.includes('sched')) return '自动';
  if (raw.includes('init')) return '初始化';
  return String(mode);
}

const LOOP_LABELS: Record<string, string> = {
  ticker_task: '三池评分轮询',
  kline_cache_task: '日线同步守护',
  minute_sync_task: '买入池分钟线',
  hot_stock_ai_task: '热门股 AI 刷新',
};

export function formatLoopName(key: string): string {
  return LOOP_LABELS[key] ?? key;
}

const JOB_KIND_LABELS: Record<string, string> = {
  strategy_scan: '策略全市场扫描',
  strategy_backtest: '策略历史回测',
  daban_backfill: '打板历史回填',
  notice_screen: '公告驱动筛选',
  kline_sync: 'K 线同步',
  first_limit_alpha: '首板因子计算',
};

export function formatJobKind(kind: string): string {
  return JOB_KIND_LABELS[kind] ?? kind;
}

const EXTERNAL_SOURCE_LABELS: Record<string, string> = {
  eastmoney: '东方财富行情',
  em: '东方财富行情',
  em_quote: '东方财富行情',
  akshare: 'AkShare 行情源',
  'akshare.stock_zh_a_spot_em': '东财实时行情',
  'akshare.stock_zh_a_spot': '新浪实时行情',
  'akshare.tool_trade_date_hist_sina': '新浪交易日历',
  'akshare.stock_zh_a_hist': '东财历史日线',
  'akshare.stock_zh_a_hist_tx': '腾讯历史日线',
  'akshare.stock_board_concept_name_em': '东财概念板块',
  'akshare.stock_board_concept_name_ths': '同花顺概念板块',
  'akshare.stock_board_industry_summary_ths': '同花顺行业板块',
  'akshare.stock_board_concept_cons_em': '东财概念成分股',
  'akshare.stock_board_industry_cons_em': '东财行业成分股',
  'akshare.stock_rank_cxg_ths': '同花顺创新高榜',
  'akshare.stock_rank_lxsz_ths': '同花顺连涨榜',
  'akshare.stock_notice_report': '巨潮公告抓取',
  'akshare.stock_hot_rank_em': '东财人气热榜',
  tushare: 'Tushare Pro',
  'tushare.daily_history': 'Tushare 历史日线',
  'tushare.trade_calendar': 'Tushare 交易日历',
  'tushare.stock_basic': 'Tushare 股票列表',
  'tushare.market_daily': 'Tushare 全市场日线',
  sina: '新浪财经',
  cninfo: '巨潮资讯公告',
  tencent: '腾讯行情',
  llm: 'AI 大模型通道',
  tradingagents: '多代理决策服务',
};

export function formatExternalSourceName(key: string): string {
  const k = key.trim().toLowerCase();
  if (EXTERNAL_SOURCE_LABELS[k]) return EXTERNAL_SOURCE_LABELS[k];
  if (k.startsWith('tushare.')) return `Tushare · ${key.slice(8)}`;
  if (k.startsWith('akshare.')) return `AkShare · ${key.slice(8)}`;
  return key;
}

