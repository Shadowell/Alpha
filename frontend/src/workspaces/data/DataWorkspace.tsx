import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { EChartsOption } from 'echarts';
import {
  Activity,
  CheckCircle2,
  Database,
  HardDrive,
  HeartPulse,
  Layers,
  Play,
  RefreshCw,
  ShieldAlert,
  Wrench,
} from 'lucide-react';
import { EChartBox } from '@/components/charts/EChartBox';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard } from '@/components/common/Skeleton';
import { useTerminal } from '@/context/TerminalContext';
import { ApiError, apiRequest, type JobRecord } from '@/lib/api';
import {
  fmtInt,
  fmtNum,
  fmtShortTime,
  formatExternalSourceName,
  formatJobKind,
  formatLoopName,
  formatStatusLabel,
  formatTriggerMode,
} from '@/lib/format';
import type {
  EnrichmentItem,
  HealthResponse,
  IntegrityReport,
  KlineCacheStats,
  KlineSyncStatus,
  MetricsResponse,
  SupervisorLoopState,
  SyncLogItem,
} from '@/lib/types';

export function DataWorkspace() {
  const { pushToast } = useTerminal();
  const queryClient = useQueryClient();
  const [logPage, setLogPage] = useState(1);
  const [logFilter, setLogFilter] = useState<'all' | 'success' | 'failed' | 'running'>('all');

  const healthQuery = useQuery({
    queryKey: ['sys-health'],
    queryFn: async () => {
      try {
        return await apiRequest<HealthResponse>('/api/health');
      } catch (err) {
        if (err instanceof ApiError && err.status === 503 && err.payload && typeof err.payload === 'object') {
          return err.payload as HealthResponse;
        }
        throw err;
      }
    },
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });

  const metricsQuery = useQuery({
    queryKey: ['sys-metrics'],
    queryFn: () => apiRequest<MetricsResponse>('/api/metrics'),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });

  const syncStatusQuery = useQuery({
    queryKey: ['kline-sync-status'],
    queryFn: () => apiRequest<KlineSyncStatus>('/api/jobs/kline-cache/status'),
    refetchInterval: (q) => (q.state.data?.status === 'running' ? 5000 : 45_000),
    refetchIntervalInBackground: false,
  });

  const statsQuery = useQuery({
    queryKey: ['kline-stats'],
    queryFn: () => apiRequest<KlineCacheStats>('/api/jobs/kline-cache/stats'),
    staleTime: 30_000,
  });

  const enrichmentQuery = useQuery({
    queryKey: ['kline-enrichment'],
    queryFn: () => apiRequest<{ items: EnrichmentItem[] }>('/api/jobs/kline-cache/enrichment-status'),
    staleTime: 30_000,
  });

  const reportQuery = useQuery({
    queryKey: ['kline-report'],
    queryFn: () => apiRequest<IntegrityReport>('/api/jobs/kline-cache/report'),
    staleTime: 60_000,
  });

  const logsQuery = useQuery({
    queryKey: ['kline-logs', logPage],
    queryFn: () =>
      apiRequest<{ items: SyncLogItem[]; total: number }>(
        `/api/jobs/kline-cache/logs?page=${logPage}&page_size=12`,
      ),
    staleTime: 20_000,
  });

  const jobsQuery = useQuery({
    queryKey: ['sys-jobs'],
    queryFn: () => apiRequest<{ items: JobRecord[]; total: number }>('/api/jobs?limit=25'),
    refetchInterval: 20_000,
    refetchIntervalInBackground: false,
  });

  const refreshAll = () => {
    queryClient.invalidateQueries({ queryKey: ['sys-health'] });
    queryClient.invalidateQueries({ queryKey: ['sys-metrics'] });
    queryClient.invalidateQueries({ queryKey: ['kline-sync-status'] });
    queryClient.invalidateQueries({ queryKey: ['kline-stats'] });
    queryClient.invalidateQueries({ queryKey: ['kline-enrichment'] });
    queryClient.invalidateQueries({ queryKey: ['kline-report'] });
    queryClient.invalidateQueries({ queryKey: ['kline-logs'] });
    queryClient.invalidateQueries({ queryKey: ['sys-jobs'] });
  };

  const incrSyncMutation = useMutation({
    mutationFn: () => apiRequest('/api/jobs/kline-cache/incremental-sync', { method: 'POST' }),
    onSuccess: () => {
      pushToast('已提交 K 线增量同步任务', 'success');
      refreshAll();
    },
    onError: (err: Error) => pushToast(`增量同步失败：${err.message}`, 'error'),
  });

  const fullSyncMutation = useMutation({
    mutationFn: () =>
      apiRequest('/api/jobs/kline-cache/sync?force=true', { method: 'POST' }),
    onSuccess: () => {
      pushToast('已提交全量 K 线补缺任务', 'info');
      refreshAll();
    },
    onError: (err: Error) => pushToast(`全量补缺失败：${err.message}`, 'error'),
  });

  const enrichSyncMutation = useMutation({
    mutationFn: () =>
      apiRequest('/api/jobs/kline-cache/enrichment-sync', { method: 'POST', timeoutMs: 60_000 }),
    onSuccess: () => {
      pushToast('增强数据集同步完成', 'success');
      refreshAll();
    },
    onError: (err: Error) => pushToast(`增强同步失败：${err.message}`, 'error'),
  });

  const checkMutation = useMutation({
    mutationFn: () =>
      apiRequest<IntegrityReport>('/api/jobs/kline-cache/check', { method: 'POST', timeoutMs: 60_000 }),
    onSuccess: (rep) => {
      pushToast(`完整性检查完成：覆盖率 ${fmtNum(rep.coverage_pct, 1)}%`, 'success');
      queryClient.setQueryData(['kline-report'], rep);
    },
    onError: (err: Error) => pushToast(`完整性检查失败：${err.message}`, 'error'),
  });

  const health = healthQuery.data;
  const metrics = metricsQuery.data;
  const syncStatus = syncStatusQuery.data;
  const stats = statsQuery.data;
  const report = reportQuery.data;
  const enrichmentItems = enrichmentQuery.data?.items ?? [];

  const coveragePct = report?.coverage_pct ?? null;
  const coverageGaugeOption = useMemo<EChartsOption>(() => {
    const val = coveragePct !== null ? Number(coveragePct.toFixed(1)) : 0;
    const color =
      coveragePct === null
        ? '#64748B'
        : coveragePct >= 99
          ? '#10B981'
          : coveragePct >= 90
            ? '#F59E0B'
            : '#F43F5E';

    return {
      series: [
        {
          type: 'gauge',
          startAngle: 220,
          endAngle: -40,
          min: 0,
          max: 100,
          radius: '92%',
          center: ['50%', '55%'],
          progress: { show: true, width: 10, itemStyle: { color } },
          axisLine: { lineStyle: { width: 10, color: [[1, 'rgba(255,255,255,0.07)']] } },
          pointer: { show: false },
          axisTick: { show: false },
          splitLine: { show: false },
          axisLabel: { show: false },
          title: { show: true, offsetCenter: [0, '30%'], fontSize: 10, color: '#64748B' },
          detail: {
            offsetCenter: [0, '-4%'],
            fontSize: 20,
            fontWeight: 700,
            fontFamily: '"JetBrains Mono", monospace',
            color: '#F1F5F9',
            formatter: () => (coveragePct === null ? '--' : `${val.toFixed(1)}%`),
          },
          data: [{ value: val, name: '30日覆盖率' }],
        },
      ],
    };
  }, [coveragePct]);

  // Supervisor loop map from Phase 2C health.supervisor.loops or metrics.loops or legacy background_tasks
  const supervisorLoops = useMemo<Array<[string, SupervisorLoopState]>>(() => {
    const sup = health?.supervisor?.loops ?? metrics?.loops;
    if (sup && Object.keys(sup).length > 0) {
      return Object.entries(sup);
    }
    const legacy = health?.checks?.background_tasks?.tasks;
    if (legacy) {
      return Object.entries(legacy).map(([k, v]) => [
        k,
        { state: typeof v === 'string' ? v : 'running', restart_count: 0 },
      ]);
    }
    return [];
  }, [health, metrics]);

  const externalIoEntries = useMemo(() => {
    const raw = metrics?.external_io ?? {};
    return Object.entries(raw);
  }, [metrics?.external_io]);

  const filteredLogs = useMemo(() => {
    const items = logsQuery.data?.items ?? [];
    if (logFilter === 'all') return items;
    return items.filter((l) => l.status === logFilter);
  }, [logsQuery.data?.items, logFilter]);

  const totalLogPages = Math.max(1, Math.ceil((logsQuery.data?.total ?? 0) / 12));
  const pgPools = metrics?.pg_pools;

  return (
    <div className="space-y-3">
      {/* Row 1: PostgreSQL Health + Pool Observability + Supervisor Heartbeats */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* PG & Service Health */}
        <section className="terminal-panel p-3.5 xl:col-span-5 space-y-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Database className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">PostgreSQL 集群与连接池</h2>
            </div>
            <span
              className={`inline-flex items-center gap-1 rounded px-2 py-0.5 text-[10.5px] font-semibold ${
                health?.status === 'ok'
                  ? 'bg-[#10B981]/15 text-[#10B981]'
                  : health?.status === 'degraded'
                    ? 'bg-[#F59E0B]/15 text-[#F59E0B]'
                    : 'bg-[#F43F5E]/15 text-[#F43F5E]'
              }`}
            >
              <CheckCircle2 className="h-3 w-3" />
              {formatStatusLabel(health?.status, 'health')}
            </span>
          </div>

          {healthQuery.isError ? (
            <ErrorBlock
              title="健康检查不可达"
              message={(healthQuery.error as Error).message}
              onRetry={() => healthQuery.refetch()}
              compact
            />
          ) : (
            <div className="grid grid-cols-3 gap-2 text-xs">
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2">
                <div className="text-[10px] text-[#64748B]">PG 探活延迟</div>
                <div className="num font-semibold text-[#10B981]">
                  {health?.checks?.database?.latency_ms != null
                    ? `${fmtNum(health.checks.database.latency_ms, 1)} ms`
                    : '--'}
                </div>
              </div>
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2">
                <div className="text-[10px] text-[#64748B]">连接池可用/总计</div>
                <div className="num font-semibold text-[#F1F5F9]">
                  {pgPools ? `${pgPools.pool_available ?? 0} / ${pgPools.pool_size ?? 0}` : '--'}
                </div>
              </div>
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] p-2">
                <div className="text-[10px] text-[#64748B]">慢查询 / 最大事务</div>
                <div className="num font-semibold text-[#F59E0B]">
                  {pgPools
                    ? `${pgPools.slow_query_count ?? 0} · ${fmtNum(pgPools.max_tx_ms, 0)}ms`
                    : '--'}
                </div>
              </div>
            </div>
          )}

          {metrics?.metrics?.counters && (
            <div className="flex flex-wrap items-center gap-3 text-[11px] text-[#94A3B8] pt-0.5">
              <span>
                总请求 <b className="num text-[#F1F5F9]">{fmtInt(metrics.metrics.counters.requests_total)}</b>
              </span>
              <span>
                5xx报错{' '}
                <b className="num text-[#F43F5E]">
                  {fmtInt(metrics.metrics.counters.request_errors_total ?? 0)}
                </b>
              </span>
              <span>
                Supervisor重启{' '}
                <b className="num text-[#F59E0B]">{health?.supervisor?.restarts_total ?? 0}</b>
              </span>
            </div>
          )}
        </section>

        {/* Background Loop Supervisor Heartbeats */}
        <section className="terminal-panel p-3.5 xl:col-span-7 space-y-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <HeartPulse className="h-4 w-4 text-[#10B981]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">后台常驻循环 Supervisor 心跳</h2>
            </div>
            <button
              type="button"
              onClick={refreshAll}
              className="inline-flex items-center gap-1 rounded border border-white/[0.09] bg-[#0C0F16] px-2 py-0.5 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
            >
              <RefreshCw
                className={`h-3 w-3 ${healthQuery.isFetching ? 'animate-spin text-[#3B82F6]' : ''}`}
              />
              刷新全态
            </button>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-3 gap-2">
            {supervisorLoops.length > 0 ? (
              supervisorLoops.map(([name, info]) => {
                const ok = info.state === 'running';
                return (
                  <div
                    key={name}
                    title={info.last_error || name}
                    className="rounded border border-white/[0.06] bg-[#0C0F16] px-2.5 py-2 space-y-1"
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="truncate text-[11.5px] font-medium text-[#F1F5F9]">
                        {formatLoopName(name)}
                      </span>
                      <span
                        className={`h-2 w-2 shrink-0 rounded-full ${
                          ok ? 'bg-[#10B981]' : 'bg-[#F59E0B]'
                        }`}
                      />
                    </div>
                    <div className="flex items-center justify-between text-[10.5px] text-[#64748B]">
                      <span className={ok ? 'text-[#10B981]' : 'text-[#F59E0B]'}>
                        {formatStatusLabel(info.state)}
                      </span>
                      <span className="num">重启 {info.restart_count ?? 0}</span>
                    </div>
                    {info.last_heartbeat_at && (
                      <div className="num text-[10px] text-[#64748B] truncate">
                        心跳 {fmtShortTime(info.last_heartbeat_at)}
                      </div>
                    )}
                  </div>
                );
              })
            ) : (
              <div className="col-span-full py-4 text-center text-xs text-[#64748B]">
                暂无后台循环状态数据
              </div>
            )}
          </div>
        </section>
      </div>

      {/* Row 2: 5.2M K-Line Coverage Dashboard + Sync Action Toolbar */}
      <section className="terminal-panel p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <HardDrive className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
            <h2 className="text-[13px] font-semibold text-[#F1F5F9]">K 线行情库健康与同步控制</h2>
            {syncStatus?.status === 'running' ? (
              <span className="rounded bg-[#3B82F6]/15 px-2 py-0.5 text-[10.5px] font-medium text-[#93C5FD]">
                状态：同步中
              </span>
            ) : coveragePct !== null && coveragePct < 80 ? (
              <span className="rounded bg-[#F43F5E]/15 border border-[#F43F5E]/30 px-2 py-0.5 text-[10.5px] font-semibold text-[#FDA4AF]">
                存在历史缺口
              </span>
            ) : (
              <span
                className={`rounded px-2 py-0.5 text-[10.5px] font-medium ${
                  syncStatus?.status === 'failed'
                    ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                    : 'bg-[#10B981]/15 text-[#10B981]'
                }`}
              >
                状态：{formatStatusLabel(syncStatus?.status || 'idle')}
              </span>
            )}
            {syncStatus?.last_success_trade_date && (
              <span className="num text-[11px] text-[#64748B]">
                最近同步：{syncStatus.last_success_trade_date}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={incrSyncMutation.isPending}
              onClick={() => incrSyncMutation.mutate()}
              className="inline-flex items-center gap-1 rounded bg-[#3B82F6] px-2.5 py-1 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
            >
              <Play className="h-3 w-3" /> 增量同步
            </button>
            <button
              type="button"
              disabled={checkMutation.isPending}
              onClick={() => checkMutation.mutate()}
              className="inline-flex items-center gap-1 rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#F1F5F9] hover:border-[#3B82F6]/60 disabled:opacity-50 cursor-pointer"
            >
              <Wrench className="h-3 w-3 text-[#3B82F6]" />
              {checkMutation.isPending ? '检查中...' : '完整性检查'}
            </button>
            <button
              type="button"
              disabled={enrichSyncMutation.isPending}
              onClick={() => enrichSyncMutation.mutate()}
              className="inline-flex items-center gap-1 rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#F1F5F9] hover:border-[#3B82F6]/60 disabled:opacity-50 cursor-pointer"
            >
              <Layers className="h-3 w-3 text-[#F59E0B]" /> 同步增强数据
            </button>
            <button
              type="button"
              disabled={fullSyncMutation.isPending}
              onClick={() => fullSyncMutation.mutate()}
              className="inline-flex items-center gap-1 rounded border border-[#F59E0B]/40 bg-[#F59E0B]/12 px-2.5 py-1 text-xs font-medium text-[#F59E0B] hover:bg-[#F59E0B]/20 disabled:opacity-50 cursor-pointer"
            >
              全量补缺
            </button>
          </div>
        </div>

        {/* Live Progress Bar when syncing */}
        {syncStatus?.status === 'running' && (
          <div className="rounded border border-[#3B82F6]/30 bg-[#0C0F16] p-2.5 space-y-1.5">
            <div className="flex items-center justify-between text-xs">
              <span className="text-[#93C5FD]">{syncStatus.message || '正在同步 K 线缓存...'}</span>
              <span className="num text-[#F1F5F9]">
                {syncStatus.synced_symbols ?? 0} / {syncStatus.total_symbols ?? 0} (
                {fmtNum(syncStatus.progress_pct, 1)}%)
              </span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-sm bg-white/[0.06]">
              <div
                className="h-full bg-[#3B82F6] transition-all"
                style={{ width: `${Math.min(100, Math.max(2, syncStatus.progress_pct ?? 0))}%` }}
              />
            </div>
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-center">
          <div className="lg:col-span-3 rounded border border-white/[0.06] bg-[#0C0F16] p-2">
            <EChartBox option={coverageGaugeOption} height={140} />
          </div>

          <div className="lg:col-span-9 grid grid-cols-2 sm:grid-cols-5 gap-2">
            {statsQuery.isLoading ? (
              Array.from({ length: 5 }).map((_, i) => <SkeletonCard key={i} lines={1} />)
            ) : (
              [
                { label: '覆盖股票数', val: fmtInt(stats?.symbol_count) },
                { label: 'K 线总行数', val: fmtInt(stats?.row_count) },
                { label: '最早交易日', val: stats?.min_date || '--' },
                { label: '最新交易日', val: stats?.max_date || '--' },
                {
                  label: '库占用体积',
                  val: stats?.db_size_mb != null ? `${fmtNum(stats.db_size_mb, 1)} MB` : '--',
                },
              ].map((kpi) => (
                <div
                  key={kpi.label}
                  className="rounded border border-white/[0.06] bg-[#0C0F16] px-3 py-3"
                >
                  <div className="text-[10.5px] text-[#64748B]">{kpi.label}</div>
                  <div className="num mt-1 text-[15px] font-bold text-[#F1F5F9]">{kpi.val}</div>
                </div>
              ))
            )}

            {/* Report Summary Strip */}
            <div className="col-span-2 sm:col-span-5 rounded border border-white/[0.06] bg-[#0C0F16] px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs text-[#94A3B8]">
              <span>
                最近成功同步：<b className="num text-[#F1F5F9]">{syncStatus?.last_success_trade_date || '--'}</b>
              </span>
              {report && report.status !== 'none' ? (
                <div className="flex flex-wrap items-center gap-3">
                  <span>
                    期望 <b className="num text-[#F1F5F9]">{fmtInt(report.total_expected)}</b>
                  </span>
                  <span>
                    实际 <b className="num text-[#10B981]">{fmtInt(report.total_actual)}</b>
                  </span>
                  <span>
                    缺失{' '}
                    <b className={`num ${(report.total_missing ?? 0) > 0 ? 'text-[#F59E0B]' : 'text-[#10B981]'}`}>
                      {fmtInt(report.total_missing)}
                    </b>
                  </span>
                </div>
              ) : (
                <span>尚未生成近 30 日完整性报告</span>
              )}
            </div>
          </div>
        </div>
      </section>

      {/* Row 3: 12-Dataset Enrichment & Daban Coverage Matrix */}
      <section className="terminal-panel p-3.5 space-y-2.5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Layers className="h-4 w-4 text-[#F59E0B]" strokeWidth={1.5} />
            <h2 className="text-[13px] font-semibold text-[#F1F5F9]">增强与打板数据集覆盖矩阵</h2>
            <span className="num text-[11px] text-[#64748B]">{enrichmentItems.length} 类</span>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-6 gap-2">
          {enrichmentItems.length > 0 ? (
            enrichmentItems.map((item) => {
              const rows =
                item.dataset === 'minute' ? item.row_count ?? 0 : item.total_rows ?? item.row_count ?? 0;
              const latest =
                item.dataset === 'minute'
                  ? item.latest_bar_time || '--'
                  : item.latest_trade_date || '--';
              const statusCls =
                item.status === 'success'
                  ? 'text-[#10B981] bg-[#10B981]/12'
                  : item.status === 'partial' || item.status === 'empty' || item.status === 'degraded'
                    ? 'text-[#F59E0B] bg-[#F59E0B]/12'
                    : item.status === 'failed'
                      ? 'text-[#F43F5E] bg-[#F43F5E]/12'
                      : 'text-[#64748B] bg-white/[0.05]';
              return (
                <div
                  key={item.dataset}
                  title={item.message ? `${item.label || item.dataset}：${item.message}` : undefined}
                  className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 space-y-1"
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="truncate text-xs font-medium text-[#F1F5F9]">
                      {item.label || item.dataset}
                    </span>
                    <span className={`shrink-0 rounded px-1.5 py-0.2 text-[10px] font-medium ${statusCls}`}>
                      {formatStatusLabel(item.status || 'none', 'dataset')}
                    </span>
                  </div>
                  <div className="num text-[11px] text-[#94A3B8] truncate">{latest}</div>
                  <div className="num text-xs font-semibold text-[#F1F5F9]">
                    {fmtInt(rows)} <span className="text-[10px] font-normal text-[#64748B]">行</span>
                  </div>
                </div>
              );
            })
          ) : (
            <div className="col-span-full py-6 text-center text-xs text-[#64748B]">
              暂无增强数据集同步状态
            </div>
          )}
        </div>
      </section>

      {/* Row 4: Sync Logs + JobManager + External Source Circuit Breaker */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Left: Sync Logs Paginated Table */}
        <section className="terminal-panel p-3.5 xl:col-span-7 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">同步任务历史日志</h2>
            </div>
            <div className="flex items-center gap-1 rounded border border-white/[0.08] bg-[#0C0F16] p-0.5 text-[11px]">
              {(['all', 'success', 'failed', 'running'] as const).map((f) => (
                <button
                  key={f}
                  type="button"
                  onClick={() => setLogFilter(f)}
                  className={`rounded px-2 py-0.5 cursor-pointer ${
                    logFilter === f ? 'bg-[#171D2A] text-[#F1F5F9]' : 'text-[#64748B]'
                  }`}
                >
                  {f === 'all' ? '全部' : f === 'success' ? '成功' : f === 'failed' ? '失败' : '运行中'}
                </button>
              ))}
            </div>
          </div>

          <div className="max-h-[340px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
            {filteredLogs.length === 0 ? (
              <div className="py-10 text-center text-xs text-[#64748B]">暂无同步任务记录</div>
            ) : (
              <table className="terminal-table">
                <thead>
                  <tr>
                    <th className="text-left">状态</th>
                    <th className="text-left">交易日</th>
                    <th className="text-left">模式</th>
                    <th className="text-right">成功/失败/总计</th>
                    <th className="text-right">开始时间</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredLogs.map((l, idx) => (
                    <tr key={l.task_id ?? idx}>
                      <td>
                        <span
                          className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                            l.status === 'success'
                              ? 'bg-[#10B981]/15 text-[#10B981]'
                              : l.status === 'failed'
                                ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                                : 'bg-[#F59E0B]/15 text-[#F59E0B]'
                          }`}
                        >
                          {formatStatusLabel(l.status, 'task')}
                        </span>
                      </td>
                      <td className="num text-xs text-[#F1F5F9]">{l.trade_date}</td>
                      <td className="text-[11px] text-[#94A3B8]">{formatTriggerMode(l.trigger_mode)}</td>
                      <td className="num text-right text-xs">
                        <span className="text-[#10B981]">{l.success_symbols ?? 0}</span>
                        <span className="text-[#64748B]"> / </span>
                        <span className={(l.failed_symbols ?? 0) > 0 ? 'text-[#F43F5E]' : 'text-[#64748B]'}>
                          {l.failed_symbols ?? 0}
                        </span>
                        <span className="text-[#64748B]"> / {l.total_symbols ?? 0}</span>
                      </td>
                      <td className="num text-right text-[11px] text-[#64748B]">
                        {fmtShortTime(l.started_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          <div className="flex items-center justify-between text-[11px] text-[#94A3B8]">
            <span>共 {logsQuery.data?.total ?? 0} 条记录</span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={logPage <= 1}
                onClick={() => setLogPage((p) => Math.max(1, p - 1))}
                className="rounded border border-white/[0.1] px-2 py-0.5 disabled:opacity-40 cursor-pointer"
              >
                上一页
              </button>
              <span className="num">
                {logPage} / {totalLogPages}
              </span>
              <button
                type="button"
                disabled={logPage >= totalLogPages}
                onClick={() => setLogPage((p) => Math.min(totalLogPages, p + 1))}
                className="rounded border border-white/[0.1] px-2 py-0.5 disabled:opacity-40 cursor-pointer"
              >
                下一页
              </button>
            </div>
          </div>
        </section>

        {/* Right: External IO Circuit Breaker + JobManager Async Jobs */}
        <section className="terminal-panel p-3.5 xl:col-span-5 space-y-3">
          <div className="space-y-2">
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-[#F59E0B]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">外部数据源熔断观测</h2>
            </div>

            {externalIoEntries.length > 0 ? (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                {externalIoEntries.map(([sourceName, info]) => {
                  const obj = (info && typeof info === 'object' ? info : {}) as Record<string, unknown>;
                  const state = String(obj.state ?? (obj.open ? 'open' : 'closed'));
                  const okCount = Number(obj.ok ?? 0);
                  const failures =
                    Number(obj.errors ?? 0) +
                    Number(obj.timeouts ?? 0) +
                    Number(obj.failures ?? obj.consecutive_failures ?? 0);
                  const totalCalls = Number(obj.calls ?? obj.total_calls ?? okCount + failures);
                  const isOpen = state === 'open' || Number(obj.circuit_open ?? 0) > 0;
                  return (
                    <div
                      key={sourceName}
                      title={sourceName}
                      className="rounded border border-white/[0.06] bg-[#0C0F16] p-2.5 text-xs space-y-1"
                    >
                      <div className="flex items-center justify-between gap-1">
                        <span className="font-medium text-[#F1F5F9] truncate">
                          {formatExternalSourceName(sourceName)}
                        </span>
                        <span
                          className={`shrink-0 rounded px-1.5 py-0.2 text-[10px] font-medium ${
                            isOpen
                              ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                              : 'bg-[#10B981]/15 text-[#10B981]'
                          }`}
                        >
                          {isOpen ? '熔断中' : '正常'}
                        </span>
                      </div>
                      <div className="flex items-center justify-between text-[10.5px] text-[#64748B]">
                        <span className="num">成功/失败：{okCount}/{failures}</span>
                        <span className="num">
                          {totalCalls > 0 ? `总调用 ${totalCalls}` : '空闲待命'}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="rounded border border-white/[0.06] bg-[#0C0F16] py-5 text-center text-xs text-[#64748B]">
                全部外部数据源通道正常，无熔断记录
              </div>
            )}
          </div>

          {/* Async JobManager Queue */}
          <div className="space-y-2 border-t border-white/[0.06] pt-2.5">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold text-[#F1F5F9]">近期异步后台任务（JobManager）</h3>
              <span className="num text-[11px] text-[#64748B]">
                {(jobsQuery.data?.items ?? []).length} 项
              </span>
            </div>

            <div className="max-h-[190px] overflow-auto rounded border border-white/[0.06] bg-[#0C0F16]">
              {(jobsQuery.data?.items ?? []).length === 0 ? (
                <div className="py-6 text-center text-xs text-[#64748B]">暂无异步后台任务</div>
              ) : (
                <table className="terminal-table">
                  <thead>
                    <tr>
                      <th className="text-left">类型</th>
                      <th className="text-left">状态</th>
                      <th className="text-right">创建时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(jobsQuery.data?.items ?? []).slice(0, 12).map((j) => (
                      <tr key={j.id}>
                        <td className="text-[11px] text-[#F1F5F9]">{formatJobKind(j.kind)}</td>
                        <td>
                          <span
                            className={`rounded px-1.5 py-0.2 text-[10px] font-medium ${
                              j.status === 'succeeded'
                                ? 'bg-[#10B981]/15 text-[#10B981]'
                                : j.status === 'failed'
                                  ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                                  : 'bg-[#3B82F6]/15 text-[#93C5FD]'
                            }`}
                          >
                            {formatStatusLabel(j.status, 'task')}
                          </span>
                        </td>
                        <td className="num text-right text-[10.5px] text-[#64748B]">
                          {fmtShortTime(j.created_at)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
