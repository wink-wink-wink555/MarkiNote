import { QueryClient } from '@tanstack/react-query';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { UI_PREFERENCES_KEY } from '@/shared/lib/preferences';
import { renderApp } from '@/test/render';
import { server } from '@/test/mocks/server';
import { clearApiKeys } from '../model/apiKeyStorage';
import { ChatPanel } from './ChatPanel';
import i18n from '@/shared/i18n';

describe('ChatPanel', () => {
  beforeEach(() => clearApiKeys());

  it('exposes panel state, log, and composer semantics with IME-safe submission', async () => {
    const scrollIntoView = vi.spyOn(Element.prototype, 'scrollIntoView');
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole('complementary')).toHaveAttribute('aria-busy', 'false'));

    const log = screen.getByRole('log');
    expect(log).toHaveAttribute('aria-live', 'polite');
    expect(log).toHaveAttribute('aria-busy', 'false');

    const composer = screen.getByRole('textbox');
    expect(composer).toHaveAccessibleName();
    expect(composer).toHaveAttribute('id', 'ai-composer-input');
    expect(composer).toHaveAttribute('name', 'markinote-ai-message');
    expect(composer).toHaveAttribute('aria-describedby', 'ai-composer-meta');

    const more = screen.getByRole('button', { name: 'More AI actions' });
    expect(more).toHaveAttribute('aria-expanded', 'false');
    await user.click(more);
    expect(screen.getByRole('menuitem', { name: 'History' })).toBeVisible();
    expect(screen.getByRole('menuitem', { name: 'AI settings' })).toBeVisible();
    await user.keyboard('{Escape}');

    await user.type(composer, 'IME message');
    fireEvent.compositionStart(composer);
    fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter' });
    await new Promise((resolve) => window.setTimeout(resolve, 20));
    expect(screen.queryByText('Hello')).not.toBeInTheDocument();
    expect(composer).toHaveValue('IME message');

    fireEvent.compositionEnd(composer);
    fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter' });
    expect(await screen.findByText('Hello')).toBeInTheDocument();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('restores focus after transient AI panels close', async () => {
    const user = userEvent.setup();
    const { container } = renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole('complementary')).toHaveAttribute('aria-busy', 'false'));

    const more = screen.getByRole('button', { name: 'More AI actions' });
    await user.click(more);
    await user.click(screen.getByRole('menuitem', { name: 'History' }));
    await user.click(screen.getByRole('button', { name: 'Go up' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'More AI actions' })).toHaveFocus());

    const attach = container.querySelector<HTMLButtonElement>('.ai-composer button[aria-haspopup="dialog"]');
    expect(attach).not.toBeNull();
    await user.click(attach!);
    await user.click(screen.getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(attach).toHaveFocus());
  });

  it('applies the context menu only to the next message and keeps explicit Ask separate from write access', async () => {
    const requests: Record<string, unknown>[] = [];
    server.use(http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
      requests.push(await request.json() as Record<string, unknown>);
      return new HttpResponse('event: conversation_id\ndata: {"schemaVersion":1,"runId":"fresh","sequence":1,"type":"conversation_id","data":{"id":"c"}}\n\nevent: done\ndata: {"schemaVersion":1,"runId":"fresh","sequence":2,"type":"done","data":{"conversation_id":"c"}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
    }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="A.md" language="en" onFilesChanged={vi.fn()} />);
    const field = await screen.findByRole('textbox');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Conversation mode' }), 'ask');
    await user.type(field, 'First message{Enter}');
    await user.click(await screen.findByRole('button', { name: 'Context' }));
    const ignore = screen.getByRole('menuitemcheckbox');
    expect(ignore).toHaveAttribute('aria-checked', 'false');
    await user.click(ignore);
    await user.type(field, 'Second message{Enter}');
    await waitFor(() => expect(requests).toHaveLength(2));
    await user.type(field, 'Third message{Enter}');
    await waitFor(() => expect(requests).toHaveLength(3));
    expect(requests.map(r => r.fresh_context)).toEqual([false, true, false]);
    expect(requests[1]).toMatchObject({ context_file: 'A.md', intent: 'ask', allow_write_tools: false });
  });

  it('restores a paused task and sends only its revision and a one-time write grant', async () => {
    const task = { id: 'edit-b', revision: 2, title: 'Edit B.md', targets: ['B.md'], reason: 'write_permission_required', approval_ids: [] };
    const id = 'paused';
    let payload: Record<string, unknown> | undefined;
    server.use(
      http.get('http://localhost/api/v1/conversations', () => HttpResponse.json({ items: [{ id, title: 'Earlier edit', message_count: 1, pending_count: 1 }] })),
      http.get('http://localhost/api/v1/conversations/paused', () => HttpResponse.json({ conversation: { id, title: 'Earlier edit', messages: [{ role: 'user', content: task.title }], tasks: [task] } })),
      http.get('http://localhost/api/v1/conversations/paused/tasks', () => HttpResponse.json([])),
      http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
        payload = await request.json() as Record<string, unknown>;
        return new HttpResponse('event: done\ndata: {"schemaVersion":1,"runId":"resume","sequence":1,"type":"done","data":{"conversation_id":"paused","state":"completed","workflow_changed":true}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
      }),
    );
    const beforeSend = vi.fn(() => Promise.resolve(true));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="C.md" language="en" onFilesChanged={vi.fn()} beforeSend={beforeSend} />);
    await user.click(await screen.findByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'History' }));
    await user.click(await screen.findByRole('button', { name: /Earlier edit.*Pending/ }));
    await user.click(await screen.findByRole('button', { name: 'Enable writing for this task and review' }));
    await waitFor(() => expect(screen.queryByText('This task needs write permission')).toBeNull());
    expect(payload).toMatchObject({ task_id: 'edit-b', task_revision: 2, task_action: 'resume', allow_write_tools: false, task_write_grant: true, context_file: '', attached_files: [], editable_files: [], writable_directories: [] });
    expect(beforeSend).toHaveBeenCalledWith('', ['B.md']);
    expect(screen.getByRole('button', { name: 'Read-only chat' })).toBeVisible();
  });

  it.each([
    { locale: 'en', continuation: 'Continue', readOnly: 'Read-only for this turn', review: 'Review before writing', permission: 'Scoped write access', confirmed: 'Operation permission', effective: 'Effective mode' },
    { locale: 'zh-CN', continuation: '继续', readOnly: '本轮只读', review: '先审阅再写入', permission: '按范围授权写入', confirmed: '执行权限', effective: '实际模式' },
  ])('keeps ordinary Ask separate from pending tasks and displays the server scope in $locale', async ({ locale, continuation, readOnly, review, permission, confirmed, effective }) => {
    await i18n.changeLanguage(locale);
    const task = { id: 'task-b', mode: 'edit', revision: 2, title: 'B.md', targets: ['B.md'], reason: 'write_permission_required', approval_ids: [] };
    const scope = {
      write_enabled: true, intent: 'ask', requested_intent: 'ask', intent_reason: 'explicit_ask', write_policy: 'read_only', run_id: 'run-ask',
      fresh_context: false, targets: [], editable_files: [], writable_directories: [], language: locale, reply_language: locale,
    };
    const requests: Record<string, unknown>[] = [];
    server.use(
      http.get('http://localhost/api/v1/conversations', () => HttpResponse.json({ items: [{ id: 'pending', title: 'B note', message_count: 1, pending_count: 1 }] })),
      http.get('http://localhost/api/v1/conversations/pending', () => HttpResponse.json({ conversation: { id: 'pending', revision: 2, title: 'B note', messages: [{ role: 'user', message_id: 'old-message', message_kind: 'message', content: task.title }], tasks: [task] } })),
      http.get('http://localhost/api/v1/conversations/pending/tasks', () => HttpResponse.json([task])),
      http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
        requests.push(await request.json() as Record<string, unknown>);
        const accepted = { message_id: 'next-message', message_kind: 'message', scope, revision: 3 };
        const events = [
          { type: 'conversation_id', data: { id: 'pending', ...accepted } },
          { type: 'done', data: { conversation_id: 'pending', ...accepted, revision: 4 } },
        ];
        return new HttpResponse(events.map((event, index) => `event: ${event.type}\ndata: ${JSON.stringify({ schemaVersion: 1, runId: 'run-ask', sequence: index + 1, ...event })}\n\n`).join(''), { headers: { 'Content-Type': 'text/event-stream' } });
      }),
    );
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="C.md" language={locale} onFilesChanged={vi.fn()} />);
    await user.click(await screen.findByRole('button', { name: i18n.t('aiMoreActions') }));
    await user.click(screen.getByRole('menuitem', { name: i18n.t('history') }));
    await user.click(await screen.findByRole('button', { name: /B note/ }));
    await user.click(screen.getByRole('button', { name: i18n.t('chatReadOnly') }));
    await user.click(screen.getByRole('checkbox', { name: new RegExp(i18n.t('writeTools')) }));
    await user.click(screen.getByRole('button', { name: `${i18n.t('close')}: ${i18n.t('aiSettings')}` }));
    const mode = screen.getByRole('combobox', { name: i18n.t('chatIntent') });
    await user.selectOptions(mode, 'edit');
    expect(screen.getByRole('button', { name: permission })).toBeVisible();
    await user.selectOptions(mode, 'review');
    expect(screen.getByRole('button', { name: review })).toBeVisible();
    await user.selectOptions(mode, 'ask');
    expect(screen.getByRole('button', { name: readOnly })).toBeVisible();
    await user.type(screen.getByRole('textbox'), `${continuation}{Enter}`);
    await waitFor(() => expect(requests).toHaveLength(1));
    expect(requests[0]).toMatchObject({ message: continuation, intent: 'ask', language: locale, allow_write_tools: true, reply_language: 'auto' });
    expect(requests[0]).not.toHaveProperty('task_id');
    expect(requests[0]).not.toHaveProperty('task_write_grant');
    await waitFor(() => expect(screen.getByRole('log')).toHaveAttribute('aria-busy', 'false'));
    const scopeDetails = screen.getAllByText(i18n.t('turnScope')).at(-1)!;
    await user.click(scopeDetails);
    expect(scopeDetails.closest('details')).toHaveTextContent(confirmed);
    expect(scopeDetails.closest('details')).toHaveTextContent(readOnly);
    expect(scopeDetails.closest('details')).toHaveTextContent(effective);
    expect(mode).toHaveValue('ask');
  });

  it('prepares an explicit review without enabling writing and keeps reply language independent', async () => {
    let payload: Record<string, unknown> | undefined;
    const task = { id: 'review-b', mode: 'review', revision: 2, title: 'Review B.md', targets: ['B.md'], reason: 'review_again', approval_ids: [] };
    server.use(http.get('http://localhost/api/v1/conversations', () => HttpResponse.json({ items: [{ id: 'review', title: 'Review B', message_count: 1, pending_count: 1 }] })),
      http.get('http://localhost/api/v1/conversations/review', () => HttpResponse.json({ conversation: { id: 'review', title: 'Review B', messages: [], tasks: [task] } })),
      http.get('http://localhost/api/v1/conversations/review/tasks', () => HttpResponse.json([])),
      http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
        payload = await request.json() as Record<string, unknown>;
        return new HttpResponse('event: done\ndata: {"schemaVersion":1,"runId":"review-run","sequence":1,"type":"done","data":{"conversation_id":"review","state":"completed","workflow_changed":true}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
      }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="A.md" language="en" onFilesChanged={vi.fn()} />);
    await user.click(await screen.findByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'AI settings' }));
    const language = screen.getByRole('combobox', { name: 'Reply language' });
    expect(language).toHaveValue('auto');
    await user.selectOptions(language, 'zh-CN');
    expect(JSON.parse(localStorage.getItem(UI_PREFERENCES_KEY) ?? '{}')).toMatchObject({ aiReplyLanguage: 'zh-CN' });
    await user.click(screen.getByRole('button', { name: 'Close: AI settings' }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Conversation mode' }), 'review');
    expect(screen.getByRole('button', { name: 'Review before writing' })).toBeVisible();
    await user.type(screen.getByRole('textbox'), 'Review the title{Enter}');
    await waitFor(() => expect(payload).toMatchObject({ intent: 'review', allow_write_tools: false, language: 'en', reply_language: 'zh-CN' }));
    expect(payload).not.toHaveProperty('task_write_grant');
    await waitFor(() => expect(screen.getByRole('log')).toHaveAttribute('aria-busy', 'false'));
    await user.click(screen.getByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'History' }));
    await user.click(await screen.findByRole('button', { name: /Review B/ }));
    await user.click(await screen.findByRole('button', { name: 'Resume task' }));
    await waitFor(() => expect(payload).toMatchObject({ task_action: 'resume', task_id: 'review-b', allow_write_tools: false, reply_language: 'zh-CN' }));
    expect(payload).not.toHaveProperty('task_write_grant');
  });

  it.each([
    ['en', 'Too many requests (429). Wait before retrying.'],
    ['zh-CN', '请求过于频繁（429）。请稍后重试。'],
  ])('preserves an unaccepted draft on a localized gateway rate limit (%s)', async (locale, message) => {
    await i18n.changeLanguage(locale);
    server.use(http.post('http://localhost/api/v1/agent/chat', () => HttpResponse.json({
      title: 'Too Many Requests', status: 429, code: 'rate_limited',
    }, { status: 429 })));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language={locale} onFilesChanged={vi.fn()} />);
    const input = await screen.findByRole('textbox');
    await user.type(input, 'Unsent draft{Enter}');
    await waitFor(() => expect(input).toHaveValue('Unsent draft'));
    expect(await screen.findByText(content => content.startsWith(message))).toBeVisible();
    expect(screen.getByRole('log')).not.toHaveTextContent('Unsent draft');
  });

  it('lets the user remove the automatic current-file context before sending', async () => {
    let payload: Record<string, unknown> | undefined;
    server.use(http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
      payload = await request.json() as Record<string, unknown>;
      return new HttpResponse(
        'event: token\ndata: {"schemaVersion":1,"runId":"context-run","sequence":1,"type":"token","data":{"content":"No context"}}\n\nevent: done\ndata: {"schemaVersion":1,"runId":"context-run","sequence":2,"type":"done","data":{"conversation_id":"context-conversation"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      );
    }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="Current.md" language="en" onFilesChanged={vi.fn()} />);

    expect(await screen.findByText('Current: Current.md')).toBeInTheDocument();
    expect(screen.queryByText('1/5')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Remove: Current.md' }));
    expect(screen.queryByText('Current: Current.md')).not.toBeInTheDocument();
    await user.type(screen.getByRole('textbox', { name: /Message the AI assistant/i }), 'Do not attach it');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    expect(await screen.findByText('No context')).toBeInTheDocument();
    expect(payload).toMatchObject({ context_file: '', attached_files: [] });
  });

  it('uses a server-managed API key without requiring a browser key', async () => {
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);
    await waitFor(() => expect(screen.getByRole('complementary')).toHaveAttribute('aria-busy', 'false'));

    await user.type(screen.getByPlaceholderText(/Ask about docs/i), 'Say hello');
    const send = screen.getByRole('button', { name: 'Send' });
    expect(send).toBeEnabled();
    await user.click(send);

    expect(await screen.findByText('Hello')).toBeInTheDocument();
    expect(localStorage.getItem('markinote.apiKey')).toBeNull();
  });

  it('keeps unsent text when the referenced draft cannot be prepared', async () => {
    const beforeSend = vi.fn(() => Promise.resolve(false));
    let requests = 0;
    server.use(http.post('http://localhost/api/v1/agent/chat', () => { requests++; return HttpResponse.json({}); }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="Guide.md" language="en" onFilesChanged={vi.fn()} beforeSend={beforeSend} />);
    const input = screen.getByRole('textbox', { name: /Message the AI assistant/i });
    await user.type(input, 'Use the latest draft');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(beforeSend).toHaveBeenCalledWith('Guide.md', []));
    await waitFor(() => expect(input).toHaveValue('Use the latest draft'));
    expect(requests).toBe(0);
  });

  it('does not start an obsolete request after New chat during context preparation', async () => {
    let releasePreparation: (value: boolean) => void = () => undefined;
    const gate = new Promise<boolean>((resolve) => { releasePreparation = resolve; });
    const beforeSend = vi.fn(() => gate);
    let requests = 0;
    server.use(http.post('http://localhost/api/v1/agent/chat', () => {
      requests++;
      return new HttpResponse('event: done\ndata: {"schemaVersion":1,"runId":"new-run","sequence":1,"type":"done","data":{"conversation_id":"new-run"}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
    }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="Guide.md" language="en" onFilesChanged={vi.fn()} beforeSend={beforeSend} />);
    const input = screen.getByRole('textbox');
    await user.type(input, 'Old draft request');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(beforeSend).toHaveBeenCalledOnce());
    await user.click(screen.getByRole('button', { name: 'New chat' }));
    releasePreparation(true);
    await user.type(input, 'New request');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled());
    expect(input).toHaveValue('New request');
    expect(requests).toBe(0);
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(requests).toBe(1));
  });

  it('sends attachment roles independently of included reference files', async () => {
    let payload: unknown;
    server.use(http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
      payload = await request.json();
      return new HttpResponse('event: done\ndata: {"schemaVersion":1,"runId":"roles","sequence":1,"type":"done","data":{"conversation_id":"roles-conversation"}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } });
    }));
    const user = userEvent.setup();
    const { container } = renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);
    await user.click(container.querySelector<HTMLButtonElement>('.ai-composer button[aria-haspopup="dialog"]')!);
    await user.click(await screen.findByRole('treeitem', { name: 'Guide.md' }));
    await user.click(await screen.findByRole('treeitem', { name: 'Other.md' }));
    await user.click(screen.getByRole('button', { name: 'Confirm' }));
    const editable = screen.getByRole('button', { name: 'Editable: Other.md' });
    expect(editable).toHaveAttribute('aria-pressed', 'false');
    await user.click(editable);
    await user.type(screen.getByRole('textbox'), 'Use both documents');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(payload).toMatchObject({ attached_files: ['Guide.md', 'Other.md'], editable_files: ['Other.md'] }));
  });

  it('preserves an authoritative approval result even when the final stream event is missing', async () => {
    let requests = 0;
    const onFilesChanged = vi.fn();
    const approval = { id: 'approval-1', status: 'pending', target: 'Other.md', reason: 'unselected_resource' };
    const pending = { call_id: 'call-1', name: 'write_file', args: { path: 'Other.md', content: 'reviewed' }, result: 'Approval required', status: 'waiting_approval', approval };
    const committed = { ...pending, result: 'Committed', status: 'succeeded', approval: { ...approval, status: 'approved' }, resolved_approval_id: approval.id, backup_info: { type: 'write_file', path: 'Other.md', operation_index: 0 }, backup_group_id: 'backup-1' };
    const stream = (events: { type: string; data: unknown }[]) => new HttpResponse(events.map((event, index) => `event: ${event.type}\ndata: ${JSON.stringify({ schemaVersion: 1, runId: `run-${requests}`, sequence: index + 1, ...event })}\n\n`).join(''), { headers: { 'Content-Type': 'text/event-stream' } });
    server.use(http.post('http://localhost/api/v1/agent/chat', () => {
      requests++;
      if (requests === 1) return stream([
        { type: 'conversation_id', data: { id: 'approval-conversation' } },
        { type: 'tool_call', data: { call_id: pending.call_id, name: pending.name, args: pending.args } },
        { type: 'tool_result', data: pending },
        { type: 'done', data: { conversation_id: 'approval-conversation', state: 'waiting_approval' } },
      ]);
      return stream([{ type: 'tool_result', data: committed }]);
    }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={onFilesChanged} />);
    await user.type(screen.getByRole('textbox'), 'Modify Other.md');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await user.click(await screen.findByRole('button', { name: 'Allow and edit' }));
    expect(await screen.findByText('Approved and committed')).toBeVisible();
    await waitFor(() => expect(screen.getByRole('log')).toHaveAttribute('aria-busy', 'false'));
    expect(screen.queryByRole('button', { name: 'Allow and edit' })).not.toBeInTheDocument();
    expect(onFilesChanged).toHaveBeenCalledTimes(1);
    expect(onFilesChanged).toHaveBeenCalledWith('ai', [{ type: 'write_file', path: 'Other.md' }]);
  });

  it('queries the durable receipt when disconnected before the decision result arrives', async () => {
    const approval = { id: 'approval-lookup', status: 'pending', target: 'Other.md', reason: 'unselected_resource' };
    const pending = { call_id: 'call-lookup', name: 'write_file', args: { path: 'Other.md' }, result: 'Approval needed', status: 'waiting_approval', approval };
    let requests = 0;
    const lookup = vi.fn(() => HttpResponse.json({ ...pending, result: 'Committed', status: 'succeeded', approval: { ...approval, status: 'approved' }, backup_info: { type: 'write_file', path: 'Other.md', operation_index: 1 }, backup_group_id: 'group-lookup' }));
    server.use(http.post('http://localhost/api/v1/agent/chat', () => {
      requests++;
      const events = requests === 1 ? [
        { type: 'conversation_id', data: { id: 'lookup-conversation' } },
        { type: 'tool_call', data: { call_id: pending.call_id, name: pending.name, args: pending.args } },
        { type: 'tool_result', data: pending },
        { type: 'done', data: { conversation_id: 'lookup-conversation', state: 'waiting_approval' } },
      ] : [{ type: 'conversation_id', data: { id: 'lookup-conversation' } }];
      return new HttpResponse(events.map((event, index) => `event: ${event.type}\ndata: ${JSON.stringify({ schemaVersion: 1, runId: `lookup-${requests}`, sequence: index + 1, ...event })}\n\n`).join(''), { headers: { 'Content-Type': 'text/event-stream' } });
    }), http.get('http://localhost/api/v1/agent/conversations/lookup-conversation/approvals/approval-lookup', lookup));
    const onFilesChanged = vi.fn();
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={onFilesChanged} />);
    await user.type(screen.getByRole('textbox'), 'Modify Other.md');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await user.click(await screen.findByRole('button', { name: 'Allow and edit' }));
    expect(await screen.findByText('Approved and committed')).toBeVisible();
    expect(lookup).toHaveBeenCalledOnce();
    expect(requests).toBe(2);
    expect(onFilesChanged).toHaveBeenCalledOnce();
  });

  it('presents an incomplete SSE stream as failure and skips success invalidation', async () => {
    server.use(http.post('http://localhost/api/v1/agent/chat', () => new HttpResponse(
      'event: conversation_id\ndata: {"schemaVersion":1,"runId":"incomplete-run","sequence":1,"type":"conversation_id","data":{"id":"conv-incomplete"}}\n\nevent: token\ndata: {"schemaVersion":1,"runId":"incomplete-run","sequence":2,"type":"token","data":{"content":"Partial response"}}\n\n',
      { headers: { 'Content-Type': 'text/event-stream' } },
    )));
    const invalidateQueries = vi.spyOn(QueryClient.prototype, 'invalidateQueries');
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);

    await user.type(screen.getByPlaceholderText(/Ask about docs/i), 'Start a stream');
    await user.click(screen.getByRole('button', { name: 'Send' }));

    const partial = await screen.findByText('Partial response');
    expect(partial.closest('.chat-message')).toHaveClass('error');
    expect(await screen.findByRole('alert')).toHaveTextContent('Agent stream ended before a terminal event');
    await user.type(screen.getByPlaceholderText(/Ask about docs/i), 'Retry');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled());
    expect(invalidateQueries).not.toHaveBeenCalled();
  });

  it('keeps a missing-key draft, focuses accessible settings, and grows the composer with its content', async () => {
    server.use(
      http.get('http://localhost/api/v1/agent/providers', () => HttpResponse.json({
        providers: { deepseek: { name: 'DeepSeek', models: [{ id: 'deepseek-v4-flash', name: 'DeepSeek V4 Flash' }] } },
        limits: { max_attachment_files: 5 },
        serverKeyConfigured: false,
      })),
      http.post('http://localhost/api/v1/agent/validate-key', () => HttpResponse.json({
        type: 'https://markinote.local/problems/invalid-api-key',
        title: 'Invalid API key',
        detail: 'The API key was rejected.',
        status: 401,
      }, { status: 401 })),
    );
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);

    const composer = await screen.findByRole('textbox', { name: /Message the AI assistant/i });
    let composerScrollHeight = 96;
    Object.defineProperty(composer, 'scrollHeight', { configurable: true, get: () => composerScrollHeight });
    await user.type(composer, 'Keep this draft');
    await waitFor(() => expect(composer).toHaveStyle({ height: '96px', overflowY: 'hidden' }));
    const send = screen.getByRole('button', { name: 'Send' });
    expect(send).toBeEnabled();
    await user.click(send);

    const keyInput = await screen.findByLabelText('API key');
    expect(keyInput).toHaveFocus();
    expect(composer).toHaveValue('Keep this draft');
    expect(screen.getByRole('region', { name: 'AI settings' })).toBeInTheDocument();

    await user.type(keyInput, 'invalid-key');
    await user.click(screen.getByRole('button', { name: 'Validate connection' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The API key was rejected.');
    expect(keyInput).toHaveAttribute('aria-invalid', 'true');
    expect(keyInput.getAttribute('aria-describedby')).toContain('ai-api-key-status');
    await user.type(keyInput, 'x');
    expect(keyInput).not.toHaveAttribute('aria-invalid');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Close: AI settings' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' })).toHaveFocus());
    composerScrollHeight = 200;
    await user.type(composer, ' and continue');
    await waitFor(() => expect(composer).toHaveStyle({ height: '136px', overflowY: 'auto' }));
    expect(screen.queryByRole('region', { name: 'AI settings' })).not.toBeInTheDocument();
  });

  it('requires write-access opt-in and preserves it with the next draft while streaming', async () => {
    let releaseChat: () => void = () => undefined;
    const chatGate = new Promise<void>((resolve) => { releaseChat = resolve; });
    const requests: Array<Record<string, unknown>> = [];
    server.use(http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
      requests.push(await request.json() as Record<string, unknown>);
      await chatGate;
      return new HttpResponse(
        'event: token\ndata: {"schemaVersion":1,"runId":"guarded-run","sequence":1,"type":"token","data":{"content":"Finished"}}\n\nevent: done\ndata: {"schemaVersion":1,"runId":"guarded-run","sequence":2,"type":"done","data":{"conversation_id":"conv-guarded"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      );
    }));
    const user = userEvent.setup();
    renderApp(<ChatPanel open onClose={vi.fn()} contextFile="" language="en" onFilesChanged={vi.fn()} />);

    await user.click(await screen.findByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'AI settings' }));
    const writeAccess = screen.getByRole('checkbox', { name: /Allow this chat to modify documents/i });
    expect(writeAccess).not.toBeChecked();
    await user.click(writeAccess);
    expect(writeAccess).toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Close: AI settings' }));

    const composer = screen.getByRole('textbox', { name: /Message the AI assistant/i });
    await user.type(composer, 'First request');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByRole('button', { name: 'Stop' })).toBeEnabled();
    await user.type(composer, 'Next draft');
    fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter' });
    expect(composer).toHaveValue('Next draft');
    expect(requests).toHaveLength(1);
    expect(requests[0]).toMatchObject({ allow_write_tools: true });

    releaseChat();
    expect(await screen.findByText('Finished')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'AI settings' }));
    expect(screen.getByRole('checkbox', { name: /Allow this chat to modify documents/i })).toBeChecked();
    expect(composer).toHaveValue('Next draft');
  });

  it('preserves the active stream on collapse and aborts only after explicit Stop', async () => {
    let chatSignal: AbortSignal | undefined;
    let markStarted: () => void = () => undefined;
    let releaseRequest: () => void = () => undefined;
    const started = new Promise<void>((resolve) => { markStarted = resolve; });
    const requestGate = new Promise<void>((resolve) => { releaseRequest = resolve; });
    server.use(http.post('http://localhost/api/v1/agent/chat', async ({ request }) => {
      chatSignal = request.signal;
      markStarted();
      await requestGate;
      return new HttpResponse(
        'event: done\ndata: {"schemaVersion":1,"runId":"exit-run","sequence":1,"type":"done","data":{"conversation_id":"exit-conversation"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      );
    }));

    function ActiveHarness() {
      const [active, setActive] = useState(true);
      return <>
        <button type="button" onClick={() => setActive(false)}>Deactivate panel</button>
        <ChatPanel open active={active} onClose={() => setActive(false)} contextFile="" language="en" onFilesChanged={vi.fn()} />
      </>;
    }

    const user = userEvent.setup();
    renderApp(<ActiveHarness />);
    const composer = await screen.findByRole('textbox', { name: /Message the AI assistant/i });
    await user.type(composer, 'Keep the exit safe');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    await started;

    await user.click(screen.getByRole('button', { name: 'Deactivate panel' }));

    expect(chatSignal?.aborted).toBe(false);
    await user.click(screen.getByRole('button', { name: 'Stop' }));
    await waitFor(() => expect(chatSignal?.aborted).toBe(true));
    expect(screen.getByRole('complementary', { name: 'AI assistant' })).toBeInTheDocument();
    releaseRequest();
  });

  it('keeps provider keys only in page memory and clears them on pagehide', async () => {
    server.use(http.get('http://localhost/api/v1/agent/providers', () => HttpResponse.json({
      providers: {
        deepseek: { name: 'DeepSeek', models: [{ id: 'deepseek-v4-flash', name: 'DeepSeek V4 Flash' }] },
        openai: { name: 'OpenAI', models: [{ id: 'gpt-test', name: 'GPT Test' }] },
      },
      limits: { max_attachment_files: 5 },
      serverKeyConfigured: false,
    })));
    const logged: unknown[][] = [];
    vi.spyOn(console, 'log').mockImplementation((...values: unknown[]) => { logged.push(values); });
    vi.spyOn(console, 'warn').mockImplementation((...values: unknown[]) => { logged.push(values); });
    vi.spyOn(console, 'error').mockImplementation((...values: unknown[]) => { logged.push(values); });
    const user = userEvent.setup();

    function Harness() {
      const [open, setOpen] = useState(true);
      return <><button onClick={() => setOpen(true)}>Reopen</button><ChatPanel open={open} onClose={() => setOpen(false)} contextFile="" language="en" onFilesChanged={vi.fn()} /></>;
    }

    renderApp(<Harness />);
    await user.click(await screen.findByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'AI settings' }));
    const keyInput = screen.getByLabelText('API key');
    expect(keyInput).toHaveAttribute('autocomplete', 'off');
    expect(keyInput).toHaveAttribute('autocapitalize', 'none');
    expect(keyInput).toHaveAttribute('spellcheck', 'false');
    expect(keyInput).toHaveAttribute('name', 'markinote-ai-api-key');
    await user.type(keyInput, 'provider-secret');
    await user.selectOptions(screen.getByLabelText('Provider'), 'openai');
    expect(keyInput).toHaveValue('');
    await user.selectOptions(screen.getByLabelText('Provider'), 'deepseek');
    expect(keyInput).toHaveValue('provider-secret');
    await user.selectOptions(screen.getByLabelText('Provider'), 'openai');

    const persisted: unknown = JSON.parse(localStorage.getItem(UI_PREFERENCES_KEY) ?? '{}');
    expect(persisted).toMatchObject({ aiProvider: 'openai', aiModel: 'gpt-test' });
    await user.type(keyInput, 'page-secret');

    await user.click(screen.getByRole('button', { name: 'Close: AI settings' }));
    await user.click(screen.getByRole('button', { name: 'Collapse AI assistant' }));
    await user.click(screen.getByRole('button', { name: 'Reopen' }));
    await user.click(await screen.findByRole('button', { name: 'More AI actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'AI settings' }));
    expect(screen.getByLabelText('API key')).toHaveValue('page-secret');
    expect(screen.getByRole('checkbox', { name: /Allow this chat to modify documents/i })).not.toBeChecked();

    const persistedValues = Object.values(localStorage).join(' ');
    expect(persistedValues).not.toMatch(/provider-secret|page-secret/u);
    expect(window.location.href).not.toMatch(/provider-secret|page-secret/u);
    expect(JSON.stringify(logged)).not.toMatch(/provider-secret|page-secret/u);

    fireEvent(window, new Event('pagehide'));
    expect(screen.getByLabelText('API key')).toHaveValue('');
    await user.selectOptions(screen.getByLabelText('Provider'), 'deepseek');
    expect(screen.getByLabelText('API key')).toHaveValue('');

    await user.type(screen.getByLabelText('API key'), 'clearable-secret');
    await user.click(screen.getByRole('button', { name: 'Clear API key' }));
    expect(screen.getByLabelText('API key')).toHaveValue('');
  });
});
