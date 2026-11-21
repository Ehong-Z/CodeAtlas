import type { Bootstrap, TaskDetail } from './types.ts';

// An opt-in, in-memory UI example. It never calls the service or executes tools.
export const isDesignPreview = new URLSearchParams(window.location.search).get('preview') === '1';

export const previewBootstrap: Bootstrap = {
  workspace: 'D:\\Files\\zou\\CodeAtlas', model_configured: false, csrf_token: '',
  tools: ['list_files', 'read_file', 'search_text', 'rules', 'git_status', 'git_diff', 'run_tests', 'propose_patch'],
};

const exampleTime = '2026-11-19T10:24:00+08:00';
const snapshot = 'c8f42a71b6d3e901a52709fd84b21e60c37a4d85f9b607e31c28a36d5e7f1092';
const exampleDiff = 'diff --git a/app/tools/registry.py b/app/tools/registry.py\n--- a/app/tools/registry.py\n+++ b/app/tools/registry.py\n@@ -74,5 +74,7 @@ def run_tests(self, request):\n     backend = self.backend.check()\n-    return self.executor.run(request)\n+    if backend.status != "ready":\n+        return blocked("sandbox_unavailable")\n+    return self.executor.run(request, isolated=True)\n';
const base = {
  mode: 'demo' as const, report_status: 'progress', approval_status: 'none', run_id: 'example-run-01',
  updated_at: exampleTime, workspace: previewBootstrap.workspace, error_code: null, completion_report: null,
};

export function createPreviewTasks(): TaskDetail[] {
  return [
    {
      ...base, task_id: 'example-isolation', session_id: 'example-session-01', title: '修复测试隔离检查',
      status: 'awaiting_approval', approval_status: 'pending', active: true,
      messages: [
        { role: 'user', content: '检查测试隔离流程，确保隔离后端不可用时明确停止，并验证对应的测试。' },
        { role: 'assistant', content: '我已梳理工具调用与隔离后端的检查路径。需要让执行入口先确认后端就绪，再交给隔离执行器。\n\n接下来的验证计划：\n1. 核对隔离检查与执行入口\n2. 检查变更的影响范围\n3. 在受控环境中运行相关测试' },
        { role: 'tool', tool_call_id: 'example-diff', content: JSON.stringify({ tool_name: 'git_diff', status: 'success', diff: exampleDiff, note: '界面示例中的候选差异，未写入文件。' }) },
        { role: 'assistant', content: '候选变更与验证计划已准备好。请核对下方的测试提议；右侧可查看文件差异与关联记录。' },
      ],
      events: [
        { type: 'task_started', sequence: 0, event_id: 'example-0', status: 'running', timestamp: exampleTime },
        { type: 'tool_finished', sequence: 1, event_id: 'example-1', tool_name: 'read_file', status: 'success', timestamp: exampleTime },
        { type: 'tool_finished', sequence: 2, event_id: 'example-2', tool_name: 'git_diff', status: 'success', timestamp: exampleTime },
        { type: 'approval_required', sequence: 3, event_id: 'example-3', tool_name: 'run_tests', status: 'pending', timestamp: exampleTime },
      ],
      pending_approval: {
        operation_id: 'example-test-01', snapshot_sha256: snapshot, expires_at: Date.now() / 1000 + 3600,
        operation: { action: 'run_tests', arguments: { request: { paths: ['app', 'tests'], start_directory: 'tests', pattern: 'test*.py' } } },
        manifest: { files: ['app/tools/registry.py', 'tests/test_sandbox.py'], execution: '隔离容器', network: 'disabled', source_writeback: false },
        effects: { execution: '仅在隔离副本中运行测试', workspace_changes: '无', network: '禁用' },
      },
    },
    {
      ...base, task_id: 'example-overview', session_id: 'example-session-02', title: '梳理项目结构与入口',
      status: 'incomplete', report_status: 'incomplete', active: false, pending_approval: null,
      messages: [
        { role: 'user', content: '概览项目结构，找出 CLI、Web 服务和前端的入口。' },
        { role: 'assistant', content: 'CodeAtlas 围绕受控的本地开发任务组织。\n\napp/cli — 持续终端对话\napp/web — 本地 HTTP 服务与任务管理\nconsole/src — React 控制台\napp/tools — 文件读取、补丁提议与隔离测试\ntests — 回归验证\n\n这是结构阅读记录，尚无代码交付与测试证据。' },
      ],
      events: [{ type: 'model_finished', sequence: 0, event_id: 'example-overview-0', status: 'incomplete', timestamp: exampleTime }],
      completion_report: { status: 'incomplete', summary_only: true, is_complete: false },
    },
    {
      ...base, task_id: 'example-recovery', session_id: 'example-session-03', title: '核对中断后的操作结果',
      status: 'unknown', report_status: 'blocked', error_code: 'operation_outcome_unknown', active: false, pending_approval: null,
      messages: [
        { role: 'user', content: '恢复中断的会话，并核对最后一次操作的回执。' },
        { role: 'assistant', content: '会话历史已保留。最后一次操作结果未知，需要先核对关联回执，再决定后续步骤。' },
      ],
      events: [{ type: 'task_recovered', sequence: 0, event_id: 'example-recovery-0', status: 'unknown', timestamp: exampleTime }],
    },
  ];
}
