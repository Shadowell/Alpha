import { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Bot,
  Play,
  Radio,
  Save,
  SlidersHorizontal,
  Sparkles,
  Square,
  Terminal,
} from 'lucide-react';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { SkeletonCard } from '@/components/common/Skeleton';
import { StockBadge } from '@/components/common/StockBadge';
import { useTerminal } from '@/context/TerminalContext';
import { apiRequest, apiRequestJob, formatJobProgress } from '@/lib/api';
import { fmtShortTime, formatStatusLabel, STOCK_CODE_REGEX } from '@/lib/format';
import type { AgentStatus, AgentTaskItem, MonitorConfig, MonitorMessage } from '@/lib/types';

function extractCodesWithNames(text: string): Array<{ symbol: string; name?: string }> {
  const seen = new Map<string, string | undefined>();
  // First capture "600519 贵州茅台" or "贵州茅台(600519)" patterns
  const pairRe = /\b((?:00|30|60|68|43|83|87|92)\d{4})\s+([^\s：:()（）,，。;；]{2,6})/g;
  let m: RegExpExecArray | null;
  while ((m = pairRe.exec(text)) !== null) {
    if (!seen.has(m[1])) seen.set(m[1], m[2]);
  }
  // Then capture any standalone 6-digit stock code
  const bareRe = new RegExp(STOCK_CODE_REGEX.source, 'g');
  while ((m = bareRe.exec(text)) !== null) {
    if (!seen.has(m[1])) seen.set(m[1], undefined);
  }
  return Array.from(seen.entries()).map(([symbol, name]) => ({ symbol, name }));
}

function RichStockText({
  text,
  onPickStock,
}: {
  text: string;
  onPickStock: (symbol: string) => void;
}) {
  const parts = text.split(/(\b(?:00|30|60|68|43|83|87|92)\d{4}\b)/g);
  return (
    <span className="whitespace-pre-wrap break-words leading-relaxed">
      {parts.map((part, idx) =>
        /^(?:00|30|60|68|43|83|87|92)\d{4}$/.test(part) ? (
          <button
            key={`${part}-${idx}`}
            type="button"
            onClick={() => onPickStock(part)}
            className="num mx-0.5 inline-flex items-center rounded border border-[#3B82F6]/40 bg-[#3B82F6]/15 px-1.5 py-0.2 text-[11px] font-semibold text-[#93C5FD] hover:bg-[#3B82F6]/30 cursor-pointer"
          >
            {part}
          </button>
        ) : (
          <span key={idx}>{part}</span>
        ),
      )}
    </span>
  );
}

const TASK_TYPE_LABELS: Record<string, string> = {
  daily_review: '盘后复盘',
  notice_review: '公告复盘',
  full_diagnosis: '全面诊断',
};

export function AgentWorkspace() {
  const { openStockDrawer, pushToast, liveMonitorMessages } = useTerminal();
  const queryClient = useQueryClient();

  const [todayOnly, setTodayOnly] = useState(true);
  const [intervalMin, setIntervalMin] = useState(10);
  const [promptDraft, setPromptDraft] = useState('');
  const [promptExpanded, setPromptExpanded] = useState(false);
  const [runProgress, setRunProgress] = useState<string | null>(null);

  const statusQuery = useQuery({
    queryKey: ['agent-status'],
    queryFn: () => apiRequest<AgentStatus>('/api/agent/status'),
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  });

  const tasksQuery = useQuery({
    queryKey: ['agent-tasks'],
    queryFn: () => apiRequest<{ items: AgentTaskItem[] }>('/api/agent/tasks?limit=20'),
    staleTime: 20_000,
  });

  const configQuery = useQuery({
    queryKey: ['agent-monitor-config'],
    queryFn: () => apiRequest<MonitorConfig>('/api/agent/monitor/config'),
    staleTime: 30_000,
  });

  const messagesQuery = useQuery({
    queryKey: ['agent-monitor-messages', todayOnly],
    queryFn: () =>
      apiRequest<{ items: MonitorMessage[]; total: number }>(
        `/api/agent/monitor/messages?limit=50&today_only=${todayOnly ? 'true' : 'false'}`,
      ),
    staleTime: 15_000,
  });

  useEffect(() => {
    if (configQuery.data) {
      setIntervalMin(configQuery.data.interval_minutes || 10);
      setPromptDraft(configQuery.data.system_prompt || '');
    }
  }, [configQuery.data]);

  const saveConfigMutation = useMutation({
    mutationFn: (patch: Partial<MonitorConfig>) =>
      apiRequest<MonitorConfig>('/api/agent/monitor/config', {
        method: 'POST',
        body: JSON.stringify(patch),
      }),
    onSuccess: () => {
      pushToast('监控配置已更新', 'success');
      queryClient.invalidateQueries({ queryKey: ['agent-monitor-config'] });
      queryClient.invalidateQueries({ queryKey: ['agent-status'] });
    },
    onError: (err: Error) => pushToast(`配置保存失败：${err.message}`, 'error'),
  });

  const stopMonitorMutation = useMutation({
    mutationFn: () => apiRequest('/api/agent/monitor/stop', { method: 'POST' }),
    onSuccess: () => {
      pushToast('主线智能监控已停止', 'info');
      queryClient.invalidateQueries({ queryKey: ['agent-monitor-config'] });
    },
    onError: (err: Error) => pushToast(`停止失败：${err.message}`, 'error'),
  });

  const triggerMonitorMutation = useMutation({
    mutationFn: () => apiRequest('/api/agent/monitor/trigger', { method: 'POST', timeoutMs: 90_000 }),
    onSuccess: () => {
      pushToast('主线雷达扫描完成', 'success');
      queryClient.invalidateQueries({ queryKey: ['agent-monitor-messages'] });
    },
    onError: (err: Error) => pushToast(`触发监控失败：${err.message}`, 'error'),
  });

  const runTaskMutation = useMutation({
    mutationFn: async (taskType: 'daily_review' | 'notice_review' | 'full_diagnosis') => {
      setRunProgress(`正在执行「${TASK_TYPE_LABELS[taskType]}」...`);
      return apiRequestJob(
        '/api/agent/run',
        {
          method: 'POST',
          body: JSON.stringify({ task_type: taskType, params: {} }),
        },
        {
          intervalMs: 2000,
          onProgress: (job) => setRunProgress(`任务进度：${formatJobProgress(job)}`),
        },
      );
    },
    onSuccess: () => {
      setRunProgress(null);
      pushToast('Hermes AI 诊断任务执行完成', 'success');
      queryClient.invalidateQueries({ queryKey: ['agent-tasks'] });
      queryClient.invalidateQueries({ queryKey: ['agent-status'] });
    },
    onError: (err: Error) => {
      setRunProgress(null);
      pushToast(`诊断任务失败：${err.message}`, 'error');
    },
  });

  // Merge WS live messages + HTTP messages cleanly
  const messages = useMemo(() => {
    const fetched = messagesQuery.data?.items ?? [];
    const seen = new Set<string>();
    const combined: MonitorMessage[] = [];
    for (const m of [...liveMonitorMessages, ...fetched]) {
      const key = String(m.id ?? m.message_id ?? `${m.created_at}-${m.content.slice(0, 32)}`);
      if (seen.has(key)) continue;
      seen.add(key);
      combined.push(m);
    }
    return combined;
  }, [liveMonitorMessages, messagesQuery.data?.items]);

  const status = statusQuery.data;
  const monitorEnabled = Boolean(configQuery.data?.enabled);
  const modeLabel = status?.hermes_agent_available
    ? 'Hermes Agent'
    : status?.llm_available
      ? 'LLM 模式'
      : '规则引擎';

  return (
    <div className="space-y-3">
      {/* Top Hermes Runtime & Manual Diagnosis Ribbon */}
      <section className="terminal-panel px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <div className="flex items-center gap-2">
            <Bot className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
            <span className="font-semibold text-[#F1F5F9]">Hermes 运行态</span>
            <span
              className={`inline-flex items-center gap-1.5 rounded px-2 py-0.5 text-[11px] font-medium ${
                status?.running
                  ? 'bg-[#F59E0B]/15 text-[#F59E0B]'
                  : status?.llm_available || status?.hermes_agent_available
                    ? 'bg-[#10B981]/15 text-[#10B981]'
                    : 'bg-white/[0.06] text-[#94A3B8]'
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  status?.running ? 'bg-[#F59E0B] animate-pulse-dot' : 'bg-[#10B981]'
                }`}
              />
              {status?.running ? '执行中' : '就绪'} · {modeLabel}
            </span>
          </div>
          {status?.last_run && (
            <span className="text-[#94A3B8]">
              上次任务：{fmtShortTime(status.last_run.finished_at)}（
              {formatStatusLabel(status.last_run.status, 'task')}）
            </span>
          )}
          {runProgress && <span className="text-[#3B82F6] font-medium">{runProgress}</span>}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {(['daily_review', 'notice_review', 'full_diagnosis'] as const).map((tt) => (
            <button
              key={tt}
              type="button"
              disabled={runTaskMutation.isPending}
              onClick={() => runTaskMutation.mutate(tt)}
              className="inline-flex items-center gap-1 rounded border border-white/[0.1] bg-[#0C0F16] px-2.5 py-1 text-xs text-[#F1F5F9] hover:border-[#3B82F6]/60 disabled:opacity-50 cursor-pointer"
            >
              <Sparkles className="h-3 w-3 text-[#3B82F6]" strokeWidth={1.5} />
              {TASK_TYPE_LABELS[tt]}
            </button>
          ))}
        </div>
      </section>

      {/* Main 2-Column Layout: Left Radar Feed + Right Config & Task History */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-3">
        {/* Left: Mainline Radar Timeline */}
        <section className="terminal-panel p-3.5 xl:col-span-8 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Radio
                className={`h-4 w-4 ${monitorEnabled ? 'text-[#10B981]' : 'text-[#64748B]'}`}
                strokeWidth={1.5}
              />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">主线雷达推送时间轴</h2>
              <span className="num rounded bg-white/[0.06] px-1.5 py-0.5 text-[10.5px] text-[#94A3B8]">
                {messages.length} 条
              </span>
            </div>

            <div className="flex items-center gap-2">
              <div className="flex rounded border border-white/[0.08] bg-[#0C0F16] p-0.5 text-[11px]">
                <button
                  type="button"
                  onClick={() => setTodayOnly(true)}
                  className={`rounded px-2 py-0.5 cursor-pointer ${
                    todayOnly ? 'bg-[#171D2A] text-[#F1F5F9]' : 'text-[#64748B]'
                  }`}
                >
                  仅今日
                </button>
                <button
                  type="button"
                  onClick={() => setTodayOnly(false)}
                  className={`rounded px-2 py-0.5 cursor-pointer ${
                    !todayOnly ? 'bg-[#171D2A] text-[#F1F5F9]' : 'text-[#64748B]'
                  }`}
                >
                  全部历史
                </button>
              </div>
              <button
                type="button"
                disabled={triggerMonitorMutation.isPending}
                onClick={() => triggerMonitorMutation.mutate()}
                className="inline-flex items-center gap-1 rounded bg-[#3B82F6] px-2.5 py-1 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
              >
                <Play className="h-3 w-3" />
                {triggerMonitorMutation.isPending ? '雷达扫描中...' : '手动扫描一次'}
              </button>
            </div>
          </div>

          {messagesQuery.isLoading ? (
            <div className="space-y-2.5">
              <SkeletonCard lines={4} />
              <SkeletonCard lines={4} />
            </div>
          ) : messagesQuery.isError ? (
            <ErrorBlock
              title="监控消息流加载失败"
              message={(messagesQuery.error as Error).message}
              onRetry={() => messagesQuery.refetch()}
            />
          ) : messages.length === 0 ? (
            <div className="flex min-h-[420px] flex-col items-center justify-center gap-3 rounded border border-dashed border-white/[0.08] bg-[#0C0F16]/75 px-6 py-10 text-center">
              <div className="flex h-10 w-10 items-center justify-center rounded-full border border-[#3B82F6]/30 bg-[#3B82F6]/12">
                <Radio className="h-5 w-5 text-[#3B82F6]" strokeWidth={1.5} />
              </div>
              <div className="space-y-1 max-w-sm">
                <div className="text-xs font-semibold text-[#F1F5F9]">
                  {todayOnly ? '今日暂无主线雷达推送消息' : '暂无历史主线雷达推送消息'}
                </div>
                <p className="text-[11px] leading-relaxed text-[#94A3B8]">
                  Hermes 盘中主线雷达会自动提炼最强题材逻辑链与核心个股（自动识别 6 位代码直达 360° K 线档案）。
                </p>
              </div>
              <div className="flex items-center gap-2 pt-1">
                <button
                  type="button"
                  disabled={triggerMonitorMutation.isPending}
                  onClick={() => triggerMonitorMutation.mutate()}
                  className="inline-flex items-center gap-1.5 rounded bg-[#3B82F6] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#2563EB] disabled:opacity-50 cursor-pointer"
                >
                  <Play className="h-3.5 w-3.5" />
                  {triggerMonitorMutation.isPending ? '雷达扫描中...' : '立即手动扫描一次'}
                </button>
                {todayOnly && (
                  <button
                    type="button"
                    onClick={() => setTodayOnly(false)}
                    className="rounded border border-white/[0.1] bg-[#11151E] px-3 py-1.5 text-xs text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
                  >
                    查看全部历史
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div className="space-y-2.5 max-h-[640px] overflow-y-auto pr-1">
              {messages.map((m, idx) => {
                const detectedStocks = extractCodesWithNames(m.content || '');
                return (
                  <article
                    key={String(m.id ?? m.message_id ?? idx)}
                    className="rounded border border-white/[0.07] bg-[#0C0F16] p-3 space-y-2"
                  >
                    <div className="flex items-center justify-between gap-2 border-b border-white/[0.05] pb-1.5">
                      <span className="num text-[11px] text-[#94A3B8]">
                        {fmtShortTime(m.created_at)}
                      </span>
                      <span
                        className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                          m.trigger === 'manual'
                            ? 'bg-[#3B82F6]/15 text-[#93C5FD]'
                            : 'bg-white/[0.06] text-[#94A3B8]'
                        }`}
                      >
                        {m.trigger === 'manual' ? '手动触发' : '自动轮询'}
                      </span>
                    </div>

                    {detectedStocks.length > 0 && (
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-[10.5px] text-[#64748B]">提及标的：</span>
                        {detectedStocks.slice(0, 12).map((st) => (
                          <StockBadge
                            key={st.symbol}
                            symbol={st.symbol}
                            name={st.name}
                            compact
                          />
                        ))}
                      </div>
                    )}

                    <div className="text-xs text-[#E2E8F0]">
                      <RichStockText
                        text={m.content || ''}
                        onPickStock={(sym) => openStockDrawer(sym)}
                      />
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>

        {/* Right: Monitor Configuration + Agent Tasks History */}
        <div className="xl:col-span-4 space-y-3">
          {/* Monitor Settings */}
          <section className="terminal-panel p-3.5 space-y-3">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <SlidersHorizontal className="h-4 w-4 text-[#3B82F6]" strokeWidth={1.5} />
                <h2 className="text-[13px] font-semibold text-[#F1F5F9]">雷达调度与提示词</h2>
              </div>
              <span
                className={`rounded px-2 py-0.5 text-[10.5px] font-medium ${
                  monitorEnabled
                    ? 'bg-[#10B981]/15 text-[#10B981]'
                    : 'bg-white/[0.06] text-[#94A3B8]'
                }`}
              >
                {monitorEnabled ? '监控运行中' : '已停止'}
              </span>
            </div>

            <div className="flex items-center gap-2">
              <label className="text-xs text-[#94A3B8] shrink-0">轮询间隔</label>
              <select
                aria-label="监控轮询间隔"
                value={intervalMin}
                onChange={(e) => setIntervalMin(Number(e.target.value) || 10)}
                className="num flex-1 rounded border border-white/[0.1] bg-[#0C0F16] px-2 py-1 text-xs text-[#F1F5F9]"
              >
                {[5, 10, 15, 30, 60].map((v) => (
                  <option key={v} value={v}>
                    每 {v} 分钟
                  </option>
                ))}
              </select>
              {monitorEnabled ? (
                <button
                  type="button"
                  disabled={stopMonitorMutation.isPending}
                  onClick={() => stopMonitorMutation.mutate()}
                  className="inline-flex items-center gap-1 rounded border border-[#F43F5E]/40 bg-[#F43F5E]/15 px-2.5 py-1 text-xs font-medium text-[#FDA4AF] hover:bg-[#F43F5E]/25 cursor-pointer"
                >
                  <Square className="h-3 w-3" /> 停止
                </button>
              ) : (
                <button
                  type="button"
                  disabled={saveConfigMutation.isPending}
                  onClick={() =>
                    saveConfigMutation.mutate({ enabled: true, interval_minutes: intervalMin })
                  }
                  className="inline-flex items-center gap-1 rounded bg-[#10B981] px-2.5 py-1 text-xs font-medium text-[#090B10] hover:bg-[#059669] cursor-pointer"
                >
                  <Play className="h-3 w-3" /> 启动
                </button>
              )}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-medium text-[#94A3B8]">系统提示词</span>
                <button
                  type="button"
                  onClick={() => setPromptExpanded((v) => !v)}
                  className="text-[11px] text-[#3B82F6] hover:underline cursor-pointer"
                >
                  {promptExpanded ? '收起编辑器' : '展开编辑'}
                </button>
              </div>
              {promptExpanded && (
                <>
                  <textarea
                    rows={8}
                    value={promptDraft}
                    onChange={(e) => setPromptDraft(e.target.value)}
                    className="w-full rounded border border-white/[0.1] bg-[#0C0F16] p-2 text-[11.5px] leading-relaxed text-[#F1F5F9] focus:border-[#3B82F6] focus:outline-none"
                  />
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={() => saveConfigMutation.mutate({ system_prompt: undefined })}
                      className="rounded border border-white/[0.09] px-2 py-1 text-[11px] text-[#94A3B8] hover:text-[#F1F5F9] cursor-pointer"
                    >
                      重置
                    </button>
                    <button
                      type="button"
                      disabled={saveConfigMutation.isPending}
                      onClick={() =>
                        saveConfigMutation.mutate({
                          interval_minutes: intervalMin,
                          system_prompt: promptDraft,
                        })
                      }
                      className="inline-flex items-center gap-1 rounded bg-[#3B82F6] px-2.5 py-1 text-[11px] font-medium text-white cursor-pointer"
                    >
                      <Save className="h-3 w-3" /> 保存配置
                    </button>
                  </div>
                </>
              )}
            </div>
          </section>

          {/* Task History Table */}
          <section className="terminal-panel p-3.5 space-y-2.5">
            <div className="flex items-center gap-2">
              <Terminal className="h-4 w-4 text-[#94A3B8]" strokeWidth={1.5} />
              <h2 className="text-[13px] font-semibold text-[#F1F5F9]">诊断任务运行历史</h2>
            </div>

            <div className="max-h-[340px] overflow-auto rounded border border-white/[0.07] bg-[#0C0F16]">
              {(tasksQuery.data?.items ?? []).length === 0 ? (
                <div className="py-10 text-center text-xs text-[#64748B]">尚无诊断运行记录</div>
              ) : (
                <table className="terminal-table">
                  <thead>
                    <tr>
                      <th className="text-left">任务</th>
                      <th className="text-left">状态</th>
                      <th className="text-right">耗时</th>
                      <th className="text-right">时间</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(tasksQuery.data?.items ?? []).map((t, i) => (
                      <tr key={t.id ?? i}>
                        <td className="text-xs text-[#F1F5F9]">
                          {TASK_TYPE_LABELS[t.task_type] || t.task_type}
                        </td>
                        <td>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                              t.status === 'success' || t.status === 'succeeded'
                                ? 'bg-[#10B981]/15 text-[#10B981]'
                                : t.status === 'failed'
                                  ? 'bg-[#F43F5E]/15 text-[#F43F5E]'
                                  : 'bg-[#F59E0B]/15 text-[#F59E0B]'
                            }`}
                          >
                            {formatStatusLabel(t.status, 'task')}
                          </span>
                        </td>
                        <td className="num text-right text-[11px] text-[#94A3B8]">
                          {t.elapsed_ms ? `${(t.elapsed_ms / 1000).toFixed(1)}s` : '--'}
                        </td>
                        <td className="num text-right text-[11px] text-[#64748B]">
                          {fmtShortTime(t.finished_at || t.started_at)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
