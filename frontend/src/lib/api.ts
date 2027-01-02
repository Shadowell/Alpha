export const ALPHA_WRITE_TOKEN_KEY = 'alpha_write_token';

const DEFAULT_TIMEOUT_MS = {
  read: 15_000,
  write: 25_000,
};

export class ApiError extends Error {
  code: 'timeout' | 'aborted' | 'network' | 'http';
  status?: number;
  path: string;
  payload?: unknown;
  authRequired?: boolean;

  constructor(
    message: string,
    opts: {
      code: 'timeout' | 'aborted' | 'network' | 'http';
      status?: number;
      path: string;
      payload?: unknown;
      authRequired?: boolean;
    },
  ) {
    super(message);
    this.name = 'ApiError';
    this.code = opts.code;
    this.status = opts.status;
    this.path = opts.path;
    this.payload = opts.payload;
    this.authRequired = opts.authRequired;
  }
}

type AuthRequiredListener = (message: string) => void;
const authListeners = new Set<AuthRequiredListener>();

export function subscribeAuthRequired(listener: AuthRequiredListener): () => void {
  authListeners.add(listener);
  return () => {
    authListeners.delete(listener);
  };
}

function notifyAuthRequired(message: string): void {
  for (const fn of authListeners) {
    try {
      fn(message);
    } catch {
      // listener failure must not swallow the underlying API error
    }
  }
}

export function getAlphaWriteToken(): string {
  try {
    return (sessionStorage.getItem(ALPHA_WRITE_TOKEN_KEY) ?? '').trim();
  } catch {
    return '';
  }
}

export function setAlphaWriteToken(token: string): string {
  const clean = token.trim();
  try {
    if (clean) sessionStorage.setItem(ALPHA_WRITE_TOKEN_KEY, clean);
    else sessionStorage.removeItem(ALPHA_WRITE_TOKEN_KEY);
  } catch {
    // ignore storage errors in restricted environments
  }
  return clean;
}

export interface RequestOptions extends Omit<RequestInit, 'headers'> {
  headers?: Record<string, string>;
  timeoutMs?: number;
}

export async function apiRequest<T = unknown>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const method = (options.method ?? 'GET').toUpperCase();
  const isWrite = method !== 'GET' && method !== 'HEAD';
  const timeoutMs =
    options.timeoutMs ?? (isWrite ? DEFAULT_TIMEOUT_MS.write : DEFAULT_TIMEOUT_MS.read);

  const headers: Record<string, string> = {
    ...(options.body ? { 'Content-Type': 'application/json' } : {}),
    ...(options.headers ?? {}),
  };

  if (isWrite && !Object.keys(headers).some((k) => k.toLowerCase() === 'x-alpha-token')) {
    const token = getAlphaWriteToken();
    if (token) {
      headers['X-Alpha-Token'] = token;
    }
  }

  const controller = new AbortController();
  if (options.signal) {
    if (options.signal.aborted) {
      controller.abort(options.signal.reason);
    } else {
      options.signal.addEventListener('abort', () => controller.abort(options.signal?.reason), {
        once: true,
      });
    }
  }

  let timedOut = false;
  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  let resp: Response;
  try {
    resp = await fetch(path, {
      ...options,
      method,
      headers,
      signal: controller.signal,
    });
  } catch (err) {
    if (timedOut) {
      throw new ApiError(`请求超时（${(timeoutMs / 1000).toFixed(0)}s）：${path}`, {
        code: 'timeout',
        path,
      });
    }
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiError('请求已取消', { code: 'aborted', path });
    }
    throw new ApiError('后端服务连接失败，请确认 Alpha 服务正在运行', {
      code: 'network',
      path,
    });
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }

  const rawText = await resp.text();
  let parsed: unknown = null;
  if (rawText) {
    try {
      parsed = JSON.parse(rawText);
    } catch {
      parsed = rawText;
    }
  }

  if (!resp.ok) {
    const detail =
      parsed && typeof parsed === 'object'
        ? String(
            (parsed as Record<string, unknown>).detail ??
              (parsed as Record<string, unknown>).message ??
              rawText,
          )
        : rawText || `HTTP ${resp.status}`;
    const authRequired =
      resp.status === 403 && /X-Alpha-Token|写操作|token/i.test(detail);
    if (authRequired) {
      notifyAuthRequired(detail);
    }
    throw new ApiError(detail || `HTTP ${resp.status}`, {
      code: 'http',
      status: resp.status,
      path,
      payload: parsed,
      authRequired,
    });
  }

  return parsed as T;
}

export interface JobRecord {
  id: string;
  kind: string;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted';
  progress?: Record<string, unknown> | number;
  result?: unknown;
  error?: string | null;
  created_at?: string;
  updated_at?: string;
  finished_at?: string | null;
}

export function formatJobProgress(job: JobRecord): string {
  const p = job.progress;
  if (p === undefined || p === null) return job.status;
  if (typeof p === 'number') return `${job.status} ${Math.round(p)}%`;
  const pct = typeof p.pct === 'number' ? `${Math.round(p.pct)}%` : '';
  const msg = String(p.message ?? p.detail ?? '');
  return [pct, msg].filter(Boolean).join(' ') || job.status;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

export async function pollJob<T = unknown>(
  jobId: string,
  opts: {
    intervalMs?: number;
    timeoutMs?: number;
    onProgress?: (job: JobRecord) => void;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  const intervalMs = opts.intervalMs ?? 1500;
  const deadline = Date.now() + (opts.timeoutMs ?? 20 * 60 * 1000);
  let transientFailures = 0;

  while (Date.now() < deadline) {
    if (opts.signal?.aborted) {
      throw new ApiError('任务轮询已取消', { code: 'aborted', path: `/api/jobs/${jobId}` });
    }
    let job: JobRecord;
    try {
      job = await apiRequest<JobRecord>(`/api/jobs/${encodeURIComponent(jobId)}`, {
        signal: opts.signal,
      });
      transientFailures = 0;
    } catch (err) {
      if (
        err instanceof ApiError &&
        (err.code === 'timeout' || err.code === 'network') &&
        transientFailures < 3
      ) {
        transientFailures += 1;
        await sleep(intervalMs);
        continue;
      }
      throw err;
    }

    opts.onProgress?.(job);

    if (job.status === 'succeeded') {
      return (job.result ?? job) as T;
    }
    if (job.status === 'failed' || job.status === 'interrupted') {
      throw new Error(job.error || (job.status === 'interrupted' ? '后台任务被中断' : '后台任务执行失败'));
    }
    await sleep(intervalMs);
  }
  throw new Error(`后台任务 ${jobId} 超时未完成，请在数据运维中心查看任务状态`);
}

export async function apiRequestJob<T = unknown>(
  path: string,
  options: RequestOptions = {},
  pollOpts: {
    intervalMs?: number;
    onProgress?: (job: JobRecord) => void;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  let payload: unknown;
  try {
    payload = await apiRequest(path, options);
  } catch (err) {
    if (
      err instanceof ApiError &&
      err.status === 409 &&
      err.payload &&
      typeof err.payload === 'object' &&
      'job_id' in err.payload
    ) {
      const existingId = String((err.payload as { job_id: string }).job_id);
      return pollJob<T>(existingId, pollOpts);
    }
    throw err;
  }

  if (payload && typeof payload === 'object' && 'job_id' in payload) {
    const jobId = String((payload as { job_id: string }).job_id);
    return pollJob<T>(jobId, pollOpts);
  }
  return payload as T;
}
