import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import {
  getAlphaWriteToken,
  setAlphaWriteToken,
  subscribeAuthRequired,
} from '@/lib/api';
import {
  MarketSessionInfo,
  normalizeSymbol,
  resolveMarketSessionInfo,
} from '@/lib/format';
import type { MonitorMessage, ScreeningChannel, WorkspaceTab } from '@/lib/types';
import { useRealtimeWebSocket, WsConnectionState, WsRealtimeMessage } from '@/lib/ws';

export interface ToastItem {
  id: string;
  message: string;
  variant: 'info' | 'success' | 'warning' | 'error';
}

interface TerminalContextValue {
  activeTab: WorkspaceTab;
  setActiveTab: (tab: WorkspaceTab) => void;
  screeningChannel: ScreeningChannel;
  setScreeningChannel: (ch: ScreeningChannel) => void;
  sidebarCollapsed: boolean;
  toggleSidebar: () => void;
  drawerStock: { symbol: string; name?: string } | null;
  openStockDrawer: (symbol: string, name?: string) => void;
  closeStockDrawer: () => void;
  commandOpen: boolean;
  setCommandOpen: (open: boolean) => void;
  tokenModalOpen: boolean;
  tokenModalReason: string | null;
  openTokenModal: (reason?: string) => void;
  closeTokenModal: () => void;
  hasWriteToken: boolean;
  saveWriteToken: (token: string) => void;
  toasts: ToastItem[];
  pushToast: (message: string, variant?: ToastItem['variant']) => void;
  dismissToast: (id: string) => void;
  marketSession: MarketSessionInfo;
  updateServerSession: (session?: string | null, clock?: string | null) => void;
  wsStatus: WsConnectionState;
  liveMonitorMessages: MonitorMessage[];
}

const TerminalContext = createContext<TerminalContextValue | null>(null);

function parseInitialRoute(): { tab: WorkspaceTab; channel: ScreeningChannel } {
  const params = new URLSearchParams(window.location.search);
  const raw = (params.get('tab') || '').toLowerCase();
  if (raw === 'daban') return { tab: 'daban', channel: 'strategy' };
  if (raw === 'screening' || raw === 'funnel') return { tab: 'screening', channel: 'strategy' };
  if (raw === 'hotai') return { tab: 'screening', channel: 'hotai' };
  if (raw === 'notice') return { tab: 'screening', channel: 'notice' };
  if (raw === 'paper') return { tab: 'paper', channel: 'strategy' };
  if (raw === 'agent') return { tab: 'agent', channel: 'strategy' };
  if (raw === 'data') return { tab: 'data', channel: 'strategy' };
  return { tab: 'market', channel: 'strategy' };
}

export function TerminalProvider({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const initial = useMemo(parseInitialRoute, []);

  const [activeTab, setActiveTabState] = useState<WorkspaceTab>(initial.tab);
  const [screeningChannel, setScreeningChannel] = useState<ScreeningChannel>(initial.channel);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [drawerStock, setDrawerStock] = useState<{ symbol: string; name?: string } | null>(null);
  const [commandOpen, setCommandOpen] = useState(false);
  const [tokenModalOpen, setTokenModalOpen] = useState(false);
  const [tokenModalReason, setTokenModalReason] = useState<string | null>(null);
  const [hasWriteToken, setHasWriteToken] = useState<boolean>(() => Boolean(getAlphaWriteToken()));
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [serverSessionRaw, setServerSessionRaw] = useState<{
    session?: string | null;
    clock?: string | null;
  }>({});
  const [clockTick, setClockTick] = useState(0);
  const [liveMonitorMessages, setLiveMonitorMessages] = useState<MonitorMessage[]>([]);

  const pushToast = useCallback(
    (message: string, variant: ToastItem['variant'] = 'info') => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [...prev.slice(-4), { id, message, variant }]);
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, 4200);
    },
    [],
  );

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const setActiveTab = useCallback((tab: WorkspaceTab) => {
    setActiveTabState(tab);
    const url = new URL(window.location.href);
    url.searchParams.set('tab', tab);
    window.history.replaceState({}, '', url.toString());
  }, []);

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsed((v) => !v);
  }, []);

  const openStockDrawer = useCallback((symbol: string, name?: string) => {
    const clean = normalizeSymbol(symbol);
    if (!clean) return;
    setDrawerStock({ symbol: clean, name });
  }, []);

  const closeStockDrawer = useCallback(() => {
    setDrawerStock(null);
  }, []);

  const openTokenModal = useCallback((reason?: string) => {
    setTokenModalReason(reason ?? null);
    setTokenModalOpen(true);
  }, []);

  const closeTokenModal = useCallback(() => {
    setTokenModalOpen(false);
    setTokenModalReason(null);
  }, []);

  const saveWriteToken = useCallback(
    (token: string) => {
      const clean = setAlphaWriteToken(token);
      setHasWriteToken(Boolean(clean));
      closeTokenModal();
      pushToast(clean ? '写口令已保存至当前会话' : '已清除当前会话写口令', 'success');
    },
    [closeTokenModal, pushToast],
  );

  const updateServerSession = useCallback(
    (session?: string | null, clock?: string | null) => {
      if (!session && !clock) return;
      setServerSessionRaw((prev) => {
        if (prev.session === session && prev.clock === clock) return prev;
        return { session: session ?? prev.session, clock: clock ?? prev.clock };
      });
    },
    [],
  );

  // Subscribe to global 403 auth-required signals from apiRequest
  useEffect(() => {
    return subscribeAuthRequired((msg) => {
      openTokenModal(msg);
    });
  }, [openTokenModal]);

  // Update market clock every 30s
  useEffect(() => {
    const timer = window.setInterval(() => setClockTick((n) => n + 1), 30_000);
    return () => window.clearInterval(timer);
  }, []);

  // Global keyboard shortcuts: Cmd+K / Ctrl+K for stock search, Esc to close modals/drawer
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setCommandOpen((v) => !v);
        return;
      }
      if (e.key === 'Escape') {
        if (commandOpen) {
          setCommandOpen(false);
        } else if (tokenModalOpen) {
          closeTokenModal();
        } else if (drawerStock) {
          closeStockDrawer();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [commandOpen, tokenModalOpen, drawerStock, closeTokenModal, closeStockDrawer]);

  const handleWsMessage = useCallback(
    (msg: WsRealtimeMessage) => {
      if (msg.event === 'snapshot' && msg.data && typeof msg.data === 'object') {
        const snap = msg.data as {
          funnel?: { market_session?: string | null; china_time?: string | null };
          hot_concepts?: unknown;
          hot_stocks?: unknown;
        };
        if (snap.funnel) {
          queryClient.setQueryData(['funnel', ''], snap.funnel);
          if (snap.funnel.market_session) {
            updateServerSession(snap.funnel.market_session, snap.funnel.china_time);
          }
        }
        if (snap.hot_concepts) {
          queryClient.setQueryData(['hot-concepts'], snap.hot_concepts);
        }
        if (snap.hot_stocks) {
          queryClient.setQueryData(['hot-stocks'], snap.hot_stocks);
        }
      } else if (msg.event === 'monitor_update' && msg.data && typeof msg.data === 'object') {
        const item = msg.data as MonitorMessage;
        setLiveMonitorMessages((prev) => [item, ...prev].slice(0, 50));
        queryClient.invalidateQueries({ queryKey: ['agent-monitor-messages'] });
        pushToast('Hermes 主线雷达收到新推送', 'info');
      }
    },
    [queryClient, updateServerSession, pushToast],
  );

  const { status: wsStatus } = useRealtimeWebSocket(handleWsMessage);

  const marketSession = useMemo(() => {
    void clockTick;
    return resolveMarketSessionInfo(serverSessionRaw.session, serverSessionRaw.clock);
  }, [serverSessionRaw, clockTick]);

  const value = useMemo<TerminalContextValue>(
    () => ({
      activeTab,
      setActiveTab,
      screeningChannel,
      setScreeningChannel,
      sidebarCollapsed,
      toggleSidebar,
      drawerStock,
      openStockDrawer,
      closeStockDrawer,
      commandOpen,
      setCommandOpen,
      tokenModalOpen,
      tokenModalReason,
      openTokenModal,
      closeTokenModal,
      hasWriteToken,
      saveWriteToken,
      toasts,
      pushToast,
      dismissToast,
      marketSession,
      updateServerSession,
      wsStatus,
      liveMonitorMessages,
    }),
    [
      activeTab,
      setActiveTab,
      screeningChannel,
      sidebarCollapsed,
      toggleSidebar,
      drawerStock,
      openStockDrawer,
      closeStockDrawer,
      commandOpen,
      tokenModalOpen,
      tokenModalReason,
      openTokenModal,
      closeTokenModal,
      hasWriteToken,
      saveWriteToken,
      toasts,
      pushToast,
      dismissToast,
      marketSession,
      updateServerSession,
      wsStatus,
      liveMonitorMessages,
    ],
  );

  return <TerminalContext.Provider value={value}>{children}</TerminalContext.Provider>;
}

export function useTerminal(): TerminalContextValue {
  const ctx = useContext(TerminalContext);
  if (!ctx) throw new Error('useTerminal must be used inside TerminalProvider');
  return ctx;
}
