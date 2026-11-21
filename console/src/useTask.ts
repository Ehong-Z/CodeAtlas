import { useEffect, useState } from 'react';
import { errorMessage, isAbort, request } from './api.ts';
import { lastSequence, mergeEvents, validEvent } from './events.ts';
import type { AtlasEvent, TaskDetail } from './types.ts';

export type Connection = 'loading' | 'live' | 'reconnecting' | 'idle' | 'error';

export function useTask(taskId: string | null, revision: number) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [connection, setConnection] = useState<Connection>('idle');
  const [error, setError] = useState('');

  useEffect(() => {
    setTask(null);
    setError('');
    if (!taskId) {
      setConnection('idle');
      return;
    }
    const controller = new AbortController();
    let disposed = false;
    let stream: EventSource | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    let events: AtlasEvent[] = [];
    let latest: TaskDetail | null = null;
    let refreshing = false;
    let refreshQueued = false;
    let retryDelay = 1500;
    const path = `/tasks/${encodeURIComponent(taskId)}`;
    setConnection('loading');

    const refresh = async (): Promise<TaskDetail | null> => {
      if (refreshing) {
        refreshQueued = true;
        return latest;
      }
      refreshing = true;
      try {
        const detail = await request<TaskDetail>(path, { signal: controller.signal });
        if (disposed) return null;
        events = mergeEvents(events, detail.events ?? []);
        latest = { ...detail, events };
        setTask(latest);
        setError('');
        if (!detail.active) {
          stream?.close();
          stream = null;
          setConnection('idle');
        }
        return latest;
      } finally {
        refreshing = false;
        if (refreshQueued && !disposed) {
          refreshQueued = false;
          scheduleRefresh();
        }
      }
    };

    const scheduleRefresh = () => {
      if (refreshTimer || disposed) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = undefined;
        void refresh().catch(handleReadError);
      }, 160);
    };

    const handleReadError = (failure: unknown) => {
      if (disposed || isAbort(failure)) return;
      setError(errorMessage(failure));
    };

    const reconnect = () => {
      if (disposed || reconnectTimer) return;
      setConnection('reconnecting');
      reconnectTimer = setTimeout(() => {
        reconnectTimer = undefined;
        void start();
      }, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 10000);
    };

    const start = async () => {
      try {
        const detail = await refresh();
        if (disposed || !detail?.active) return;
        stream?.close();
        stream = new EventSource(`/api${path}/events?after=${lastSequence(events)}`);
        stream.onopen = () => {
          if (disposed) return;
          retryDelay = 1500;
          setConnection('live');
          setError('');
        };
        stream.onmessage = message => {
          if (disposed) return;
          try {
            const event: unknown = JSON.parse(message.data);
            if (!validEvent(event)) throw new Error('invalid_event');
            const merged = mergeEvents(events, [event]);
            if (merged.length === events.length) return;
            events = merged;
            if (latest) {
              latest = { ...latest, events };
              setTask(latest);
            }
            scheduleRefresh();
          } catch {
            setError('收到无法读取的事件。请刷新任务以核对持久记录。');
          }
        };
        stream.onerror = () => {
          stream?.close();
          stream = null;
          reconnect();
        };
      } catch (failure) {
        if (disposed || isAbort(failure)) return;
        handleReadError(failure);
        reconnect();
      }
    };

    void start();
    return () => {
      disposed = true;
      controller.abort();
      stream?.close();
      clearTimeout(reconnectTimer);
      clearTimeout(refreshTimer);
    };
  }, [taskId, revision]);

  return { task, connection, error };
}
