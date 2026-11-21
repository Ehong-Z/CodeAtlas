import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { errorMessage, isAbort, request } from './api.ts';
import { lastSequence } from './events.ts';
import type { AtlasEvent, Bootstrap, JsonRecord, Mode, SessionSummary, TaskDetail, TaskSummary } from './types.ts';
import { useTask } from './useTask.ts';
import { createPreviewTasks, isDesignPreview, previewBootstrap } from './design-preview.ts';
import ModelSettings from './ModelSettings.tsx';

type EvidenceTab = 'changes' | 'tests' | 'receipts';

const selectedKey = 'codeatlas.selected-task';
const themeKey = 'codeatlas.theme';
const statusLabels: Record<string, string> = {
  running: '运行中', pending: '待审批', awaiting_approval: '等待审批', completed: '已完成',
  succeeded: '成功', success: '成功', failed: '失败', cancelled: '已取消', incomplete: '未完成',
  unknown: '结果未知', blocked: '受阻', progress: '进行中', waiting: '等待中', ready: '就绪',
  dropped: '已终止', none: '无待审批', approved: '已批准', denied: '已拒绝', expired: '已过期',
  conflict: '发生冲突', unavailable: '不可用', interrupted: '已中断', restored: '已恢复',
  cancelling: '正在取消', backend_unavailable: '后端不可用', error: '发生错误',
  ok: '成功', budget_exhausted: '预算耗尽', timeout: '已超时',
};
const statusTones: Record<string, 'success' | 'warning' | 'danger' | 'info' | 'neutral'> = {
  completed: 'success', succeeded: 'success', success: 'success', approved: 'success', ready: 'success', ok: 'success',
  pending: 'warning', awaiting_approval: 'warning', incomplete: 'warning', blocked: 'warning', interrupted: 'warning',
  waiting: 'warning', expired: 'warning', budget_exhausted: 'warning',
  failed: 'danger', unknown: 'danger', denied: 'danger', unavailable: 'danger', conflict: 'danger',
  backend_unavailable: 'danger', error: 'danger', timeout: 'danger',
  running: 'info', progress: 'info', restored: 'info', cancelling: 'info',
  cancelled: 'neutral', dropped: 'neutral', none: 'neutral',
};

function statusTone(value: string | null | undefined) {
  return statusTones[value ?? 'none'] ?? 'neutral';
}
const eventLabels: Record<string, string> = {
  model_started: '模型开始', model_delta: '模型输出', model_finished: '模型结束',
  tool_started: '调用工具', tool_finished: '工具结果', approval_required: '需要审批',
  approval_preview: '审批预览', approval_resolved: '审批决定', task_created: '创建任务',
  task_started: '任务开始', task_finished: '任务结束', run_finished: '运行结束',
  task_cancelled: '取消任务', task_recovered: '恢复核对', operation_reconciled: '操作已核对',
  approval_decided: '审批决定', task_interrupted: '任务中断',
  session_created: '创建会话', session_updated: '保存会话', checkpoint_created: '保存检查点',
  conversation_saved: '保存对话', operation_proposed: '提议操作', operation_previewed: '预览操作',
  operation_finished: '操作结束',
};
const modeLabels = { demo: '演示', model: '真实模型', tool: '手工工具' };
const toolLabels: Record<string, string> = {
  list_files: '列出文件', read_file: '读取文件', search_text: '搜索文本',
  git_status: 'Git 状态', git_diff: 'Git Diff', rules: '项目规则',
  run_tests: '提议隔离测试', propose_patch: '提议文件补丁',
};

function asRecord(value: unknown): JsonRecord {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as JsonRecord : {};
}

function display(value: unknown, fallback = '—'): string {
  return value === undefined || value === null || value === '' ? fallback : typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

function pretty(value: unknown): string {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2) ?? '—';
}

function time(value: string | number | undefined): string {
  if (!value) return '尚无记录';
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function storedTask(): string | null {
  try { return localStorage.getItem(selectedKey); } catch { return null; }
}

function storedTheme(): 'light' | 'dark' {
  try { return localStorage.getItem(themeKey) === 'dark' ? 'dark' : 'light'; } catch { return 'light'; }
}

function Badge({ value, empty = '尚无' }: { value: string | null | undefined; empty?: string }) {
  return <span className={`badge status-${value ?? 'none'}`} data-tone={statusTone(value)}>{value ? statusLabels[value] ?? value : empty}</span>;
}

function Icon({ name }: { name: 'plus' | 'chat' | 'arrow' | 'refresh' | 'terminal' | 'check' | 'stop' | 'panel' | 'sun' | 'moon' | 'search' | 'history' | 'compass' | 'code' | 'chevron' | 'folder' | 'shield' | 'file' | 'branch' | 'close' }) {
  const paths = {
    plus: 'M12 5v14M5 12h14', chat: 'M5 5h14v11H9l-4 4V5Z',
    arrow: 'M5 12h14m-6-6 6 6-6 6', refresh: 'M19 8a8 8 0 1 0 1 7M19 3v5h-5',
    terminal: 'm5 6 5 6-5 6m8 0h6', check: 'm5 12 4 4L19 6', stop: 'M6 6h12v12H6Z',
    panel: 'M4 4h16v16H4ZM9 4v16', sun: 'M12 3v2m0 14v2M3 12h2m14 0h2M5.6 5.6 7 7m10 10 1.4 1.4M5.6 18.4 7 17M17 7l1.4-1.4M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z',
    moon: 'M20 14A8 8 0 0 1 10 4a8 8 0 1 0 10 10Z', search: 'M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13Zm5-1.5L21 21',
    history: 'M4 10a8 8 0 1 1 1 7M4 4v6h6m2-3v5l3 2', compass: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0Zm-6-3-2 4-4 2 2-4 4-2Z',
    code: 'm8 7-5 5 5 5m8-10 5 5-5 5m-3-13-2 16', chevron: 'm9 5 7 7-7 7',
    folder: 'M3 7V5h6l2 2h10v12H3V7Z', shield: 'm12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6l8-3Zm-4 9 3 3 5-6',
    file: 'M14 3H5v18h14V8l-5-5Zm0 0v5h5M8 12h8M8 16h5',
    branch: 'M6 6v12m12-12v3c0 4-12 2-12 7M8 4a2 2 0 1 1-4 0 2 2 0 0 1 4 0Zm12 0a2 2 0 1 1-4 0 2 2 0 0 1 4 0ZM8 20a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z',
    close: 'm6 6 12 12M6 18 18 6',
  };
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function JsonView({ value, label = '查看完整数据', open = false }: { value: unknown; label?: string; open?: boolean }) {
  return <details className="json-details" open={open}><summary>{label}</summary><div className="code-scroll-frame"><pre>{pretty(value)}</pre></div></details>;
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return <div className="metadata-row"><dt>{label}</dt><dd>{children}</dd></div>;
}

function Diff({ value }: { value: unknown }) {
  const content = typeof value === 'string' ? value : pretty(value);
  return <div className="code-scroll-frame"><pre className="diff" tabIndex={0} aria-label="文件差异">{content.split('\n').map((line, index) => <span className={line.startsWith('+') && !line.startsWith('+++') ? 'diff-add' : line.startsWith('-') && !line.startsWith('---') ? 'diff-remove' : line.startsWith('@@') ? 'diff-hunk' : ''} key={index}>{line}{'\n'}</span>)}</pre></div>;
}

function Approval({ preview, busy, onDecision }: { preview: JsonRecord; busy: boolean; onDecision: (operationId: string, snapshot: string, decision: 'approve' | 'deny') => void }) {
  const [currentTime, setCurrentTime] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setCurrentTime(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const operation = asRecord(preview.operation);
  const operationId = display(preview.operation_id ?? operation.operation_id, '');
  const snapshot = display(preview.snapshot_sha256 ?? operation.target_snapshot, '');
  const operationRequest = asRecord(asRecord(operation.arguments).request);
  const changes = Array.isArray(operationRequest.changes) ? operationRequest.changes.map(asRecord) : [];
  const expiry = typeof preview.expires_at === 'number' ? preview.expires_at * 1000 : Number.NaN;
  const expiresAt = Number.isFinite(expiry) && !Number.isNaN(new Date(expiry).getTime()) ? new Date(expiry) : null;
  const expired = expiresAt === null || expiry <= currentTime;
  const valid = Boolean(operationId && snapshot && !expired);
  const decide = (decision: 'approve' | 'deny') => {
    if (busy || !operationId || !snapshot) return;
    if (decision === 'approve' && (!expiresAt || expiry <= Date.now())) {
      setCurrentTime(Date.now());
      return;
    }
    onDecision(operationId, snapshot, decision);
  };
  const isTest = operation.action === 'run_tests' || operation.action === 'test';

  return <section className="approval-panel" aria-labelledby="approval-heading">
    <div className="approval-kicker"><Icon name="shield" /><span>需要你的确认</span><Badge value="pending" /></div>
    <div className="section-heading"><h3 id="approval-heading">{isTest ? '运行隔离测试' : '核对并批准本次操作'}</h3></div>
    <p className="muted">{isTest ? '批准后，服务端将按当前快照和测试计划执行。' : '核对变更内容与影响范围，每次审批只对应这一次操作。'}</p>
    {isTest && <div className="command-preview"><div><Icon name="terminal" /><span>测试发现参数</span><span className="command-environment">隔离执行</span></div><code>{`unittest discover -s ${display(operationRequest.start_directory, 'tests')} -p '${display(operationRequest.pattern, 'test*.py')}'`}</code><span>范围：{Array.isArray(operationRequest.paths) ? operationRequest.paths.map(String).join(' / ') : '以完整清单为准'}</span></div>}
    <dl className="metadata">
      <Field label="操作">{display(operation.action)}</Field>
      <Field label="操作 ID"><code>{operationId || '缺失操作 ID'}</code></Field>
      <Field label="目标快照"><code>{snapshot || '缺失目标快照'}</code></Field>
      {expiresAt && <Field label="有效期">{expiresAt.toLocaleString('zh-CN')}{expired ? '（已过期）' : ''}</Field>}
    </dl>
    {changes.map((change, index) => <dl className="file-baseline" key={index}><Field label="文件"><code>{display(change.path)}</code></Field><Field label="基准 SHA-256"><code>{display(change.base_sha256)}</code></Field></dl>)}
    {preview.diff !== undefined && <Diff value={preview.diff} />}
    {preview.manifest !== undefined && <JsonView value={{ request: operationRequest, manifest: preview.manifest }} label="测试计划与文件清单" />}
    {preview.effects !== undefined && <JsonView value={preview.effects} label="本次操作的影响" />}
    <JsonView value={preview} label="完整审批预览" />
    {!valid && <p className="inline-error">审批预览缺失或已过期，请刷新并重新提议。</p>}
    <div className="approval-actions"><button disabled={busy || !valid} className="primary" onClick={() => decide('approve')}><Icon name="check" />批准此操作</button><button disabled={busy || !operationId || !snapshot} className="danger-text" onClick={() => decide('deny')}>拒绝</button></div>
  </section>;
}

function Timeline({ events, onInspect }: { events: AtlasEvent[]; onInspect: (tab: EvidenceTab) => void }) {
  if (!events.length) return <div className="quiet-empty">任务尚未产生事件。开始运行后将在此按持久序号显示。</div>;
  const groups: { event: AtlasEvent; text?: string; end: number }[] = [];
  for (const event of events) {
    const previous = groups.at(-1);
    if (event.type === 'model_delta' && previous?.event.type === 'model_delta') {
      previous.text = (previous.text ?? '') + (event.text ?? '');
      previous.end = event.sequence;
    } else groups.push({ event, text: event.type === 'model_delta' ? event.text : undefined, end: event.sequence });
  }
  return <ol className="timeline">{groups.map(({ event, text, end }) => <li key={event.event_id}>
    <span className="event-sequence">{event.sequence === end ? `#${event.sequence}` : `#${event.sequence}–${end}`}</span>
    <article className={`event-item event-${event.type}`}>
      <div className="event-heading"><strong>{eventLabels[event.type] ?? event.type}</strong>{event.tool_name && <code>{event.tool_name}</code>}{event.status && <Badge value={event.status} />}</div>
      {text !== undefined && <p className="message-content">{text}</p>}
      {event.answer && <p className="message-content">{event.answer}</p>}
      {(event.type === 'tool_finished' || event.type === 'approval_required' || event.type === 'operation_reconciled') && <button className="event-evidence" onClick={() => onInspect(event.tool_name === 'run_tests' ? 'tests' : event.tool_name === 'git_diff' || event.tool_name === 'propose_patch' ? 'changes' : 'receipts')}>查看关联证据<Icon name="arrow" /></button>}
      <JsonView value={event} label={`事件 ${event.sequence} 的审计数据`} />
    </article>
  </li>)}</ol>;
}

function readResult(value: unknown): JsonRecord {
  if (typeof value === 'string') {
    try { return asRecord(JSON.parse(value)); } catch { return {}; }
  }
  return asRecord(value);
}

function toolResults(task: TaskDetail) {
  const names = new Map<string, string>();
  for (const message of task.messages) {
    for (const call of message.tool_calls ?? []) {
      if (typeof call.id === 'string' && typeof asRecord(call.function).name === 'string') names.set(call.id, String(asRecord(call.function).name));
    }
  }
  for (const event of task.events) {
    if (typeof event.call_id === 'string' && event.tool_name) names.set(event.call_id, event.tool_name);
  }
  return task.messages.filter(message => message.role === 'tool').map(message => {
    const result = readResult(message.content);
    return { name: names.get(String(message.tool_call_id)) ?? (typeof result.tool_name === 'string' ? result.tool_name : ''), result, message };
  });
}

function Evidence({ task, tab }: { task: TaskDetail; tab: EvidenceTab }) {
  const report = task.completion_report;
  const entries = toolResults(task);
  const results = entries.map(entry => entry.result);
  const pending = task.pending_approval;
  const diffs = [pending?.diff, report?.diff, ...results.map(result => result.diff)].filter(value => typeof value === 'string' && value.length > 0);
  const operation = asRecord(pending?.operation);
  const messageTests = entries.filter(entry => entry.name === 'run_tests').map(entry => entry.result);
  const testResults = messageTests.length ? messageTests : Array.isArray(report?.tests) ? report.tests.map(asRecord) : [];
  const lastTest = testResults.at(-1);
  const testStatus = operation.action === 'run_tests' ? 'pending' : lastTest ? typeof lastTest.status === 'string' ? lastTest.status : 'unknown' : null;
  const testUnavailable = testStatus === 'unavailable' || task.status === 'backend_unavailable';
  const testNotRun = testUnavailable || (testStatus !== null && ['denied', 'expired', 'conflict', 'awaiting_approval'].includes(testStatus));

  if (tab === 'changes') return <div className="evidence-content">
    <div className="evidence-caption"><Icon name="branch" /><span>{diffs.length ? `${diffs.length} 份差异记录` : '文件变更'}</span><span>{isDesignPreview ? '候选示例' : pending?.diff ? '待批准' : '持久记录'}</span></div>
    {diffs.length ? diffs.map((diff, index) => <div className="diff-file" key={index}><div className="diff-file-heading"><Icon name="file" /><strong>{String(diff).match(/^\+\+\+ b\/(.+)$/m)?.[1] ?? `差异 ${index + 1}`}</strong></div><Diff value={diff} /></div>) : <div className="evidence-empty"><Icon name="branch" /><h3>暂无可展示的差异</h3><p>补丁提议和完成报告中的 Diff 会显示在这里。</p></div>}
    <p className="evidence-note"><Icon name="shield" />{isDesignPreview ? '这是示例差异，未写入工作区。' : '差异预览与实际写入分别记录，请结合回执核对。'}</p>
    {report?.summary_only === true && <p className="summary-note">当前仅有历史摘要，完整差异未保存在此记录中。</p>}
  </div>;

  if (tab === 'tests') return <div className="evidence-content">
    <section className="test-status"><span className="test-status-icon"><Icon name="terminal" /></span><div><h3>{testStatus === 'pending' ? '测试等待审批' : testNotRun ? '测试未运行' : testResults.length ? '测试相关记录' : '尚无执行回执'}</h3><p>{isDesignPreview ? '界面示例中的测试未运行' : testUnavailable ? '隔离后端不可用，请先检查本地配置。' : testStatus === 'denied' ? '操作未获执行许可，请核对下方原因。' : testStatus === 'pending' ? '批准前不会开始执行' : '以服务端的执行记录为准'}</p></div><Badge value={testUnavailable ? 'unavailable' : testStatus} empty="未运行" /></section>
    {lastTest?.error !== undefined && <p className="summary-note">{display(asRecord(lastTest.error).message ?? asRecord(lastTest.error).code)}</p>}
    {pending?.manifest !== undefined && <section className="evidence-block"><h3>本次测试清单</h3><JsonView value={pending.manifest} label="文件与执行环境" open /></section>}
    {testResults.map((result, index) => <section className="evidence-block" key={index}><h3>测试记录 {index + 1}</h3><JsonView value={result} label="查看原始结果" open /></section>)}
    {report && <section className="evidence-block"><h3>完成报告</h3>{report.summary_only === true && <p className="summary-note">仅有历史摘要，不能据此核验本次测试输出。</p>}<JsonView value={report} label="查看报告证据" open /></section>}
    {!pending?.manifest && !testResults.length && !report && <p className="evidence-note">测试提议、隔离环境信息与执行输出将在此汇总。</p>}
  </div>;

  return <div className="evidence-content"><div className="evidence-caption"><Icon name="history" /><span>操作与工具记录</span><span>{task.events.length} 个事件</span></div>
    {task.status === 'unknown' && <div className="summary-note">操作结果需核对。请使用下方关联操作核对入口。</div>}
    {entries.map(({ name, result, message }, index) => <details className="tool-result" key={index}><summary><Icon name="terminal" /><span>{name || `工具返回 ${index + 1}`}</span>{typeof result.status === 'string' && <Badge value={result.status} />}</summary><div className="code-scroll-frame"><pre>{pretty(Object.keys(result).length ? result : message.content)}</pre></div></details>)}
    {task.events.filter(event => event.type !== 'model_delta').map(event => <details className="receipt-item" key={event.event_id}><summary><span className={`receipt-mark status-${event.status ?? 'none'}`} data-tone={statusTone(event.status)}><Icon name={event.type.startsWith('approval') || event.status === 'unknown' ? 'shield' : statusTone(event.status) === 'success' ? 'check' : 'history'} /></span><span><strong>{eventLabels[event.type] ?? event.type}</strong><small>{event.tool_name ?? time(event.timestamp)}</small></span><code>#{event.sequence}</code></summary><div className="code-scroll-frame"><pre>{pretty(event)}</pre></div></details>)}
    {!task.events.length && <p className="quiet-empty">尚无事件回执。</p>}
  </div>;
}

function TaskProgress({ task, onInspect }: { task: TaskDetail; onInspect: (tab: EvidenceTab) => void }) {
  const lastStart = task.events.findLastIndex(event => event.type === 'task_started');
  const currentEvents = task.events.slice(Math.max(0, lastStart));
  const modelStopped = currentEvents.some(event => event.type === 'model_finished');
  return <div className="task-progress"><div className="progress-primary"><span className={`progress-symbol ${task.pending_approval || task.status === 'unknown' ? 'is-pending' : ''}`}><Icon name={task.pending_approval || task.status === 'unknown' ? 'shield' : task.active ? 'compass' : 'history'} /></span><div><strong>{task.pending_approval ? '计划已就绪，等待你的确认' : task.status === 'unknown' ? '操作结果需要核对' : task.active ? '正在处理当前任务' : '本次运行已结束'}</strong><span>{task.pending_approval ? '核对操作后，继续下一步。' : modelStopped ? '模型已停止，交付结果以完成报告为准。' : '每一步都有独立的执行记录。'}</span></div></div><button onClick={() => onInspect(task.status === 'unknown' ? 'receipts' : 'tests')}>查看证据<Icon name="arrow" /></button></div>;
}

function Conversation({ task }: { task: TaskDetail }) {
  const messages = (task.messages ?? []).filter(message => message.role !== 'system');
  const lastModelStart = task.events.findLastIndex(event => event.type === 'model_started');
  const liveText = task.active ? task.events.slice(Math.max(0, lastModelStart)).filter(event => event.type === 'model_delta').map(event => event.text ?? '').join('') : '';
  return <div className="conversation-log">
    {messages.map((message, index) => <article className={`message message-${message.role}`} key={index}>
      <div className="message-role"><span className="role-mark">{message.role === 'user' ? '你' : message.role === 'tool' ? <Icon name="terminal" /> : 'CA'}</span><strong>{message.role === 'user' ? '你' : message.role === 'tool' ? '工具结果' : 'CodeAtlas'}</strong></div>
      {message.role === 'tool' ? <JsonView value={message.content} label="已读取工具结果 · 展开核对" /> : <p className="message-content">{message.content}</p>}
      {message.tool_calls && <JsonView value={message.tool_calls} label="查看工具调用参数" />}
    </article>)}
    {liveText && <article className="message message-assistant live-message"><div className="message-role"><span className="role-mark">CA</span><strong>CodeAtlas</strong><span className="muted">正在输出</span></div><p className="message-content">{liveText}<span className="stream-cursor" /></p></article>}
    {!messages.length && !liveText && <div className="quiet-empty">任务已创建，正在等待会话记录。你也可以切换到事件流查看进度。</div>}
  </div>;
}

function toolArguments(name: string): string {
  const samples: Record<string, unknown> = {
    list_files: { path: '.', max_entries: 100 }, read_file: { path: 'README.md', start_line: 1, max_lines: 120 },
    search_text: { query: '', path: '.', max_results: 30 }, rules: { target: '.' },
    run_tests: { paths: ['tests'], start_directory: 'tests', pattern: 'test*.py' },
    propose_patch: { changes: [{ path: '', base_sha256: '', content: '' }] },
  };
  return pretty(samples[name] ?? {});
}

export default function App() {
  const [theme, setTheme] = useState<'light' | 'dark'>(storedTheme);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [inspectorOpen, setInspectorOpen] = useState(true);
  const [modelSettingsOpen, setModelSettingsOpen] = useState(false);
  const [modelSettingsSaving, setModelSettingsSaving] = useState(false);
  const [evidenceTab, setEvidenceTab] = useState<EvidenceTab>('changes');
  const [previewTasks, setPreviewTasks] = useState(createPreviewTasks);
  const [taskFilter, setTaskFilter] = useState('');
  const [bootstrap, setBootstrap] = useState<Bootstrap | null>(isDesignPreview ? previewBootstrap : null);
  const [tasks, setTasks] = useState<TaskSummary[]>(isDesignPreview ? previewTasks : []);
  const [selectedId, setSelectedId] = useState<string | null>(() => isDesignPreview ? 'example-isolation' : storedTask());
  const [revision, setRevision] = useState(0);
  const [bootRevision, setBootRevision] = useState(0);
  const [booting, setBooting] = useState(!isDesignPreview);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState('');
  const [prompt, setPrompt] = useState('');
  const [mode, setMode] = useState<Mode>('demo');
  const [toolName, setToolName] = useState('list_files');
  const [argumentsText, setArgumentsText] = useState(toolArguments('list_files'));
  const [tab, setTab] = useState<'conversation' | 'events'>('conversation');
  const [sidebarTab, setSidebarTab] = useState<'tasks' | 'sessions'>('tasks');
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [auditId, setAuditId] = useState<string | null>(null);
  const [auditData, setAuditData] = useState<unknown>(null);
  const [auditLoading, setAuditLoading] = useState(false);
  const [reconcileSession, setReconcileSession] = useState('');
  const [reconcileOperation, setReconcileOperation] = useState('');
  const mutationController = useRef<AbortController | null>(null);
  const workbenchRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const mainPanelRef = useRef<HTMLElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const approvalRef = useRef<HTMLDivElement>(null);
  const inspectorToggleRef = useRef<HTMLButtonElement>(null);
  const { task: serviceTask, connection: serviceConnection, error: taskError } = useTask(isDesignPreview ? null : selectedId, revision);
  const task = isDesignPreview ? previewTasks.find(item => item.task_id === selectedId) ?? null : serviceTask;
  const connection = isDesignPreview ? 'idle' : serviceConnection;
  const activeTaskId = tasks.find(item => item.active)?.task_id;
  const pendingOperationId = task?.pending_approval?.operation_id;

  useEffect(() => {
    try { localStorage.setItem(themeKey, theme); } catch { }
  }, [theme]);

  useEffect(() => {
    const workbench = workbenchRef.current;
    if (!workbench) return;
    const timers = new Map<HTMLElement, number>();
    const onScroll = (event: Event) => {
      if (!(event.target instanceof HTMLElement)) return;
      const pane = event.target;
      window.clearTimeout(timers.get(pane));
      pane.dataset.scrolling = 'true';
      timers.set(pane, window.setTimeout(() => {
        delete pane.dataset.scrolling;
        timers.delete(pane);
      }, 900));
    };
    workbench.addEventListener('scroll', onScroll, { capture: true, passive: true });
    return () => {
      workbench.removeEventListener('scroll', onScroll, true);
      timers.forEach((timer, pane) => {
        window.clearTimeout(timer);
        delete pane.dataset.scrolling;
      });
    };
  }, []);

  useEffect(() => {
    if (task?.pending_approval) setInspectorOpen(true);
  }, [task?.pending_approval]);

  useEffect(() => {
    if (!pendingOperationId) return;
    const frame = requestAnimationFrame(() => {
      const approval = approvalRef.current;
      if (!approval) return;
      // Move only the reading pane, keeping the app header in place on short screens.
      for (let pane = approval.parentElement; pane; pane = pane.parentElement) {
        if (['auto', 'scroll'].includes(getComputedStyle(pane).overflowY)) {
          pane.scrollTop += approval.getBoundingClientRect().top - pane.getBoundingClientRect().top;
          break;
        }
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [pendingOperationId]);

  useEffect(() => {
    if (task?.status === 'unknown') setEvidenceTab('receipts');
    if (task?.status === 'backend_unavailable') setEvidenceTab('tests');
  }, [task?.task_id, task?.status]);

  const refreshTasks = useCallback(async (signal?: AbortSignal) => {
    if (isDesignPreview) return;
    const result = await request<{ tasks: TaskSummary[] }>('/tasks', { signal });
    setTasks(result.tasks);
  }, []);

  useEffect(() => {
    if (isDesignPreview) return;
    const controller = new AbortController();
    setBooting(true);
    void Promise.all([
      request<Bootstrap>('/bootstrap', { signal: controller.signal }),
      request<{ tasks: TaskSummary[] }>('/tasks', { signal: controller.signal }),
    ]).then(([configuration, result]) => {
      if (controller.signal.aborted) return;
      setBootstrap(configuration);
      setTasks(result.tasks);
      setError('');
      setSelectedId(current => current && result.tasks.some(item => item.task_id === current) ? current : null);
    }).catch(failure => { if (!isAbort(failure)) setError(errorMessage(failure)); })
      .finally(() => { if (!controller.signal.aborted) setBooting(false); });
    return () => controller.abort();
  }, [bootRevision]);

  useEffect(() => {
    if (!isDesignPreview) {
      try { if (selectedId) localStorage.setItem(selectedKey, selectedId); else localStorage.removeItem(selectedKey); } catch {}
    }
    mutationController.current?.abort();
    mutationController.current = null;
    setBusy('');
    setReconcileSession('');
    setReconcileOperation('');
    return () => mutationController.current?.abort();
  }, [selectedId]);

  useEffect(() => {
    if (!task) return;
    setTasks(current => current.some(item => item.task_id === task.task_id)
      ? current.map(item => item.task_id === task.task_id ? task : item) : [task, ...current]);
  }, [task]);

  useEffect(() => {
    if (isDesignPreview || !activeTaskId || activeTaskId === selectedId) return;
    const controller = new AbortController();
    const timer = setInterval(() => {
      void refreshTasks(controller.signal).catch(failure => { if (!isAbort(failure)) setError(errorMessage(failure)); });
    }, 3000);
    return () => { controller.abort(); clearInterval(timer); };
  }, [activeTaskId, selectedId, refreshTasks]);

  useEffect(() => {
    if (sidebarTab !== 'sessions') return;
    if (isDesignPreview) {
      setSessions(previewTasks.map(item => ({ session_id: item.session_id, task: item.title, status: item.status, updated_at: item.updated_at })));
      return;
    }
    const controller = new AbortController();
    setAuditLoading(true);
    void request<{ sessions: SessionSummary[] }>('/sessions', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setSessions(result.sessions); })
      .catch(failure => { if (!isAbort(failure)) setError(errorMessage(failure)); })
      .finally(() => { if (!controller.signal.aborted) setAuditLoading(false); });
    return () => controller.abort();
  }, [sidebarTab, revision, previewTasks]);

  useEffect(() => {
    setAuditData(null);
    if (!auditId) return;
    if (isDesignPreview) {
      setAuditData(previewTasks.find(item => item.session_id === auditId) ?? null);
      return;
    }
    const controller = new AbortController();
    setAuditLoading(true);
    void request<unknown>(`/sessions/${encodeURIComponent(auditId)}`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setAuditData(result); })
      .catch(failure => { if (!isAbort(failure)) setError(errorMessage(failure)); })
      .finally(() => { if (!controller.signal.aborted) setAuditLoading(false); });
    return () => controller.abort();
  }, [auditId, revision, previewTasks]);

  const chooseTask = useCallback((identifier: string | null) => {
    setSelectedId(identifier);
    setAuditId(null);
    setPrompt('');
    setMode('demo');
    setError('');
    setNotice('');
    setTab('conversation');
    setEvidenceTab(identifier === 'example-recovery' ? 'receipts' : 'changes');
    requestAnimationFrame(() => {
      mainPanelRef.current?.querySelector('.main-scroll')?.scrollTo({ top: 0 });
      if (!identifier) composerRef.current?.focus({ preventScroll: true });
    });
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (modelSettingsOpen) return;
      if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
      if (event.key.toLowerCase() === 'k' && !event.shiftKey) {
        event.preventDefault();
        setSidebarOpen(true);
        requestAnimationFrame(() => searchRef.current?.focus());
      } else if (event.key.toLowerCase() === 'o' && event.shiftKey) {
        event.preventDefault();
        chooseTask(null);
        setSidebarTab('tasks');
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [chooseTask, modelSettingsOpen]);

  const mutate = async (label: string, path: string, body: unknown): Promise<TaskSummary | null> => {
    if (!bootstrap || busy || mutationController.current) return null;
    if (isDesignPreview) {
      const decision = asRecord(body).decision;
      if (path.endsWith('/approval') && task) {
        const updated: TaskDetail = {
          ...task, active: false, pending_approval: null, status: 'incomplete', report_status: 'incomplete',
          approval_status: decision === 'approve' ? 'approved' : 'denied',
          events: [...task.events, { type: 'approval_decided', sequence: lastSequence(task.events) + 1, event_id: crypto.randomUUID(), status: decision === 'approve' ? 'approved' : 'denied' }],
        };
        setPreviewTasks(current => current.map(item => item.task_id === task.task_id ? updated : item));
        setNotice(`${decision === 'approve' ? '批准' : '拒绝'}交互已演示。示例未执行测试，也未修改文件。`);
        setEvidenceTab('receipts');
        return updated;
      }
      setNotice('当前是界面示例。请返回本地工作区使用真实任务、恢复和核对功能。');
      return null;
    }
    const controller = new AbortController();
    mutationController.current = controller;
    setBusy(label);
    setError('');
    setNotice('');
    try {
      const result = await request<TaskSummary>(path, { body, csrfToken: bootstrap.csrf_token, signal: controller.signal });
      if (controller.signal.aborted) return null;
      setRevision(current => current + 1);
      setNotice(`${label}已提交，任务状态以持久记录为准。`);
      void refreshTasks(controller.signal).catch(failure => { if (!isAbort(failure)) setError(errorMessage(failure)); });
      return result;
    } catch (failure) {
      if (!isAbort(failure)) {
        setError(errorMessage(failure));
        setRevision(current => current + 1);
      }
      return null;
    } finally {
      if (mutationController.current === controller) mutationController.current = null;
      if (!controller.signal.aborted) setBusy('');
    }
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!bootstrap || busy || modelSettingsSaving || activeTaskId || !prompt.trim()) return;
    let argumentsValue: unknown;
    if (mode === 'tool') {
      try {
        argumentsValue = JSON.parse(argumentsText);
        if (!argumentsValue || typeof argumentsValue !== 'object' || Array.isArray(argumentsValue)) throw new Error();
      } catch {
        setError('工具参数必须是有效的 JSON 对象，请检查引号、逗号与字段。');
        return;
      }
    }
    const creating = !selectedId || mode === 'tool';
    const body = { request_id: crypto.randomUUID(), prompt: prompt.trim(), mode, ...(mode === 'tool' ? { tool_name: toolName, arguments: argumentsValue } : {}) };
    const result = await mutate(creating ? '创建任务' : '继续会话', creating ? '/tasks' : `/tasks/${encodeURIComponent(selectedId!)}/messages`, body);
    if (result) {
      setPrompt('');
      if (result.task_id) setSelectedId(result.task_id);
      setAuditId(null);
    }
  };

  const taskAction = (action: string, label: string, body: unknown = {}) => {
    if (selectedId) void mutate(label, `/tasks/${encodeURIComponent(selectedId)}/${action}`, body);
  };

  const tools = (bootstrap?.tools ?? []).map(tool => typeof tool === 'string' ? { name: tool, description: '' } : tool);
  const selectedTool = tools.find(tool => tool.name === toolName);
  const connectionLabels = { loading: '读取任务', live: '事件流已连接', reconnecting: '正在重连，先核对记录', idle: '记录已同步', error: '连接异常' };
  const locked = Boolean(isDesignPreview || busy || modelSettingsSaving || activeTaskId || booting || !bootstrap);
  const normalizedFilter = taskFilter.trim().toLocaleLowerCase();
  const visibleTasks = tasks.filter(item => `${item.title} ${item.task_id}`.toLocaleLowerCase().includes(normalizedFilter));
  const visibleSessions = sessions.filter(item => `${item.task} ${item.session_id}`.toLocaleLowerCase().includes(normalizedFilter));
  const showInspector = inspectorOpen || Boolean(task?.pending_approval);
  const newTask = !selectedId && !auditId;
  const workspaceName = bootstrap?.workspace.split(/[\\/]/).filter(Boolean).at(-1) ?? '本地工作区';
  const inspect = (next: EvidenceTab) => {
    setEvidenceTab(next);
    setInspectorOpen(true);
  };
  const starters = [
    { title: '了解这个项目', description: '从工作区目录开始探索', icon: 'compass', mode: 'demo', tool: 'list_files', prompt: '概览当前项目，列出主要目录并解释入口。' },
    { title: '读取项目规则', description: '确认修改代码前的约定', icon: 'file', mode: 'tool', tool: 'rules', prompt: '读取当前项目的代码修改规则。' },
    { title: '查看文件变更', description: '检查工作区中的 Git 差异', icon: 'branch', mode: 'tool', tool: 'git_diff', prompt: '查看当前工作区尚未提交的 Git 文件差异。' },
  ] as const;

  return <div ref={workbenchRef} className={`workbench${sidebarOpen ? '' : ' sidebar-collapsed'}`} data-theme={theme}>
    <a className="skip-link" href="#main-workspace">跳到工作区</a>
    <aside id="session-sidebar" className="sidebar" aria-label="任务与会话" hidden={!sidebarOpen}>
      <div className="brand"><button className="brand-home" aria-label="CodeAtlas 首页" onClick={() => { chooseTask(null); setSidebarTab('tasks'); }}><span className="brand-mark"><Icon name="compass" /></span><strong>CodeAtlas</strong></button><button className="icon-button sidebar-collapse" aria-label="收起会话侧栏" title="收起侧栏" aria-expanded={sidebarOpen} aria-controls="session-sidebar" onClick={() => { setSidebarOpen(false); requestAnimationFrame(() => mainPanelRef.current?.querySelector<HTMLButtonElement>('.sidebar-expand')?.focus()); }}><Icon name="panel" /></button></div>
      <div className="sidebar-content">
        <button className="new-task" aria-keyshortcuts="Control+Shift+O Meta+Shift+O" onClick={() => { chooseTask(null); setSidebarTab('tasks'); }}><Icon name="plus" />新建会话<kbd>Ctrl ⇧ O</kbd></button>
        <label className="sidebar-search"><Icon name="search" /><span className="sr-only">搜索任务或会话</span><input ref={searchRef} type="search" placeholder="搜索会话" aria-keyshortcuts="Control+K Meta+K" value={taskFilter} onChange={event => setTaskFilter(event.target.value)} /><kbd>Ctrl K</kbd></label>
        <div className="project-switcher" title={bootstrap?.workspace}><span className="project-avatar"><Icon name="folder" /></span><div><strong>{workspaceName}</strong><span>本地工作区</span></div><span className={`service-dot ${bootstrap ? 'connected' : ''}`} /></div>
        <div className="sidebar-tabs" aria-label="列表类型"><button aria-pressed={sidebarTab === 'tasks'} onClick={() => setSidebarTab('tasks')}><Icon name="chat" />会话</button><button aria-pressed={sidebarTab === 'sessions'} onClick={() => setSidebarTab('sessions')}><Icon name="history" />审计记录</button></div>
        <div className="list-heading"><span>{sidebarTab === 'tasks' ? '最近会话' : '持久会话'}</span><button className="icon-button" aria-label="刷新列表" disabled={booting || Boolean(busy)} onClick={() => { setBootRevision(current => current + 1); setRevision(current => current + 1); }}><Icon name="refresh" /></button></div>
        <nav className="task-list" aria-label={sidebarTab === 'tasks' ? '任务列表' : '审计会话列表'}>
          {booting && <p className="sidebar-empty">正在连接本地服务…</p>}
          {sidebarTab === 'tasks' ? visibleTasks.length ? visibleTasks.map(item => <button className={`task-link ${selectedId === item.task_id && !auditId ? 'selected' : ''}`} aria-current={selectedId === item.task_id && !auditId ? 'page' : undefined} key={item.task_id} onClick={() => chooseTask(item.task_id)}><div className="task-title"><Icon name="chat" /><strong>{item.title || '未命名任务'}</strong></div><div className="task-meta"><span>{modeLabels[item.mode] ?? item.mode}</span><Badge value={item.status} /></div><time>{time(item.updated_at)}</time></button>) : !booting && <p className="sidebar-empty">{normalizedFilter ? '没有找到匹配的任务。' : <>还没有会话。<br />从一个想法开始。</>}</p> : visibleSessions.length ? visibleSessions.map(session => <button className={`task-link ${auditId === session.session_id ? 'selected' : ''}`} aria-current={auditId === session.session_id ? 'page' : undefined} key={session.session_id} onClick={() => { setAuditId(session.session_id); setError(''); }}><strong>{display(session.task, '持久会话')}</strong><code className="session-short">{session.session_id}</code><Badge value={session.status} /></button>) : <p className="sidebar-empty">{auditLoading ? '正在读取会话…' : normalizedFilter ? '没有找到匹配的会话。' : '暂无可审计会话。'}</p>}
        </nav>
      </div>
      {!isDesignPreview && <button className="sidebar-model-settings" disabled={!bootstrap || modelSettingsSaving} onClick={() => setModelSettingsOpen(true)}><Icon name="code" /><span>模型设置</span><span>{modelSettingsSaving ? '正在保存' : bootstrap?.model_configured ? '已配置' : '接入模型'}</span></button>}
      <div className="sidebar-assurance"><Icon name="shield" /><span>操作前确认，执行后留痕</span></div>
      <footer className="sidebar-footer"><span className="profile-avatar">CA</span><div><strong>本地工作区</strong><span>{isDesignPreview ? '界面预览' : bootstrap ? '本机服务已连接' : '等待本机服务'}</span></div><button className="icon-button theme-toggle" aria-label={theme === 'light' ? '切换深色主题' : '切换浅色主题'} title={theme === 'light' ? '切换深色主题' : '切换浅色主题'} onClick={() => setTheme(current => current === 'light' ? 'dark' : 'light')}><Icon name={theme === 'light' ? 'moon' : 'sun'} /></button></footer>
    </aside>

    <div className="workspace-shell">
      <div className={`workspace-columns${showInspector ? ' has-inspector' : ''}`}>
        <main ref={mainPanelRef} id="main-workspace" className={`main-panel${newTask ? ' is-new-task' : ''}`} tabIndex={-1}>
          <header className="topbar">
            <div className="workspace-location">
              <button className="icon-button sidebar-expand" aria-label="展开会话侧栏" title="展开侧栏" aria-expanded={sidebarOpen} aria-controls="session-sidebar" onClick={() => { setSidebarOpen(true); requestAnimationFrame(() => searchRef.current?.focus()); }}><Icon name="panel" /></button>
              <Icon name={auditId ? 'history' : 'chat'} />
              <h1 title={auditId ? '会话审计' : task?.title}>{auditId ? '会话审计' : newTask ? '新建会话' : task?.title || '正在读取任务…'}</h1>
            </div>
            <div className="topbar-actions">
              <button ref={inspectorToggleRef} className="inspector-toggle" aria-label="执行证据" aria-pressed={showInspector} aria-controls="task-inspector" onClick={() => setInspectorOpen(current => !current)} disabled={Boolean(task?.pending_approval)} title={task?.pending_approval ? '待审批期间保持证据面板展开' : '展开或收起执行证据'}><Icon name="panel" /></button>
            </div>
          </header>
      {isDesignPreview && <div className="preview-banner"><span><span className="preview-label">界面示例</span>仅展示交互，未连接服务或执行操作</span><a href="/">返回本地工作区<Icon name="arrow" /></a></div>}
      {(error || taskError) && <div className="error-banner" role="alert"><div><strong>需要处理</strong><p>{error || taskError}</p></div><button onClick={() => { setBootRevision(current => current + 1); setRevision(current => current + 1); }}>重新读取</button></div>}
      {notice && <div className="notice-banner" role="status">{notice}<button aria-label="关闭提示" onClick={() => setNotice('')}>×</button></div>}
          {task && !auditId && <div className="task-connection"><span>{modeLabels[task.mode]}模式</span><span className={`connection connection-${connection}`} role="status"><span className="service-dot" />{connectionLabels[connection]}</span></div>}
          {auditId ? <section className="audit-view"><div className="audit-title"><code>{auditId}</code><button onClick={() => setAuditId(null)}>返回任务</button></div>{auditLoading ? <p className="quiet-empty" role="status">正在读取审计记录…</p> : <JsonView value={auditData} label="完整会话、操作与审计事件" open />}</section> : <>
            {task && <TaskProgress task={task} onInspect={inspect} />}
            {task && <div className="view-tabs" aria-label="任务视图"><button aria-pressed={tab === 'conversation'} onClick={() => setTab('conversation')}>对话</button><button aria-pressed={tab === 'events'} onClick={() => setTab('events')}>事件流 <span>{task.events.length}</span></button><span className="sequence-label">持久序号 {lastSequence(task.events) >= 0 ? `#${lastSequence(task.events)}` : '—'}</span></div>}
            <div className="main-scroll" aria-busy={connection === 'loading'}>
              {selectedId && !task ? <div className="quiet-empty" role="status">{taskError ? '任务未能读取。请重新读取，或从左侧选择其他任务。' : '正在读取任务与事件记录…'}</div> : task ? tab === 'conversation' ? <Conversation task={task} /> : <Timeline events={task.events} onInspect={inspect} /> : <section className="welcome"><div className="welcome-symbol"><Icon name="compass" /></div><h2 className="welcome-heading">开始一个开发任务</h2><p className="welcome-subtitle">从 {workspaceName} 的一个开发目标开始。</p><div className="welcome-followup"><div className="starter-cards" aria-label="开始一个任务">{starters.map(starter => <button type="button" className="starter-card" key={starter.title} disabled={locked} onClick={() => { setMode(starter.mode); setToolName(starter.tool); setArgumentsText(toolArguments(starter.tool)); setPrompt(starter.prompt); composerRef.current?.focus(); }}><Icon name={starter.icon} /><strong>{starter.title}</strong><span>{starter.description}</span></button>)}</div><a className="preview-link" href="?preview=1">查看审批流程示例<Icon name="arrow" /></a></div></section>}
              {task?.pending_approval && <div className="approval-anchor" ref={approvalRef}><Approval preview={task.pending_approval} busy={Boolean(busy) || (!isDesignPreview && connection !== 'live')} onDecision={(operationId, snapshot, decision) => taskAction('approval', decision === 'approve' ? '批准操作' : '拒绝操作', { operation_id: operationId, snapshot_sha256: snapshot, decision })} /></div>}
            </div>
            <form className="composer" onSubmit={event => void submit(event)}>
              <div className="composer-card" data-locked={locked}>
              {mode === 'tool' && <div className="tool-fields"><label htmlFor="tool-name">选择工具</label><select id="tool-name" value={toolName} disabled={locked} onChange={event => { setToolName(event.target.value); setArgumentsText(toolArguments(event.target.value)); }}>{tools.map(tool => <option value={tool.name} key={tool.name}>{toolLabels[tool.name] ?? tool.name} / {tool.name}</option>)}</select><p className="muted">{selectedTool?.description}</p><label htmlFor="tool-arguments">工具参数（JSON 对象）</label><textarea id="tool-arguments" className="arguments-input" value={argumentsText} disabled={locked} onChange={event => setArgumentsText(event.target.value)} rows={5} spellCheck={false} />{selectedTool?.parameters && <JsonView value={selectedTool.parameters} label="查看工具参数定义" />}</div>}
              <label className="sr-only" htmlFor="task-prompt">{selectedId && mode !== 'tool' ? '继续会话的消息' : '任务需求'}</label><textarea ref={composerRef} id="task-prompt" aria-describedby="composer-mode-help" placeholder={mode === 'tool' ? '为这次工具操作写一个目的…' : selectedId ? '继续描述你的想法…' : '描述任务、提出问题，或一起探索代码…'} value={prompt} disabled={locked} rows={3} maxLength={16000} onChange={event => setPrompt(event.target.value)} onKeyDown={event => { if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') event.currentTarget.form?.requestSubmit(); }} />
              <div className="composer-bottom"><div className="composer-controls"><span className="composer-workspace" title={bootstrap?.workspace}><Icon name="folder" />{workspaceName}</span><span className="composer-divider" /><div className="mode-tabs" aria-label="任务模式">{(['demo', 'model', 'tool'] as const).map(value => <button type="button" key={value} aria-pressed={mode === value} disabled={locked || (value === 'model' && !bootstrap?.model_configured)} title={value === 'model' && !bootstrap?.model_configured ? '请在本地服务配置模型后使用' : undefined} onClick={() => setMode(value)}>{modeLabels[value]}</button>)}</div></div><button type="submit" className="primary send-button" aria-label={busy ? '正在提交' : mode === 'tool' ? '新建工具任务' : selectedId ? '继续会话' : '创建任务'} title="Ctrl / ⌘ + Enter 发送" disabled={locked || !prompt.trim() || (mode === 'tool' && !selectedTool)}><Icon name="arrow" /></button></div>
              </div>
              <div className="composer-caption"><p id="composer-mode-help" className="mode-help">{isDesignPreview ? '界面示例，可切换会话、证据和审批状态。' : busy ? `${busy}中…` : task?.active ? task.pending_approval ? '等待逐项审批，核对后再继续。' : '任务正在运行，可在执行证据面板取消。' : activeTaskId ? '工作区有任务运行中，请先从会话列表处理。' : mode === 'demo' ? '演示模式使用假模型与真实只读工具。' : mode === 'model' ? '使用已配置的真实模型服务。' : '补丁与隔离测试需要逐项审批。'}</p><span className="composer-shortcut">Ctrl / ⌘ ↵</span></div>
            </form>

          </>}
        </main>

        <aside id="task-inspector" className="inspector" aria-label="任务检查器" hidden={!showInspector}>
          <div className="inspector-title"><div><Icon name="branch" /><h2>执行证据</h2></div><button className="icon-button" aria-label="收起执行证据" disabled={Boolean(task?.pending_approval)} title={task?.pending_approval ? '待审批期间保持证据面板展开' : '收起执行证据'} onClick={() => { setInspectorOpen(false); inspectorToggleRef.current?.focus(); }}><Icon name="close" /></button></div>
          <div className="evidence-tabs" role="tablist" aria-label="执行证据">{([{ value: 'changes', label: '变更', icon: 'branch' }, { value: 'tests', label: '测试', icon: 'terminal' }, { value: 'receipts', label: '回执', icon: 'history' }] as const).map((item, index, items) => <button key={item.value} id={`evidence-tab-${item.value}`} role="tab" aria-selected={evidenceTab === item.value} aria-controls="evidence-panel" tabIndex={evidenceTab === item.value ? 0 : -1} onClick={() => setEvidenceTab(item.value)} onKeyDown={event => { const next = event.key === 'ArrowRight' ? (index + 1) % items.length : event.key === 'ArrowLeft' ? (index + items.length - 1) % items.length : event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1 : -1; if (next >= 0) { event.preventDefault(); setEvidenceTab(items[next].value); document.getElementById(`evidence-tab-${items[next].value}`)?.focus(); } }}><Icon name={item.icon} />{item.label}</button>)}</div>
          <div className="inspector-scroll">
          {task ? <>
            <section className="inspector-section task-state"><div className="state-heading"><span className={`service-dot ${task.pending_approval ? 'waiting' : ''}`} /><h3>{task.pending_approval ? '等待你的审批' : task.status === 'unknown' ? '结果需核对' : '当前运行'}</h3></div><dl className="metadata"><Field label="任务状态"><Badge value={task.status} /></Field><Field label="交付核验"><Badge value={task.report_status} empty="未生成" /></Field><Field label="操作审批"><Badge value={task.approval_status} /></Field>{task.error_code && <Field label="未完成原因"><code className="error-code">{task.error_code}</code></Field>}</dl></section>

            <div id="evidence-panel" className="evidence-panel" role="tabpanel" aria-labelledby={`evidence-tab-${evidenceTab}`} tabIndex={0}><Evidence task={task} tab={evidenceTab} /></div>
            <section className="inspector-section"><details className="run-details"><summary>运行信息<span>本地记录</span></summary><dl className="metadata"><Field label="任务 ID"><code>{task.task_id}</code></Field><Field label="会话 ID"><code>{task.session_id}</code></Field><Field label="运行 ID"><code>{display(task.run_id)}</code></Field><Field label="最近更新">{time(task.updated_at)}</Field><Field label="工作区"><code>{task.workspace}</code></Field></dl></details><button className="text-button" onClick={() => { setAuditId(task.session_id); setSidebarTab('sessions'); }}>查看完整会话审计<Icon name="arrow" /></button></section>
            <section className="inspector-section recovery-section"><details open={task.status === 'unknown'}><summary>未知操作核对</summary><p className="muted">从审计记录复制关联操作会话与操作 ID，核对当前结果。</p><form className="reconcile-form" onSubmit={event => { event.preventDefault(); taskAction('reconcile', '核对操作', { session_id: reconcileSession.trim(), operation_id: reconcileOperation.trim() }); }}><label htmlFor="reconcile-session">操作会话 ID</label><input id="reconcile-session" value={reconcileSession} disabled={Boolean(busy) || task.active} onChange={event => setReconcileSession(event.target.value)} placeholder="session_id" autoComplete="off" /><label htmlFor="reconcile-operation">操作 ID</label><input id="reconcile-operation" value={reconcileOperation} disabled={Boolean(busy) || task.active} onChange={event => setReconcileOperation(event.target.value)} placeholder="operation_id" autoComplete="off" /><button disabled={Boolean(busy) || task.active || !reconcileSession.trim() || !reconcileOperation.trim()}>核对关联操作</button></form></details></section>
            <div className="task-actions"><button disabled={Boolean(busy) || task.active} onClick={() => taskAction('recover', '恢复核对')}><Icon name="refresh" />恢复并核对</button><button disabled={Boolean(busy) || !task.active} className="danger-text" onClick={() => taskAction('cancel', '取消任务')}><Icon name="stop" />取消任务</button></div>
          </> : <div id="evidence-panel" className="inspector-empty" role="tabpanel" aria-labelledby={`evidence-tab-${evidenceTab}`} tabIndex={0}><Icon name={evidenceTab === 'changes' ? 'branch' : evidenceTab === 'tests' ? 'terminal' : 'history'} /><h3>{evidenceTab === 'changes' ? '暂无文件变更' : evidenceTab === 'tests' ? '暂无测试结果' : '暂无操作回执'}</h3><p>选择或新建会话后，在这里查看执行证据</p></div>}
          </div>
        </aside>
      </div>

    </div>
    {modelSettingsOpen && bootstrap && !isDesignPreview && <ModelSettings csrfToken={bootstrap.csrf_token} taskActive={Boolean(activeTaskId || task?.active || busy || booting)} onSavingChange={setModelSettingsSaving} onSaved={settings => {
      setBootstrap(current => current ? { ...current, model_configured: settings.model_configured } : current);
      if (!settings.model_configured) setMode(current => current === 'model' ? 'demo' : current);
      setNotice('模型设置已保存。发送前请显式选择任务模式。');
    }} onClose={() => setModelSettingsOpen(false)} />}
  </div>;
}
