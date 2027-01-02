import { KeyRound, Lock, Search, Wifi, WifiOff } from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';
import type { WorkspaceTab } from '@/lib/types';

const WORKSPACE_TITLES: Record<WorkspaceTab, { title: string; subtitle: string }> = {
  market: { title: '市场总览 & 情绪雷达', subtitle: '全市场宽度 · 六阶段周期 · 主力与北向资金' },
  daban: { title: '打板与游资复盘台', subtitle: '连板天梯 · 涨跌炸板 · 龙虎榜与择时风控' },
  screening: { title: '选股工作台', subtitle: '自适应策略 · 热门智能 AI · 公告驱动 · 三池协同' },
  paper: { title: '模拟交易终端', subtitle: '实盘映射风控 · 净值与回撤归因' },
  agent: { title: 'Hermes AI 监控', subtitle: '主线雷达实时推送 · 自动化诊断任务' },
  data: { title: '数据与系统运维中心', subtitle: 'PostgreSQL 集群 · 520万K线健康 · 外部源熔断观测' },
};

export function Topbar() {
  const {
    activeTab,
    setCommandOpen,
    marketSession,
    wsStatus,
    hasWriteToken,
    openTokenModal,
  } = useTerminal();

  const meta = WORKSPACE_TITLES[activeTab];

  const sessionDotColor =
    marketSession.session === 'open'
      ? 'bg-[#10B981]'
      : marketSession.session === 'pre' || marketSession.session === 'lunch'
        ? 'bg-[#F59E0B]'
        : 'bg-[#64748B]';

  const wsBadge =
    wsStatus === 'connected'
      ? { icon: Wifi, label: '实时连线', cls: 'text-[#10B981] border-[#10B981]/25 bg-[#10B981]/8' }
      : wsStatus === 'reconnecting' || wsStatus === 'connecting'
        ? { icon: Wifi, label: '重连中', cls: 'text-[#F59E0B] border-[#F59E0B]/25 bg-[#F59E0B]/8' }
        : { icon: WifiOff, label: '已断开', cls: 'text-[#94A3B8] border-white/[0.08] bg-white/[0.03]' };
  const WsIcon = wsBadge.icon;

  return (
    <header className="flex h-[44px] shrink-0 items-center justify-between gap-3 border-b border-white/[0.07] bg-[#0C0F16] px-4">
      {/* Left: Workspace Title */}
      <div className="flex items-baseline gap-2.5 min-w-0">
        <h1 className="truncate text-[14px] font-semibold tracking-tight text-[#F1F5F9]">
          {meta.title}
        </h1>
        <span className="hidden xl:inline truncate text-[11px] text-[#64748B]">
          {meta.subtitle}
        </span>
      </div>

      {/* Center: Global Cmd+K Stock Search Trigger */}
      <button
        type="button"
        onClick={() => setCommandOpen(true)}
        className="flex h-[28px] w-[260px] md:w-[320px] items-center justify-between gap-2 rounded border border-white/[0.09] bg-[#11151E] px-2.5 text-xs text-[#64748B] transition-colors hover:border-[#3B82F6]/50 hover:text-[#94A3B8] cursor-pointer"
      >
        <span className="flex items-center gap-2 truncate">
          <Search className="h-3.5 w-3.5 shrink-0 text-[#64748B]" strokeWidth={1.5} />
          <span className="truncate">搜代码 / 名称直达 360° 档案...</span>
        </span>
        <kbd className="num shrink-0 rounded border border-white/[0.1] bg-[#090B10] px-1.5 py-0.2 text-[10px] text-[#94A3B8]">
          ⌘K
        </kbd>
      </button>

      {/* Right: Live Market Session, WebSocket & Write Token */}
      <div className="flex items-center gap-2 shrink-0">
        {/* Market Session Pulse */}
        <div
          title={`北京时间 ${marketSession.clock}（${marketSession.source === 'server' ? '服务端交易日历' : '东八区本地兜底'}）`}
          className="flex h-[26px] items-center gap-1.5 rounded border border-white/[0.08] bg-[#11151E] px-2.5 text-[11px]"
        >
          <span
            className={`h-1.5 w-1.5 rounded-full ${sessionDotColor} ${
              marketSession.isOpen ? 'animate-pulse-dot' : ''
            }`}
          />
          <span className="font-medium text-[#F1F5F9]">{marketSession.label}</span>
          <span className="num text-[#64748B]">{marketSession.clock}</span>
        </div>

        {/* WebSocket Status */}
        <div
          title={`WebSocket /ws/realtime 状态：${wsStatus}`}
          className={`hidden sm:flex h-[26px] items-center gap-1.5 rounded border px-2 text-[11px] font-medium ${wsBadge.cls}`}
        >
          <WsIcon className="h-3 w-3" strokeWidth={1.5} />
          <span>{wsBadge.label}</span>
        </div>

        {/* Write Token Unlock Button */}
        <button
          type="button"
          onClick={() => openTokenModal()}
          title={
            hasWriteToken
              ? '已配置写操作口令（仅保存在当前会话 sessionStorage）'
              : '点击配置写操作口令（X-Alpha-Token）'
          }
          className={`flex h-[26px] items-center gap-1.5 rounded border px-2.5 text-[11px] font-medium transition-colors cursor-pointer ${
            hasWriteToken
              ? 'border-[#3B82F6]/40 bg-[#3B82F6]/15 text-[#93C5FD] hover:bg-[#3B82F6]/25'
              : 'border-white/[0.09] bg-[#11151E] text-[#94A3B8] hover:border-white/[0.18] hover:text-[#F1F5F9]'
          }`}
        >
          {hasWriteToken ? (
            <KeyRound className="h-3 w-3 text-[#3B82F6]" strokeWidth={1.5} />
          ) : (
            <Lock className="h-3 w-3 text-[#64748B]" strokeWidth={1.5} />
          )}
          <span>{hasWriteToken ? '口令已解锁' : '写口令'}</span>
        </button>
      </div>
    </header>
  );
}
