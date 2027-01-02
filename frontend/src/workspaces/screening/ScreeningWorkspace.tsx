import { Bell, Cpu, Sliders } from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';
import type { ScreeningChannel } from '@/lib/types';
import { HotAiChannel } from './HotAiChannel';
import { NoticeChannel } from './NoticeChannel';
import { StrategyChannel } from './StrategyChannel';

const CHANNELS: Array<{
  id: ScreeningChannel;
  label: string;
  desc: string;
  icon: typeof Sliders;
}> = [
  { id: 'strategy', label: '自适应策略中心', desc: 'AND 规则编排 · 全市场极速扫描 · 三池工作流', icon: Sliders },
  { id: 'hotai', label: '热门智能 AI', desc: '多因子评分 · TradingAgents 辩论决策', icon: Cpu },
  { id: 'notice', label: '公告驱动', desc: '利好关键词过滤 · LLM 公告筛选三池', icon: Bell },
];

export function ScreeningWorkspace() {
  const { screeningChannel, setScreeningChannel } = useTerminal();

  return (
    <div className="space-y-3">
      {/* 3-Channel Segmented Header */}
      <div className="terminal-panel p-1.5 flex flex-wrap items-center gap-1.5">
        {CHANNELS.map((ch) => {
          const Icon = ch.icon;
          const active = screeningChannel === ch.id;
          return (
            <button
              key={ch.id}
              type="button"
              onClick={() => setScreeningChannel(ch.id)}
              className={`flex flex-1 min-w-[200px] items-center gap-2.5 rounded px-3 py-2 text-left transition-colors cursor-pointer ${
                active
                  ? 'bg-[#171D2A] border border-[#3B82F6]/45 text-[#F1F5F9]'
                  : 'border border-transparent text-[#94A3B8] hover:bg-white/[0.03] hover:text-[#F1F5F9]'
              }`}
            >
              <Icon
                className={`h-4 w-4 shrink-0 ${active ? 'text-[#3B82F6]' : 'text-[#64748B]'}`}
                strokeWidth={1.5}
              />
              <div className="min-w-0">
                <div className="text-xs font-semibold">{ch.label}</div>
                <div className="truncate text-[10.5px] text-[#64748B]">{ch.desc}</div>
              </div>
            </button>
          );
        })}
      </div>

      {screeningChannel === 'strategy' && <StrategyChannel />}
      {screeningChannel === 'hotai' && <HotAiChannel />}
      {screeningChannel === 'notice' && <NoticeChannel />}
    </div>
  );
}
