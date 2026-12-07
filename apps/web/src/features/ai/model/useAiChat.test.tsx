import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { renderApp } from '@/test/render';
import { server } from '@/test/mocks/server';
import type { MessageEntry } from './types';
import { useAiChat } from './useAiChat';
import { updateUiPreferences } from '@/shared/lib/preferences';

function Harness({ onFilesChanged }: { onFilesChanged: (source: 'ai' | 'rollback') => void }) {
  const chat = useAiChat({
    contextFile: '',
    language: 'en',
    serverKeyConfigured: true,
    onFilesChanged,
  });
  const firstUser = chat.entries.find((entry): entry is MessageEntry => (
    entry.kind === 'message' && entry.role === 'user'
  ));
  const lastUser = chat.entries.filter((entry): entry is MessageEntry => entry.kind === 'message' && entry.role === 'user' && entry.messageKind !== 'approval_decision').at(-1);
  const pending = chat.entries.find(entry => entry.kind === 'tool' && entry.approval?.status === 'pending');
  return <>
    <button onClick={() => chat.setAllowWriteTools(true)}>Authorize writes</button>
    <button onClick={() => chat.setAllowWriteTools(false)}>Disable writes</button>
    <button onClick={chat.newChat}>New chat</button>
    <button onClick={() => void chat.loadConversation('conversation-failed')}>Load</button>
    <button onClick={() => void chat.loadConversation('conversation-other')}>Load other</button>
    <button disabled={!firstUser} onClick={() => { if (firstUser) void chat.truncate(firstUser, true); }}>Edit first</button>
    <button disabled={chat.streaming} onClick={() => void chat.send('New message')}>Send message</button>
    <button disabled={!pending || chat.streaming} onClick={() => { if (pending?.kind === 'tool') void chat.resolveApproval(pending, 'approve'); }}>Approve proposal</button>
    <button disabled={!lastUser || chat.streaming} onClick={() => { if (lastUser) void chat.truncate(lastUser, true); }}>Edit last</button>
    <output data-testid="write-authorization">{chat.allowWriteTools ? 'authorized' : 'not authorized'}</output>
    <output data-testid="rollback-pending">{chat.rollbackPending ? 'pending' : 'idle'}</output>
    <output data-testid="entries">{chat.entries.map((entry) => entry.kind === 'message' ? entry.content : entry.name).join('|')}</output>
    <output data-testid="receipts">{chat.entries.filter((entry) => entry.kind === 'tool').map((entry) => `${entry.approval?.id ?? ''}:${entry.approval?.status ?? ''}:${entry.backupInfo?.operation_index ?? ''}`).join('|')}</output>
    <output data-testid="scope">{lastUser?.scope?.intent ?? ''}:{lastUser?.scope?.write_policy ?? ''}</output>
  </>;
}

describe('useAiChat truncation commit boundary', () => {
  it('coalesces a persisted proposal and its later decision receipt into one card', async () => {
    const args = { path: 'Other.md', content: 'reviewed' };
    const approval = { id: 'approval-1', target: 'Other.md', reason: 'unselected_resource', status: 'approved' };
    const messages = [
      { role: 'user', content: 'Make a change' },
      { role: 'assistant', content: '', tool_calls: [{ id: 'call-proposal', type: 'function', function: { name: 'write_file', arguments: JSON.stringify(args) } }] },
      { role: 'tool', content: 'Approved', tool_call_id: 'call-proposal', tool_meta: { call_id: 'call-proposal', name: 'write_file', args, approval, status: 'succeeded' } },
      { role: 'assistant', content: '', tool_calls: [{ id: 'call-commit', type: 'function', function: { name: 'write_file', arguments: JSON.stringify(args) } }] },
      { role: 'tool', content: 'Committed', tool_call_id: 'call-commit', tool_meta: { call_id: 'call-commit', name: 'write_file', args, approval, resolved_approval_id: 'approval-1', status: 'succeeded', backup_group_id: 'group-1', backup_info: { type: 'write_file', path: 'Other.md', operation_index: 2 } } },
    ];
    server.use(http.get('http://localhost/api/v1/conversations/conversation-failed', () => HttpResponse.json({ conversation: { id: 'conversation-failed', title: 'Approval history', messages } })));
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Load' }));
    await waitFor(() => expect(screen.getByTestId('receipts')).toHaveTextContent(/^approval-1:approved:2$/));
  });

  it.each([false, true])('uses server identity and revision even after a streamed approval; stale conflict %s', async (stale) => {
    const args = { path: 'Other.md', content: 'reviewed' };
    const proposal = { id: 'p-1', target: 'Other.md', reason: 'unselected_resource', status: 'pending' };
    const pending = { call_id: 'call-1', name: 'write_file', args, approval: proposal, status: 'waiting_approval', result: 'Proposed' };
    const committed = { ...pending, approval: { ...proposal, status: 'approved' }, resolved_approval_id: proposal.id, status: 'succeeded', result: 'Committed', backup_group_id: 'group-1', backup_info: { type: 'write_file', path: 'Other.md', operation_index: 0 } };
    const userScope = { write_enabled: false, intent: 'review', requested_intent: 'auto', write_policy: 'review_only', run_id: 'run-first', editable_files: [], writable_directories: [], targets: ['Other.md'], fresh_context: false };
    const decisionScope = { ...userScope, write_policy: 'approval_decision', approval_decision: 'approve', approval_id: proposal.id };
    const bodyCases: unknown[] = [];
    let sends = 0;
    let truncated = false;
    const firstMessage = { role: 'user', message_id: 'first', message_kind: 'message', content: 'New message', scope: userScope };
    const decisionMessage = { role: 'user', message_id: 'decision', message_kind: 'approval_decision', content: 'Approved', scope: decisionScope };
    server.use(
      http.post('http://localhost/api/v1/agent/chat', () => {
        sends++;
        const first = sends === 1;
        const approval = sends === 2;
        const accepted = { message_id: first ? 'first' : approval ? 'decision' : 'last', message_kind: approval ? 'approval_decision' : 'message', scope: approval ? decisionScope : userScope };
        const historyEvent = { type: 'conversation_id', data: { id: 'stable', ...accepted, revision: sends * 2 - 1 } };
        const events = [
          historyEvent,
          ...(first ? [{ type: 'tool_call', data: { call_id: pending.call_id, name: pending.name, args } }, { type: 'tool_result', data: pending }]
            : approval ? [{ type: 'tool_result', data: committed }] : [{ type: 'token', data: { content: 'Latest answer' } }]),
          { type: 'done', data: { conversation_id: 'stable', ...accepted, revision: sends * 2, state: first ? 'waiting_approval' : 'completed' } },
        ];
        return new HttpResponse(events.map((event, index) => `event: ${event.type}\ndata: ${JSON.stringify({ schemaVersion: 1, runId: `run-${sends}`, sequence: index + 1, ...event })}\n\n`).join(''), { headers: { 'Content-Type': 'text/event-stream' } });
      }),
      http.get('http://localhost/api/v1/conversations/stable/tasks', () => HttpResponse.json([])),
      http.post('http://localhost/api/v1/conversations/stable/truncate', async ({ request }) => {
        bodyCases.push(await request.json());
        if (stale) return HttpResponse.json({
          title: 'Conversation changed', detail: 'Conversation changed', code: 'conversation_revision_conflict', status: 409,
        }, { status: 409 });
        truncated = true;
        return HttpResponse.json({ success: true, committed: true, revision: 7, message: 'Truncated', rollback_results: [] });
      }),
      http.get('http://localhost/api/v1/conversations/stable', () => HttpResponse.json({
        conversation: {
          id: 'stable', revision: 7, title: 'Server record', messages: [firstMessage, decisionMessage,
            ...(!truncated ? [{ ...firstMessage, message_id: 'last' }, { role: 'assistant', content: 'Latest answer' }] : [])],
        },
      })),
    );
    const user = userEvent.setup();
    updateUiPreferences({ aiProvider: 'deepseek', aiModel: 'deepseek-v4-flash' });
    renderApp(<Harness onFilesChanged={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Approve proposal' })).toBeEnabled());
    // A receipt may be visible before the response terminal is processed.
    await waitFor(() => expect(screen.getByTestId('receipts')).toHaveTextContent('p-1:pending:'));
    await user.click(screen.getByRole('button', { name: 'Approve proposal' }));
    await waitFor(() => expect(screen.getByTestId('receipts')).toHaveTextContent('p-1:approved:0'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send message' })).toBeEnabled());
    await user.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(screen.getByTestId('entries')).toHaveTextContent('Latest answer'));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Edit last' })).toBeEnabled());
    await user.click(screen.getByRole('button', { name: 'Edit last' }));
    await waitFor(() => expect(bodyCases).toHaveLength(1));
    expect(bodyCases[0]).toEqual({ message_id: 'last', expected_revision: 6, include_user_message: true });
    await waitFor(() => expect(screen.getByTestId('entries')).toHaveTextContent('Approved'));
    if (stale) expect(screen.getByTestId('entries')).toHaveTextContent('Latest answer');
    else await waitFor(() => expect(screen.getByTestId('entries')).not.toHaveTextContent('Latest answer'));
  });

  it('hydrates authoritative scope from history when the stream omits a large scope', async () => {
    const scope = { write_enabled: true, intent: 'ask', requested_intent: 'auto', write_policy: 'read_only', fresh_context: false,
      run_id: 'large-scope', targets: [], editable_files: [], writable_directories: [] };
    const data = { message_id: 'message-large', message_kind: 'message', revision: 2 };
    const history = vi.fn(() => HttpResponse.json({ conversation: {
      id: 'large', title: 'Large scope', revision: 2, tasks: [],
      messages: [{ ...data, role: 'user', content: 'New message', scope }],
    } }));
    server.use(
      http.post('http://localhost/api/v1/agent/chat', () => new HttpResponse([
        { type: 'conversation_id', data: { id: 'large', ...data } },
        { type: 'done', data: { conversation_id: 'large', ...data } },
      ].map((event, i) => `event: ${event.type}\ndata: ${JSON.stringify({ schemaVersion: 1, runId: 'large-scope', sequence: i + 1, ...event })}\n\n`).join(''), { headers: { 'Content-Type': 'text/event-stream' } })),
      http.get('http://localhost/api/v1/conversations/large', history),
    );
    updateUiPreferences({ aiProvider: 'deepseek', aiModel: 'deepseek-v4-flash' });
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Send message' }));
    await waitFor(() => expect(screen.getByTestId('scope')).toHaveTextContent('ask:read_only'));
    expect(history).toHaveBeenCalledOnce();
  });
  it('keeps the current UI and reports the Problem when rollback was not committed', async () => {
    server.use(
      http.get('http://localhost/api/v1/conversations/conversation-failed', () => HttpResponse.json({
        conversation: {
          id: 'conversation-failed',
          title: 'Failure-safe conversation',
          messages: [
            { role: 'user', content: 'first user\n\n[Attachments: Guide.md]', attachments: ['Guide.md'] },
            { role: 'assistant', content: 'first answer' },
            { role: 'user', content: 'second user' },
            { role: 'assistant', content: 'second answer' },
          ],
        },
      })),
      http.post(
        'http://localhost/api/v1/conversations/conversation-failed/truncate',
        () => HttpResponse.json({
          type: 'https://markinote.local/problems/conversation-truncate-not-committed',
          title: 'Conversation rollback was not committed',
          status: 409,
          code: 'conversation_truncate_not_committed',
          detail: 'Rollback was stopped because a related document changed after the AI operation.',
          requestId: 'req-truncate-failed',
          rollbackResults: [{
            group_id: 'group',
            success: false,
            message: 'rollback refused: a document changed after the AI operation',
          }],
        }, { status: 409 }),
      ),
    );
    const onFilesChanged = vi.fn();
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={onFilesChanged} />);

    await user.click(screen.getByRole('button', { name: 'Load' }));
    const before = 'first user|first answer|second user|second answer';
    expect(await screen.findByTestId('entries')).toHaveTextContent(before);
    await user.click(screen.getByRole('button', { name: 'Edit first' }));

    expect(await screen.findByText(/newer edits, conversation, and documents were left unchanged/i)).toBeInTheDocument();
    expect(screen.queryByText(/req-truncate-failed/)).not.toBeInTheDocument();
    expect(screen.getByTestId('entries')).toHaveTextContent(before);
    expect(onFilesChanged).not.toHaveBeenCalled();
  });

  it('explains an unavailable old backup without exposing the raw request id', async () => {
    server.use(
      http.get('http://localhost/api/v1/conversations/conversation-failed', () => HttpResponse.json({
        conversation: {
          id: 'conversation-failed',
          title: 'Old conversation',
          messages: [{ role: 'user', content: 'first user' }, { role: 'assistant', content: 'answer' }],
        },
      })),
      http.post(
        'http://localhost/api/v1/conversations/conversation-failed/truncate',
        () => HttpResponse.json({
          type: 'https://markinote.local/problems/conversation-truncate-not-committed',
          title: 'Conversation rollback was not committed',
          status: 409,
          code: 'conversation_truncate_not_committed',
          detail: 'Rollback could not be completed safely.',
          requestId: 'req-old-backup',
          rollbackResults: [{ group_id: 'expired', success: false, message: '备份不存在' }],
        }, { status: 409 }),
      ),
    );
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={vi.fn()} />);

    await user.click(screen.getByRole('button', { name: 'Load' }));
    await user.click(await screen.findByRole('button', { name: 'Edit first' }));

    expect(await screen.findByText(/required backup is unavailable/i)).toBeInTheDocument();
    expect(screen.queryByText(/req-old-backup/)).not.toBeInTheDocument();
    expect(screen.getByTestId('entries')).toHaveTextContent('first user|answer');
  });

  it('defaults each new or loaded chat to read-only without carrying write authorization across chats', async () => {
    server.use(http.get('http://localhost/api/v1/conversations/conversation-failed', () => HttpResponse.json({
      conversation: {
        id: 'conversation-failed',
        title: 'Loaded conversation',
        messages: [{ role: 'user', content: 'loaded user' }],
      },
    })));
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={vi.fn()} />);

    expect(screen.getByTestId('write-authorization')).toHaveTextContent(/^not authorized$/);
    await user.click(screen.getByRole('button', { name: 'Authorize writes' }));
    expect(screen.getByTestId('write-authorization')).toHaveTextContent(/^authorized$/);
    await user.click(screen.getByRole('button', { name: 'New chat' }));
    expect(screen.getByTestId('write-authorization')).toHaveTextContent(/^not authorized$/);

    await user.click(screen.getByRole('button', { name: 'Authorize writes' }));
    await user.click(screen.getByRole('button', { name: 'Load' }));
    expect(await screen.findByTestId('entries')).toHaveTextContent('loaded user');
    expect(screen.getByTestId('write-authorization')).toHaveTextContent(/^not authorized$/);
  });

  it('does not let a late rollback response replace a newly loaded conversation', async () => {
    let releaseRollback: () => void = () => undefined;
    let markRollbackStarted: () => void = () => undefined;
    const rollbackStarted = new Promise<void>((resolve) => { markRollbackStarted = resolve; });
    const rollbackGate = new Promise<void>((resolve) => { releaseRollback = resolve; });
    server.use(
      http.get('http://localhost/api/v1/conversations/conversation-failed', () => HttpResponse.json({
        conversation: {
          id: 'conversation-failed',
          title: 'First conversation',
          messages: [{ role: 'user', content: 'first user' }, { role: 'assistant', content: 'first answer' }],
        },
      })),
      http.get('http://localhost/api/v1/conversations/conversation-other', () => HttpResponse.json({
        conversation: {
          id: 'conversation-other',
          title: 'Other conversation',
          messages: [{ role: 'user', content: 'other user' }, { role: 'assistant', content: 'other answer' }],
        },
      })),
      http.post('http://localhost/api/v1/conversations/conversation-failed/truncate', async () => {
        markRollbackStarted();
        await rollbackGate;
        return HttpResponse.json({
          success: true,
          committed: true,
          message: 'Conversation truncated',
          rollback_results: [],
        });
      }),
    );
    const onFilesChanged = vi.fn();
    const user = userEvent.setup();
    renderApp(<Harness onFilesChanged={onFilesChanged} />);

    await user.click(screen.getByRole('button', { name: 'Load' }));
    expect(await screen.findByTestId('entries')).toHaveTextContent('first user|first answer');
    await user.click(screen.getByRole('button', { name: 'Edit first' }));
    await rollbackStarted;
    expect(screen.getByTestId('rollback-pending')).toHaveTextContent('pending');

    await user.click(screen.getByRole('button', { name: 'Load other' }));
    expect(await screen.findByTestId('entries')).toHaveTextContent('other user|other answer');

    releaseRollback();
    await waitFor(() => expect(screen.getByTestId('rollback-pending')).toHaveTextContent('idle'));
    expect(screen.getByTestId('entries')).toHaveTextContent('other user|other answer');
    expect(onFilesChanged).toHaveBeenCalledWith('rollback');
  });
});
