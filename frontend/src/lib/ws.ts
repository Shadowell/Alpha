import { useEffect, useRef, useState } from 'react';

export type WsConnectionState = 'connecting' | 'connected' | 'reconnecting' | 'disconnected';

export interface WsRealtimeMessage {
  event: 'snapshot' | 'monitor_update' | string;
  data: unknown;
}

export function useRealtimeWebSocket(
  onMessage: (msg: WsRealtimeMessage) => void,
): { status: WsConnectionState; lastEventAt: string | null } {
  const [status, setStatus] = useState<WsConnectionState>('connecting');
  const [lastEventAt, setLastEventAt] = useState<string | null>(null);
  const handlerRef = useRef(onMessage);
  handlerRef.current = onMessage;

  useEffect(() => {
    let ws: WebSocket | null = null;
    let closedByEffect = false;
    let retryDelay = 1200;
    let retryTimer: number | null = null;

    const connect = () => {
      if (closedByEffect) return;
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const url = `${protocol}//${window.location.host}/ws/realtime`;
      setStatus((prev) => (prev === 'connected' ? 'connected' : 'connecting'));

      try {
        ws = new WebSocket(url);
      } catch {
        scheduleReconnect();
        return;
      }

      ws.onopen = () => {
        retryDelay = 1200;
        setStatus('connected');
      };

      ws.onmessage = (ev) => {
        try {
          const parsed = JSON.parse(String(ev.data)) as WsRealtimeMessage;
          setLastEventAt(new Date().toISOString());
          handlerRef.current(parsed);
        } catch {
          // ignore non-json frames
        }
      };

      ws.onerror = () => {
        ws?.close();
      };

      ws.onclose = () => {
        if (closedByEffect) return;
        setStatus('reconnecting');
        scheduleReconnect();
      };
    };

    const scheduleReconnect = () => {
      if (closedByEffect || retryTimer !== null) return;
      retryTimer = window.setTimeout(() => {
        retryTimer = null;
        retryDelay = Math.min(retryDelay * 1.8, 30_000);
        connect();
      }, retryDelay);
    };

    connect();

    const handleVisibility = () => {
      if (!document.hidden && (!ws || ws.readyState === WebSocket.CLOSED)) {
        retryDelay = 1200;
        connect();
      }
    };
    document.addEventListener('visibilitychange', handleVisibility);

    return () => {
      closedByEffect = true;
      document.removeEventListener('visibilitychange', handleVisibility);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        ws.close();
      }
      setStatus('disconnected');
    };
  }, []);

  return { status, lastEventAt };
}
