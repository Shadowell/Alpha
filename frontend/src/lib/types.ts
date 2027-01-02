export type WorkspaceTab = 'daban' | 'market' | 'screening' | 'paper' | 'data';
export type ScreeningChannel = 'strategy' | 'hotai' | 'notice';
export type PoolName = 'candidate' | 'focus' | 'buy';

/* ── Market Overview & Phase 2B Dashboard BFF ── */

export interface IndexSparkPoint {
  date: string;
  close: number;
  pct_chg?: number | null;
}

export interface MarketIndexItem {
  ts_code: string;
  name: string;
  trade_date?: string;
  open?: number | null;
  high?: number | null;
  low?: number | null;
  close: number;
  pre_close?: number | null;
  change?: number | null;
  pct_chg: number;
  volume?: number | null;
  amount?: number | null;
  amount_yi?: number | null;
  sparkline?: IndexSparkPoint[];
}

export interface MarketIndicesResponse {
  trade_date?: string;
  items: MarketIndexItem[];
}

export interface BreadthBucket {
  bucket: string;
  count: number;
  min?: number | null;
  max?: number | null;
}

export interface MarketBreadthResponse {
  trade_date?: string;
  total_stocks?: number;
  up_count: number;
  down_count: number;
  flat_count: number;
  up_ratio?: number | null;
  limit_up_count: number;
  limit_down_count: number;
  broken_board_count?: number;
  broken_board_rate?: number | null;
  max_board_height?: number | null;
  total_amount_yi?: number | null;
  median_pct_chg?: number | null;
  distribution: BreadthBucket[];
}

export interface SentimentPoint {
  trade_date: string;
  sentiment_score: number | null;
  regime: string | null;
  limit_up_count?: number | null;
  limit_down_count?: number | null;
  broken_board_rate?: number | null;
  max_board_height?: number | null;
  first_board_count?: number | null;
  continuation_count?: number | null;
  promotion_rate?: number | null;
  up_ratio?: number | null;
  money_making_effect?: number | null;
  yesterday_limit_up_premium_close_mean?: number | null;
}

export interface CapitalFlowItem {
  trade_date: string;
  hgt?: number | null;
  sgt?: number | null;
  north_money?: number | null;
  south_money?: number | null;
  north_money_yi?: number | null;
  hgt_yi?: number | null;
  sgt_yi?: number | null;
  south_money_yi?: number | null;
}

export interface HotConceptItem {
  name: string;
  heat: number;
  change_pct: number;
  limit_up_count: number;
  up_count: number;
  down_count: number;
  leader?: string;
  selected_count?: number;
}

export interface HotStockItem {
  rank: number;
  symbol: string;
  name: string;
  latest_price: number;
  change_pct: number;
  change_amount: number;
  cumulative_10d_pct?: number;
  concepts?: string[];
  concept_tags?: Array<string | { name: string }>;
}

export interface LadderStockRef {
  symbol: string;
  name?: string;
  fd_amount?: number | null;
  open_times?: number | null;
  theme?: string | null;
}

export interface LimitLadderLevel {
  trade_date?: string;
  ladder_level: number;
  stock_count: number;
  symbols: LadderStockRef[];
  fd_amount_sum?: number | null;
  amount_sum?: number | null;
  avg_open_times?: number | null;
  prev_level_count?: number | null;
  promotion_ratio?: number | null;
}

export interface TimingPlanResponse {
  trade_date?: string;
  available?: boolean;
  regime?: string | null;
  regime_label?: string | null;
  regime_source?: string | null;
  sentiment_score?: number | null;
  allow_new_positions?: boolean;
  position_multiplier?: number | null;
  max_total_position_pct?: number | null;
  max_single_position_pct?: number | null;
  max_theme_concentration_pct?: number | null;
  max_new_positions?: number | null;
  max_hold_positions?: number | null;
  max_board_height?: number | null;
  ban_high_board?: boolean;
  allowed_board_types?: string[];
  required_condition?: string | null;
  risk_level?: string | null;
  actions?: string[];
  forbidden?: string[];
  advice?: string | null;
  rule_ids?: string[];
  trace?: unknown[];
  missing?: string[];
}

export interface DashboardOverviewResponse {
  server_time?: string;
  market_session?: string | null;
  is_trading_day?: boolean | null;
  degraded_sections?: string[];
  indices?: MarketIndicesResponse | MarketIndexItem[] | null;
  breadth?: MarketBreadthResponse | null;
  sentiment?: {
    available: boolean;
    latest: SentimentPoint | null;
    history: SentimentPoint[];
  } | null;
  capital_flow?: {
    latest_date?: string;
    items: CapitalFlowItem[];
  } | null;
  hot_concepts?: {
    trade_date?: string;
    updated_at?: string;
    frozen?: boolean;
    items: HotConceptItem[];
  } | null;
  hot_stocks?: {
    trade_date?: string;
    updated_at?: string;
    frozen?: boolean;
    items: HotStockItem[];
  } | null;
  funnel_stats?: {
    trade_date?: string;
    updated_at?: string;
    candidate: number;
    focus: number;
    buy: number;
    total?: number;
  } | null;
  limit_board_summary?: {
    trade_date?: string;
    limit_up_count: number;
    limit_down_count: number;
    broken_board_count: number;
    broken_board_rate?: number | null;
    max_board_height?: number | null;
    ladder: LimitLadderLevel[];
  } | null;
  paper_summary?: PaperSummary | null;
  kline_stats?: KlineCacheStats | null;
  timing_plan?: TimingPlanResponse | null;
}

/* ── Global Search ── */

export interface StockSearchItem {
  symbol: string;
  name: string;
  close?: number | null;
  pct_chg?: number | null;
  amount_yi?: number | null;
  trade_date?: string | null;
}

export interface StockSearchResponse {
  query: string;
  count: number;
  items: StockSearchItem[];
}

/* ── Stock 360° Profile Drawer ── */

export interface StockKlineBar {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  amount?: number | null;
  pct_chg?: number | null;
  ma5?: number | null;
  ma10?: number | null;
  ma20?: number | null;
  ma60?: number | null;
}

export interface StockIndicators {
  dates: string[];
  ma5?: Array<number | null>;
  ma10?: Array<number | null>;
  ma20?: Array<number | null>;
  ma60?: Array<number | null>;
  macd?: {
    dif: Array<number | null>;
    dea: Array<number | null>;
    hist: Array<number | null>;
  };
  rsi?: {
    rsi6: Array<number | null>;
    rsi12: Array<number | null>;
    rsi24: Array<number | null>;
  };
  boll?: {
    upper: Array<number | null>;
    mid: Array<number | null>;
    lower: Array<number | null>;
  };
}

export interface StockValuation {
  trade_date?: string;
  pe_ttm?: number | null;
  pb?: number | null;
  ps_ttm?: number | null;
  turnover_rate?: number | null;
  turnover_rate_f?: number | null;
  volume_ratio?: number | null;
  total_mv?: number | null;
  circ_mv?: number | null;
  total_mv_yi?: number | null;
  circ_mv_yi?: number | null;
  up_limit?: number | null;
  down_limit?: number | null;
  adj_factor?: number | null;
}

export interface StockMoneyflowItem {
  trade_date: string;
  main_net_inflow?: number | null;
  main_net_inflow_wan?: number | null;
  elg_net?: number | null;
  lg_net?: number | null;
  md_net?: number | null;
  sm_net?: number | null;
  net_mf_amount?: number | null;
}

export interface StockLimitHistoryItem {
  trade_date: string;
  limit_flag?: 'U' | 'D' | 'Z' | string | null;
  limit_times?: number | null;
  first_time?: string | null;
  last_time?: string | null;
  open_times?: number | null;
  fd_amount?: number | null;
  fd_amount_yi?: number | null;
  amount?: number | null;
  turnover_ratio?: number | null;
  pct_chg?: number | null;
  board_type?: string | null;
  theme?: string | null;
  limit_reason?: string | null;
  source?: string;
}

export interface DragonTigerRecord {
  symbol: string;
  trade_date: string;
  reason?: string;
  name?: string | null;
  close?: number | null;
  pct_change?: number | null;
  turnover_rate?: number | null;
  amount?: number | null;
  l_amount?: number | null;
  net_amount?: number | null;
  net_rate?: number | null;
  amount_rate?: number | null;
}

export interface DragonTigerSeat {
  trade_date: string;
  symbol: string;
  seat_name: string;
  side: 'buy' | 'sell' | string;
  reason?: string;
  buy_amount?: number | null;
  sell_amount?: number | null;
  net_amount?: number | null;
  seat_count?: number;
  hot_money_label?: string | null;
}

export interface StockProfileResponse {
  symbol: string;
  name: string;
  latest?: {
    date?: string;
    open?: number | null;
    high?: number | null;
    low?: number | null;
    close?: number | null;
    prev_close?: number | null;
    change?: number | null;
    pct_chg?: number | null;
    volume?: number | null;
    amount?: number | null;
    amount_yi?: number | null;
  } | null;
  kline: StockKlineBar[];
  indicators?: StockIndicators | null;
  valuation?: StockValuation | null;
  moneyflow?: {
    latest: StockMoneyflowItem | null;
    items: StockMoneyflowItem[];
  } | null;
  limit_history?: {
    stats?: {
      window_days?: number;
      limit_up_count?: number;
      broken_board_count?: number;
      limit_down_count?: number;
      max_limit_times?: number;
      seal_success_rate?: number | null;
    };
    items: StockLimitHistoryItem[];
  } | null;
  dragon_tiger?: {
    records: DragonTigerRecord[];
    seats: DragonTigerSeat[];
    hot_money_analysis?: Record<string, unknown> | null;
  } | null;
  concepts?: Array<string | { name: string; change_pct?: number }>;
  notices?: Array<{
    title: string;
    notice_date?: string;
    notice_type?: string;
    url?: string;
  }>;
}

/* ── Daban & Hot Money Workspace ── */

export interface LimitBoardItem {
  symbol: string;
  name?: string | null;
  trade_date: string;
  limit_flag?: 'U' | 'D' | 'Z' | null;
  first_time?: string | null;
  last_time?: string | null;
  open_times?: number | null;
  limit_times?: number | null;
  up_stat?: string | null;
  fd_amount?: number | null;
  fd_amount_yi?: number | null;
  amount?: number | null;
  turnover_ratio?: number | null;
  float_mv?: number | null;
  total_mv?: number | null;
  close?: number | null;
  pct_chg?: number | null;
  board_type?: string | null;
  theme?: string | null;
  limit_reason?: string | null;
  source?: string;
}

export interface ActiveHotMoneySeat {
  seat_name: string;
  hot_money_label?: string | null;
  seat_category?: 'hotmoney' | 'institution' | 'northbound' | 'broker' | 'retail' | string;
  buy_amount?: number | null;
  sell_amount?: number | null;
  net_amount?: number | null;
  net_amount_wan?: number | null;
  stock_count?: number;
  stocks?: Array<{
    symbol: string;
    name?: string;
    side?: string;
    net_amount?: number | null;
  }>;
}

export interface FollowSignalsSummaryObj {
  candidates_total?: number;
  accepted?: number;
  rejected?: number;
  avoided?: number;
  entry_scene?: string;
  exit_scene?: string;
  hold_days?: number;
  pit_note?: string;
  profile_summary?: Record<string, unknown> | string | null;
  disclaimer?: string;
  [key: string]: unknown;
}

export interface FollowCandidate {
  symbol: string;
  name?: string;
  signal_date?: string;
  follow_score?: number | null;
  score?: number | null;
  reasons?: string[] | string;
  reason?: string;
  seats?: Array<string | { seat_name?: string; hot_money_label?: string; net_amount?: number | null }>;
  seat_name?: string;
  factors?: Record<string, unknown> | null;
  net_amount?: number | null;
  [key: string]: unknown;
}

export interface FollowAvoidedItem {
  symbol: string;
  name?: string;
  signal_date?: string;
  reasons?: string[] | string;
  reason?: string;
  seats?: Array<string | { seat_name?: string; hot_money_label?: string }>;
  [key: string]: unknown;
}

export interface HotMoneySummaryResponse {
  trade_date?: string;
  seat_directory_count?: number;
  famous_seats?: Array<{
    seat_name: string;
    category?: string | null;
    description?: string | null;
    appear_count?: number;
    last_trade_date?: string | null;
  }>;
  active_seats: ActiveHotMoneySeat[];
  follow_signals?: {
    as_of_date?: string;
    accepted?: FollowCandidate[];
    avoided?: FollowAvoidedItem[];
    rejected_count?: number;
    summary?: string | FollowSignalsSummaryObj | null;
    disclaimer?: string;
  } | null;
  coverage?: {
    dragon_tiger_rows?: number;
    seat_rows?: number;
    hot_money_seat_rows?: number;
    status?: string;
  } | null;
}

/* ── Realtime WarRoom Feed (THS + Eastmoney) ── */

export interface RealtimeFeedSources {
  ths_big_deals?: string | boolean | null;
  ths_stock_flows?: string | boolean | null;
  ths_concept_flows?: string | boolean | null;
  ths_industry_flows?: string | boolean | null;
  live_pools?: string | boolean | null;
  intraday_alerts?: string | boolean | null;
  [key: string]: unknown;
}

export interface WarroomMetrics {
  limit_up_count?: number;
  broken_board_count?: number;
  limit_down_count?: number;
  strong_count?: number;
  seal_rate_pct?: number | null;
  max_board_height?: number | null;
  big_deal_buy_ratio_pct?: number | null;
  big_deal_buy_amount_wan?: number | null;
  big_deal_sell_amount_wan?: number | null;
  sentiment_score?: number | null;
  regime?: string | null;
  max_total_position_pct?: number | null;
  max_single_position_pct?: number | null;
  allow_new_positions?: boolean | null;
  max_board_height_limit?: number | null;
  risk_level?: string | null;
  advice?: string | null;
}

export interface ThsConceptFlowItem {
  name: string;
  pct_chg?: number | null;
  inflow_yi?: number | null;
  outflow_yi?: number | null;
  net_yi?: number | null;
  company_num?: number | null;
  leader?: string | null;
  leader_pct_chg?: number | null;
  zt_num?: number | null;
}

export interface ThsIndustryFlowItem {
  name: string;
  pct_chg?: number | null;
  inflow_yi?: number | null;
  outflow_yi?: number | null;
  net_yi?: number | null;
  company_num?: number | null;
  leader?: string | null;
  leader_pct_chg?: number | null;
}

export interface ThsStockFlowItem {
  rank?: number | null;
  symbol: string;
  name?: string | null;
  price?: number | null;
  pct_chg?: number | null;
  turnover_rate?: number | null;
  inflow_yi?: number | null;
  outflow_yi?: number | null;
  net_yi?: number | null;
  amount_yi?: number | null;
  is_limit_up?: boolean | null;
}

export interface ThsBigDealItem {
  time?: string | null;
  full_time?: string | null;
  symbol: string;
  name?: string | null;
  price?: number | null;
  volume?: number | null;
  amount_wan?: number | null;
  side?: string | null;
  side_label?: string | null;
  pct_chg?: number | null;
}

export interface LivePoolStockItem {
  symbol: string;
  name?: string | null;
  price?: number | null;
  pct_chg?: number | null;
  amount_yi?: number | null;
  float_mv_yi?: number | null;
  turnover_rate?: number | null;
  limit_times?: number | null;
  first_time?: string | null;
  last_time?: string | null;
  open_times?: number | null;
  fd_amount_yi?: number | null;
  seal_to_amount_pct?: number | null;
  seal_to_mv_pct?: number | null;
  industry?: string | null;
  theme?: string | null;
  zt_stat?: string | null;
  ths_net_yi?: number | null;
  big_deal_hits?: number | null;
}

export interface IntradayAlertItem {
  time?: string | null;
  symbol: string;
  name?: string | null;
  type_code?: string | null;
  type_label?: string | null;
  sentiment?: 'bullish' | 'bearish' | 'neutral' | string | null;
  info?: string | null;
}

export interface RealtimeDabanFeedResponse {
  trade_date?: string;
  server_time?: string;
  market_session?: string | null;
  is_live?: boolean;
  sources?: RealtimeFeedSources | null;
  warroom_metrics?: WarroomMetrics | null;
  ths_concept_flows?: ThsConceptFlowItem[];
  ths_industry_flows?: ThsIndustryFlowItem[];
  ths_stock_flows?: ThsStockFlowItem[];
  ths_big_deals?: ThsBigDealItem[];
  live_pools?: {
    zt?: LivePoolStockItem[];
    zb?: LivePoolStockItem[];
    qs?: LivePoolStockItem[];
    dt?: LivePoolStockItem[];
  } | null;
  intraday_alerts?: IntradayAlertItem[];
}

export interface OrderbookLevel {
  level: number;
  price?: number | null;
  vol?: number | null;
}

export interface StockOrderbookResponse {
  symbol: string;
  name?: string | null;
  source?: string | null;
  price?: number | null;
  prev_close?: number | null;
  open?: number | null;
  high?: number | null;
  low?: number | null;
  pct_chg?: number | null;
  up_limit?: number | null;
  down_limit?: number | null;
  dist_to_limit_pct?: number | null;
  turnover_rate?: number | null;
  volume_ratio?: number | null;
  amount_yi?: number | null;
  outer_vol?: number | null;
  inner_vol?: number | null;
  weibi?: number | null;
  weicha?: number | null;
  bid1_seal_yi?: number | null;
  main_net_wan?: number | null;
  main_net_pct?: number | null;
  super_large_net_wan?: number | null;
  large_net_wan?: number | null;
  asks?: OrderbookLevel[];
  bids?: OrderbookLevel[];
}

export interface DabanOverviewResponse {
  trade_date?: string;
  available_dates?: string[];
  sentiment?: SentimentPoint | null;
  timing_plan?: TimingPlanResponse | null;
  limit_board?: {
    trade_date?: string;
    counts?: { U: number; Z: number; D: number; total: number };
    up: LimitBoardItem[];
    broken: LimitBoardItem[];
    down: LimitBoardItem[];
  } | null;
  limit_ladder?: LimitLadderLevel[];
  dragon_tiger?: {
    trade_date?: string;
    count: number;
    items: DragonTigerRecord[];
    seats_count?: number;
  } | null;
  hotmoney_summary?: HotMoneySummaryResponse | null;
  hsgt_top10?: {
    trade_date?: string;
    count: number;
    items: Array<Record<string, unknown>>;
  } | null;
}

/* ── Screening Workspace (Strategy + Hot AI + Notice + 3-Pool) ── */

export interface ConceptTag {
  name: string;
  rank?: number;
  color?: string;
  heat?: number;
  change_pct?: number;
  limit_up_count?: number;
}

export interface StockCard {
  symbol: string;
  name: string;
  pool: PoolName;
  score: number;
  score_delta?: number;
  recommended_pool?: PoolName | null;
  breakout_level?: number;
  volume_ratio?: number;
  pct_change?: number;
  concept_tags?: ConceptTag[];
  reasons?: string[];
  warnings?: string[];
  updated_at?: string;
}

export interface FunnelResponse {
  trade_date: string;
  updated_at: string;
  pools: Record<PoolName, StockCard[]>;
  stats: Record<PoolName, number>;
  market_session?: string | null;
  is_trading_day?: boolean | null;
  china_time?: string | null;
}

export interface StrategyRuleParam {
  key: string;
  label: string;
  type: 'int' | 'float' | 'pct' | 'bool' | 'text';
  default: number | boolean | string;
  min?: number | null;
  max?: number | null;
  step?: number | null;
}

export interface StrategyRuleSpec {
  code: string;
  title: string;
  category: 'filter' | 'price' | 'volume' | 'pattern' | 'trend' | string;
  description?: string;
  params: StrategyRuleParam[];
}

export interface StrategyRuleConfig {
  rule_code: string;
  enabled: boolean;
  params: Record<string, number | boolean | string>;
}

export interface CustomStrategyItem {
  id: string | null;
  name: string;
  description: string;
  is_builtin?: boolean;
  is_default?: boolean;
  rules: StrategyRuleConfig[];
}

export interface StrategyScanHit {
  symbol: string;
  name?: string;
  close?: number;
  pct_change?: number;
  change_pct?: number;
  volume_ratio?: number;
  score?: number;
  signal_date?: string;
  reasons?: string[];
  concept_tags?: Array<string | { name: string }>;
}

export interface StrategyScanSnapshot {
  strategy_id: string;
  generated_at: string | null;
  hits: StrategyScanHit[];
  total_hits: number;
  total_scanned: number;
  elapsed_seconds?: number;
  rules_count?: number;
}

export interface StrategyBacktestResult {
  generated_at?: string;
  elapsed_seconds?: number;
  total_signals: number;
  wins: number;
  losses: number;
  hit_rate: number;
  total_pnl_pct: number;
  max_drawdown_pct: number;
  avg_hold_days: number;
  params?: {
    strategy_name?: string;
    rules_count?: number;
    hold_days?: number;
    tp_pct?: number;
    sl_pct?: number;
  };
  samples?: Array<{
    symbol: string;
    name?: string;
    signal_date: string;
    hold_days: number;
    pnl_pct: number;
    reason: string;
  }>;
}

export interface HotStockAIEntry {
  symbol: string;
  name?: string;
  score: number;
  base_score?: number;
  tradingagents_bonus?: number;
  rank?: number;
  latest_price?: number;
  change_pct?: number;
  dist_ma20_pct?: number;
  dist_high20_pct?: number;
  amount_ratio_20d?: number;
  tags?: string[];
  evaluation_text?: string;
  analysis?: string;
  score_breakdown?: {
    popularity?: number;
    trend?: number;
    risk_penalty?: number;
  };
  tradingagents?: {
    status?: string;
    decision?: string;
    source?: string;
    summary?: string;
    discussion?: string;
    error?: string;
    reason?: string;
  };
}

export interface HotStockAISnapshot {
  trade_date?: string;
  updated_at?: string;
  running?: boolean;
  config?: Record<string, unknown>;
  pools?: Record<PoolName, HotStockAIEntry[]>;
  progress?: {
    phase?: string;
    current?: number;
    total?: number;
    detail?: string;
    error?: string;
  };
  meta?: Record<string, unknown>;
}

export interface NoticeItem {
  symbol: string;
  name: string;
  title: string;
  notice_type: string;
  notice_date: string;
  url: string;
  score: number;
  pool: PoolName;
  reason?: string;
  risk?: string;
  updated_at?: string;
}

export interface NoticeFunnelResponse {
  trade_date: string;
  updated_at: string;
  pools: Record<PoolName, NoticeItem[]>;
  stats: Record<PoolName, number>;
  llm_enabled: boolean;
  source: string;
}

/* ── Paper Trading Workspace ── */

export interface PaperSettings {
  commission_rate: number;
  min_commission: number;
  stamp_tax_rate: number;
  slippage_rate: number;
  t_plus_one?: boolean;
  enforce_t_plus_one?: boolean;
}

export interface PaperSummary {
  open_count: number;
  closed_count: number;
  total_float_pnl: number;
  total_float_pnl_pct: number;
  total_realized_pnl: number;
  total_market_value: number;
  total_asset: number;
  initial_capital: number;
  available_cash?: number;
  cash?: number;
  cash_utilization_pct?: number;
  position_ratio?: number;
  total_trades: number;
  max_drawdown: number;
  win_count: number;
  lose_count: number;
  win_rate: number;
  total_fee: number;
  price_source?: string;
  settings?: PaperSettings;
  updated_at?: string;
}

export interface PaperPosition {
  id: string;
  symbol: string;
  name: string;
  qty: number;
  cost_price: number;
  current_price: number;
  pnl: number;
  pnl_pct: number;
  opened_at: string;
  status: 'open' | 'closed';
  closed_at?: string | null;
  close_price?: number | null;
  realized_pnl?: number | null;
  realized_pnl_pct?: number | null;
  buy_fee?: number;
  sell_fee?: number;
  note?: string;
}

export interface PaperTrade {
  id: string;
  position_id?: string;
  symbol: string;
  name: string;
  action: 'buy' | 'sell';
  qty: number;
  price: number;
  fee: number;
  created_at: string;
  note?: string;
}

/* ── Data & System Operations Center ── */

export interface KlineCacheStats {
  symbol_count: number;
  row_count: number;
  min_date?: string | null;
  max_date?: string | null;
  db_size_mb?: number | null;
}

export interface KlineSyncStatus {
  status: 'idle' | 'running' | 'success' | 'partial' | 'failed' | string;
  last_success_trade_date?: string | null;
  trigger_mode?: string | null;
  updated_at?: string | null;
  synced_symbols?: number;
  total_symbols?: number;
  progress_pct?: number;
  message?: string;
}

export interface EnrichmentItem {
  dataset: string;
  label?: string;
  status: string;
  latest_trade_date?: string | null;
  latest_bar_time?: string | null;
  total_rows?: number;
  row_count?: number;
  message?: string;
}

export interface IntegrityReport {
  status: string;
  message?: string;
  coverage_pct?: number;
  trade_days_checked?: number;
  total_expected?: number;
  total_actual?: number;
  total_missing?: number;
  check_time?: string;
  missing_by_date?: Array<{
    date: string;
    missing_count: number;
    coverage_pct: number;
  }>;
}

export interface SyncLogItem {
  task_id?: string;
  status: string;
  trade_date: string;
  trigger_mode?: string;
  success_symbols?: number;
  failed_symbols?: number;
  synced_symbols?: number;
  total_symbols?: number;
  started_at?: string;
  finished_at?: string;
  message?: string;
}

export interface SupervisorLoopState {
  state: 'running' | 'starting' | 'backing_off' | 'stopped' | 'cancelled' | string;
  restart_count?: number;
  last_heartbeat_at?: string | null;
  last_error?: string | null;
}

export interface HealthResponse {
  status: 'ok' | 'degraded' | 'error' | string;
  timestamp?: string;
  supervisor?: {
    restarts_total?: number;
    loops?: Record<string, SupervisorLoopState>;
  };
  checks?: {
    database?: {
      status: string;
      dsn?: string;
      latency_ms?: number;
      error?: string;
      pool?: Record<string, unknown>;
    };
    background_tasks?: {
      status: string;
      tasks?: Record<string, string | Record<string, unknown>>;
      not_running?: string[];
      supervisors?: Record<string, Record<string, unknown>>;
    };
    kline_data?: {
      status: string;
      latest_date?: string;
      stale_days?: number | null;
      error?: string;
    };
    jobs?: Record<string, unknown>;
    [key: string]: unknown;
  };
  metrics?: {
    started_at?: string;
    counters?: Record<string, number>;
  };
}

export interface PgPoolsMetrics {
  pool_count?: number;
  pool_size?: number;
  pool_available?: number;
  requests_waiting?: number;
  connections_num?: number;
  slow_query_threshold_ms?: number;
  slow_query_count?: number;
  max_tx_ms?: number;
  last_slow_tx_ms?: number;
  last_slow_tx_at?: string | null;
  pools?: Array<{
    dsn?: string;
    search_path?: string;
    pool_size?: number;
    pool_available?: number;
    requests_waiting?: number;
    connections_num?: number;
    pool_min?: number;
    pool_max?: number;
  }>;
}

export interface MetricsResponse {
  metrics?: {
    started_at?: string;
    counters?: Record<string, number>;
  };
  jobs?: Record<string, unknown>;
  external_io?: Record<string, unknown>;
  pg_pools?: PgPoolsMetrics;
  loops?: Record<string, SupervisorLoopState>;
}
