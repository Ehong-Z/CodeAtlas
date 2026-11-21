export class ApiError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.code = code;
  }
}

export async function request<Value>(path: string, options: {
  signal?: AbortSignal;
  body?: unknown;
  csrfToken?: string;
} = {}): Promise<Value> {
  const mutation = options.body !== undefined;
  const response = await fetch(`/api${path}`, {
    method: mutation ? 'POST' : 'GET',
    credentials: 'same-origin',
    signal: options.signal,
    headers: mutation ? {
      'Content-Type': 'application/json',
      'X-CodeAtlas-CSRF': options.csrfToken ?? '',
    } : { Accept: 'application/json' },
    body: mutation ? JSON.stringify(options.body) : undefined,
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(payload?.error?.code ?? `http_${response.status}`,
      payload?.error?.message ?? `服务返回 ${response.status}，请检查本地服务。`);
  }
  if (payload === null) throw new ApiError('invalid_response', '服务返回了无法读取的响应。');
  return payload as Value;
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return `${error.message}（${error.code}）`;
  return '无法连接本地服务。请检查服务状态，再刷新任务；提交结果不明确时请先核对审计记录。';
}

export function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}
