import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App.tsx';
import { createPreviewTasks } from './design-preview.ts';
import type { AtlasEvent, TaskDetail } from './types.ts';

const now = new Date('2026-11-20T12:00:00Z');
const snapshot = 'a'.repeat(64);
const initialEvent: AtlasEvent = { type: 'approval_required', sequence: 1, event_id: 'event-1' };

class TaskStream {
  static instances: TaskStream[] = [];
  onopen: ((event: Event) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  closed = false;
  constructor(readonly url: string) { TaskStream.instances.push(this); }
  close() { this.closed = true; }
  open() { this.onopen?.(new Event('open')); }
  disconnect() { this.onerror?.(new Event('error')); }
  receive(event: AtlasEvent) { this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(event) })); }
}

function approvalTask(): TaskDetail {
  return {
    task_id: 'task-approval', session_id: 'session-approval', title: '核对候选补丁', mode: 'tool',
    status: 'awaiting_approval', report_status: null, approval_status: 'pending', run_id: 'run-approval',
    updated_at: now.toISOString(), workspace: '/fixture/workspace', active: true, error_code: null,
    messages: [], events: [initialEvent], completion_report: null,
    pending_approval: {
      operation_id: 'operation-patch', snapshot_sha256: snapshot, expires_at: now.getTime() / 1000 + 60,
      operation: { action: 'propose_patch', arguments: { request: { changes: [{ path: 'example.py', base_sha256: 'b'.repeat(64), content: 'candidate\n' }] } } },
      diff: '--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-original\n+candidate\n',
    },
  };
}

type SentRequest = { path: string; method: string; body: unknown; headers: Headers; credentials: RequestCredentials | undefined };

class TaskService {
  detail = approvalTask();
  requests: SentRequest[] = [];
  decisionStatus = 200;
  holdDecision = false;
  releaseDecision: (() => void) | undefined;

  fetch = async (input: string | URL | Request, options: RequestInit = {}) => {
    const path = String(input);
    const method = options.method ?? 'GET';
    const body: unknown = typeof options.body === 'string' ? JSON.parse(options.body) : undefined;
    this.requests.push({ path, method, body, headers: new Headers(options.headers), credentials: options.credentials });
    if (method === 'GET' && path === '/api/bootstrap') return Response.json({ workspace: '/fixture/workspace', model_configured: false, csrf_token: 'fixture-csrf-token', tools: ['propose_patch', 'run_tests'] });
    if (method === 'GET' && path === '/api/tasks') return Response.json({ tasks: [this.detail] });
    if (method === 'GET' && path === '/api/tasks/task-approval') return Response.json(this.detail);
    if (method === 'POST' && path === '/api/tasks/task-approval/approval') {
      if (this.holdDecision) await new Promise<void>(resolve => { this.releaseDecision = resolve; });
      if (this.decisionStatus !== 200) return Response.json({ error: { code: 'approval_conflict', message: '审批与当前快照不一致' } }, { status: this.decisionStatus });
      const decision = (body as Record<string, unknown>).decision;
      this.detail = { ...this.detail, active: false, pending_approval: null, status: 'incomplete', approval_status: decision === 'deny' ? 'denied' : 'approved' };
      return Response.json(this.detail);
    }
    throw new Error(`Unexpected request: ${method} ${path}`);
  };

  get mutations() { return this.requests.filter(request => request.method !== 'GET'); }
}

async function flush() {
  await act(async () => { await Promise.resolve(); });
}

async function openTask(service = new TaskService()) {
  localStorage.setItem('codeatlas.selected-task', service.detail.task_id);
  vi.stubGlobal('fetch', service.fetch);
  render(<App />);
  await flush();
  if (TaskStream.instances[0]) act(() => TaskStream.instances[0].open());
  return service;
}

function approveButton() { return screen.getByRole<HTMLButtonElement>('button', { name: '批准此操作' }); }
function denyButton() { return screen.getByRole<HTMLButtonElement>('button', { name: /^拒绝$/ }); }

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(now);
  localStorage.clear();
  TaskStream.instances = [];
  vi.stubGlobal('EventSource', TaskStream);
  HTMLElement.prototype.scrollTo = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('approval user behavior', () => {
  it('submits the displayed operation and snapshot once with same-origin CSRF protection', async () => {
    const service = await openTask();
    expect(approveButton().disabled).toBe(false);
    fireEvent.click(approveButton());
    await flush();
    expect(service.mutations).toHaveLength(1);
    expect(service.mutations[0].path).toBe('/api/tasks/task-approval/approval');
    expect(service.mutations[0].body).toEqual({ operation_id: 'operation-patch', snapshot_sha256: snapshot, decision: 'approve' });
    expect(service.mutations[0].headers.get('X-CodeAtlas-CSRF')).toBe('fixture-csrf-token');
    expect(service.mutations[0].credentials).toBe('same-origin');
    expect(screen.queryByRole('button', { name: '批准此操作' })).toBeNull();
  });

  it('expires an already displayed approval without another server event', async () => {
    const service = await openTask();
    await act(async () => { await vi.advanceTimersByTimeAsync(60001); });
    expect(approveButton().disabled).toBe(true);
    fireEvent.click(approveButton());
    expect(service.mutations).toHaveLength(0);
    expect(screen.getByText(/审批预览缺失或已过期/)).toBeTruthy();
  });

  it('rechecks the expiry at the click boundary when background timers have not fired', async () => {
    const service = await openTask();
    vi.setSystemTime(new Date(now.getTime() + 60001));
    fireEvent.click(approveButton());
    await flush();
    expect(service.mutations).toHaveLength(0);
  });

  it.each([undefined, null, '2026-11-21', Number.NaN, Number.POSITIVE_INFINITY, 1e100])('blocks approval when its expiry is invalid: %s', async expiresAt => {
    const service = new TaskService();
    service.detail.pending_approval!.expires_at = expiresAt;
    await openTask(service);
    expect(approveButton().disabled).toBe(true);
    fireEvent.click(approveButton());
    expect(service.mutations).toHaveLength(0);
  });

  it('coalesces repeated clicks before React renders its busy state', async () => {
    const service = new TaskService();
    service.holdDecision = true;
    await openTask(service);
    const approve = approveButton();
    act(() => { approve.click(); approve.click(); });
    expect(service.mutations).toHaveLength(1);
    expect(approveButton().disabled).toBe(true);
    expect(denyButton().disabled).toBe(true);
    await act(async () => { service.releaseDecision?.(); });
  });

  it('sends only a rejection decision and no patch or test execution request', async () => {
    const service = await openTask();
    fireEvent.click(denyButton());
    await flush();
    expect(service.mutations.map(request => ({ path: request.path, body: request.body }))).toEqual([
      { path: '/api/tasks/task-approval/approval', body: { operation_id: 'operation-patch', snapshot_sha256: snapshot, decision: 'deny' } },
    ]);
    expect(screen.queryByRole('button', { name: '批准此操作' })).toBeNull();
    expect(screen.getByText('已拒绝')).toBeTruthy();
  });

  it('announces a server rejection without replaying the decision when records are refreshed', async () => {
    const service = new TaskService();
    service.decisionStatus = 409;
    await openTask(service);
    fireEvent.click(approveButton());
    await flush();
    expect(screen.getByRole('alert').textContent).toContain('审批与当前快照不一致（approval_conflict）');
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }));
    await flush();
    expect(service.mutations).toHaveLength(1);
  });

  it('blocks decisions while disconnected and resumes from the last persistent sequence', async () => {
    const service = await openTask();
    act(() => TaskStream.instances[0].disconnect());
    expect(screen.getByText('正在重连，先核对记录')).toBeTruthy();
    expect(approveButton().disabled).toBe(true);
    fireEvent.click(approveButton());
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(TaskStream.instances[1].url).toBe('/api/tasks/task-approval/events?after=1');
    act(() => TaskStream.instances[1].open());
    expect(approveButton().disabled).toBe(false);
    expect(service.mutations).toHaveLength(0);
  });

  it('drops old approval after reconnect refresh and deduplicates replayed events', async () => {
    const service = await openTask();
    const secondEvent: AtlasEvent = { type: 'approval_decided', sequence: 2, event_id: 'event-2', status: 'expired' };
    act(() => {
      TaskStream.instances[0].receive(initialEvent);
      TaskStream.instances[0].receive(secondEvent);
      TaskStream.instances[0].disconnect();
    });
    service.detail = { ...service.detail, pending_approval: null, approval_status: 'expired', events: [initialEvent, secondEvent] };
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(TaskStream.instances[1].url).toBe('/api/tasks/task-approval/events?after=2');
    act(() => TaskStream.instances[1].open());
    fireEvent.click(screen.getByRole('button', { name: /事件流 2/ }));
    expect(screen.getByRole('button', { name: /事件流 2/ }).getAttribute('aria-pressed')).toBe('true');
    expect(screen.queryByRole('button', { name: '批准此操作' })).toBeNull();
    expect(service.mutations).toHaveLength(0);
  });

  it('keeps desktop evidence tabs and approval decisions reachable by keyboard', async () => {
    vi.useRealTimers();
    const service = new TaskService();
    service.detail.pending_approval!.expires_at = Date.now() / 1000 + 60;
    await openTask(service);
    const user = userEvent.setup();
    const evidence = screen.getByRole('tablist', { name: '执行证据' });
    within(evidence).getByRole('tab', { name: '变更' }).focus();
    await user.keyboard('{ArrowRight}');
    expect(document.activeElement).toBe(within(evidence).getByRole('tab', { name: '测试' }));
    await user.keyboard('{End}');
    expect(within(evidence).getByRole('tab', { name: '回执' }).getAttribute('aria-selected')).toBe('true');
    await user.keyboard('{Home}');
    expect(document.activeElement).toBe(within(evidence).getByRole('tab', { name: '变更' }));
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '执行证据' }).disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>('button', { name: '收起执行证据' }).disabled).toBe(true);
    const approval = screen.getByRole('region', { name: '核对并批准本次操作' });
    expect(within(approval).getByRole('button', { name: '批准此操作' })).toBe(approveButton());
    approveButton().focus();
    await user.tab();
    expect(document.activeElement).toBe(denyButton());
    await user.keyboard('{Enter}');
    expect(service.mutations[0].body).toEqual({ operation_id: 'operation-patch', snapshot_sha256: snapshot, decision: 'deny' });
  });
});

describe('desktop workspace', () => {
  it('creates a preview approval that remains usable when the calendar advances', () => {
    const initialExpiry = createPreviewTasks()[0].pending_approval!.expires_at as number;
    vi.setSystemTime(new Date(now.getTime() + 86400000));
    const nextExpiry = createPreviewTasks()[0].pending_approval!.expires_at as number;
    expect(initialExpiry).toBe(now.getTime() / 1000 + 3600);
    expect(nextExpiry).toBe(Date.now() / 1000 + 3600);
  });

  it('opens both side panels and restores the evidence panel after collapsing it', async () => {
    const service = new TaskService();
    service.detail = { ...service.detail, active: false, pending_approval: null, status: 'completed' };
    await openTask(service);
    const inspector = screen.getByRole('complementary', { name: '任务检查器' });
    expect(inspector.hidden).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '收起执行证据' }));
    expect(inspector.hidden).toBe(true);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '执行证据' }));
    fireEvent.click(screen.getByRole('button', { name: '执行证据' }));
    expect(inspector.hidden).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '收起会话侧栏' }));
    expect(document.querySelector('.workbench')?.classList.contains('sidebar-collapsed')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '展开会话侧栏' }));
    expect(document.querySelector('.workbench')?.classList.contains('sidebar-collapsed')).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: /新建会话/ }));
    expect(inspector.hidden).toBe(false);
    expect(screen.getByText('暂无文件变更')).toBeTruthy();
    fireEvent.click(screen.getByRole('tab', { name: '测试' }));
    expect(screen.getByText('暂无测试结果')).toBeTruthy();
    expect(screen.getByRole('textbox', { name: '任务需求' })).toBeTruthy();
    expect(service.mutations).toHaveLength(0);
  });
});
