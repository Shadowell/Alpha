import {
  Activity,
  Bot,
  ChevronLeft,
  ChevronRight,
  Database,
  Filter,
  Flame,
  LineChart,
} from 'lucide-react';
import { useTerminal } from '@/context/TerminalContext';
import type { WorkspaceTab } from '@/lib/types';

interface NavItem {
  id: WorkspaceTab;
  label: string;
  shortDesc: string;
  icon: typeof Activity;
}

const NAV_ITEMS: NavItem[] = [
  { id: 'market', label: '市场总览', shortDesc: '情绪雷达与宽度', icon: Activity },
  { id: 'daban', label: '打板复盘', shortDesc: '连板天梯与游资', icon: Flame },
  { id: 'screening', label: '选股工作台', shortDesc: '策略 / AI / 公告', icon: Filter },
  { id: 'paper', label: '模拟交易', shortDesc: '仓位与净值终端', icon: LineChart },
  { id: 'agent', label: 'Hermes 监控', shortDesc: '主线雷达与诊断', icon: Bot },
  { id: 'data', label: '数据运维', shortDesc: '库表健康与任务', icon: Database },
];

export function Sidebar() {
  const { activeTab, setActiveTab, sidebarCollapsed, toggleSidebar } = useTerminal();

  return (
    <aside
      aria-label="主工作区导航"
      className={`flex shrink-0 flex-col border-r border-white/[0.07] bg-[#0C0F16] transition-[width] duration-150 ${
        sidebarCollapsed ? 'w-[56px]' : 'w-[216px]'
      }`}
    >
      {/* Brand Header — aligned to 44px topbar height */}
      <div className="flex h-[44px] items-center justify-between border-b border-white/[0.07] px-3">
        <div className="flex items-center gap-2.5 overflow-hidden">
          <div className="flex h-6 w-6 shrink-0 items-center justify-center rounded bg-[#3B82F6] text-[12px] font-bold tracking-tight text-white">
            A
          </div>
          {!sidebarCollapsed && (
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <span className="text-[13px] font-semibold tracking-tight text-[#F1F5F9]">
                  ALPHA
                </span>
                <span className="rounded bg-white/[0.06] px-1 py-0.2 text-[9px] font-medium uppercase tracking-wider text-[#94A3B8]">
                  PRO
                </span>
              </div>
            </div>
          )}
        </div>
        <button
          type="button"
          onClick={toggleSidebar}
          aria-label={sidebarCollapsed ? '展开侧边栏' : '折叠侧边栏'}
          title={sidebarCollapsed ? '展开导航栏' : '折叠导航栏'}
          className="flex h-6 w-6 items-center justify-center rounded text-[#64748B] hover:bg-white/[0.06] hover:text-[#F1F5F9] cursor-pointer"
        >
          {sidebarCollapsed ? (
            <ChevronRight className="h-3.5 w-3.5" strokeWidth={1.5} />
          ) : (
            <ChevronLeft className="h-3.5 w-3.5" strokeWidth={1.5} />
          )}
        </button>
      </div>

      {/* Navigation List */}
      <nav className="flex-1 space-y-0.5 overflow-y-auto px-2 py-2.5">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = activeTab === item.id;
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setActiveTab(item.id)}
              title={sidebarCollapsed ? `${item.label} · ${item.shortDesc}` : undefined}
              aria-current={active ? 'page' : undefined}
              className={`group relative flex w-full items-center gap-2.5 rounded px-2.5 py-2 text-left transition-colors cursor-pointer ${
                active
                  ? 'bg-[#171D2A] text-[#F1F5F9]'
                  : 'text-[#94A3B8] hover:bg-white/[0.04] hover:text-[#F1F5F9]'
              }`}
            >
              {active && (
                <span
                  aria-hidden="true"
                  className="absolute left-0 top-1.5 bottom-1.5 w-[2.5px] rounded-r bg-[#3B82F6]"
                />
              )}
              <Icon
                className={`h-4 w-4 shrink-0 ${
                  active ? 'text-[#3B82F6]' : 'text-[#64748B] group-hover:text-[#94A3B8]'
                }`}
                strokeWidth={1.5}
              />
              {!sidebarCollapsed && (
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[12.5px] font-medium leading-tight">
                    {item.label}
                  </div>
                  <div className="truncate text-[10.5px] text-[#64748B] leading-tight mt-0.5">
                    {item.shortDesc}
                  </div>
                </div>
              )}
            </button>
          );
        })}
      </nav>

      {/* Bottom terminal footer */}
      {!sidebarCollapsed && (
        <div className="border-t border-white/[0.07] px-3 py-2.5 text-[10.5px] text-[#64748B] space-y-1">
          <div className="flex items-center justify-between">
            <span>快捷搜股</span>
            <kbd className="num rounded border border-white/[0.1] bg-[#11151E] px-1.5 py-0.5 text-[10px] text-[#94A3B8]">
              ⌘K
            </kbd>
          </div>
          <div className="flex items-center justify-between">
            <span>行情表格切股</span>
            <kbd className="num rounded border border-white/[0.1] bg-[#11151E] px-1.5 py-0.5 text-[10px] text-[#94A3B8]">
              ↑ / ↓
            </kbd>
          </div>
        </div>
      )}
    </aside>
  );
}
