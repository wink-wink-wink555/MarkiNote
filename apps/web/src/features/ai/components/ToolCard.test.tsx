import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from '@/test/mocks/server';
import { describe, expect, it, vi } from 'vitest';
import { renderApp } from '@/test/render';
import type { ToolEntry } from '../model/types';
import { ToolCard } from './ToolCard';
import i18n from '@/shared/i18n';

const baseEntry: ToolEntry = {
  kind: 'tool', id: 'tool-1', callId: 'call-1', name: 'write_file', args: { path: 'Guide.md' }, result: 'done', status: 'done', backupGroupId: 'group-1',
};

function approvalEntry(
  status: NonNullable<ToolEntry['approval']>['status'],
  reason: NonNullable<ToolEntry['approval']>['reason'] = 'unselected_resource',
): ToolEntry {
  return {
    ...baseEntry,
    approval: {
      id: 'approval-1',
      target: 'Archive/设计资料/Guide.md',
      reason,
      status,
    },
  };
}

describe('ToolCard', () => {
  it.each([
    ['en', 'Previously approved; the change has been rolled back.', 'The document version changed. Review the latest version.'],
    ['zh-CN', '曾获批准，修改现已撤销。', '文档版本已变化。请基于最新版重新审阅。'],
  ])('shows the current rollback or version-conflict result in %s', async (language, historicalApproval, versionConflict) => {
    await i18n.changeLanguage(language);
    const user = userEvent.setup();
    const onRollback = vi.fn(() => Promise.resolve(true));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    const approved = { ...approvalEntry('approved'), backupInfo: { type: 'write_file', path: 'Guide.md', operation_index: 0 } };
    const { rerender } = renderApp(<ToolCard entry={approved} onRollback={onRollback} onCheckApproval={vi.fn()} />);
    expect(screen.getByRole('region', { name: i18n.t('appliedChange') })).toBeVisible();
    await user.click(screen.getByRole('button', { expanded: false }));
    await user.click(screen.getByRole('button', { name: i18n.t('toolRollback') }));
    await waitFor(() => expect(screen.getByRole('region', { name: i18n.t('rolledBack') })).toBeVisible());
    expect(screen.getByText(historicalApproval)).toBeVisible();
    expect(screen.queryByText(i18n.t('approvalCommitted'))).toBeNull();
    rerender(<ToolCard key="reloaded" entry={{ ...approved, status: 'rolled-back' }} onRollback={onRollback} />);
    expect(screen.getByRole('region', { name: i18n.t('rolledBack') })).toBeVisible();
    expect(screen.queryByRole('button', { name: i18n.t('toolApprovalApprove') })).toBeNull();
    rerender(<ToolCard key="conflict" entry={{ ...baseEntry, status: 'waiting-input', code: 'document_version_conflict', result: '文档在审批期间已被用户编辑' }} onRollback={onRollback} />);
    expect(screen.getByText(versionConflict)).toBeVisible();
    expect(screen.queryByText('文档在审批期间已被用户编辑')).toBeNull();
    await user.click(screen.getByRole('button', { expanded: false }));
    await user.click(screen.getByText(i18n.t('originalReceipt')));
    expect(screen.getByText('文档在审批期间已被用户编辑')).toBeVisible();
  });
  it('loads every frozen diff page only when requested', async () => {
    const offsets: string[] = [];
    server.use(http.get('http://localhost/api/v1/agent/conversations/example/approvals/approval-1/preview', ({ request }) => {
      const offset = new URL(request.url).searchParams.get('offset')!;
      offsets.push(offset);
      return HttpResponse.json(offset === '0' ? { text: '开头', next_offset: 2, total: 4 } : { text: '末行', next_offset: null, total: 4 });
    }));
    const entry = approvalEntry('pending');
    Object.assign(entry.approval!, { preview: '开头\\n[…]', preview_length: 4, preview_truncated: true });
    const user = userEvent.setup();
    renderApp(<ToolCard entry={entry} conversationId="example" onRollback={vi.fn()} />);
    await user.click(screen.getByText('Review proposed changes', { selector: 'summary' }));
    expect(offsets).toHaveLength(0);
    await user.click(screen.getByRole('button', { name: 'Read full diff' }));
    await user.click(await screen.findByRole('button', { name: 'Load next part' }));
    expect(await screen.findByText('开头末行')).toBeVisible();
    expect(offsets).toEqual(['0', '2']);
    expect(screen.queryByRole('button', { name: 'Load next part' })).toBeNull();
  });

  it('only exposes rollback for a tool result with concrete backup metadata', async () => {
    const user = userEvent.setup();
    const onRollback = vi.fn(() => Promise.resolve(true));
    const { rerender } = renderApp(<ToolCard entry={baseEntry} onRollback={onRollback} />);
    await user.click(screen.getByRole('button', { expanded: false }));
    expect(screen.queryByRole('button', { name: /roll back operation/i })).not.toBeInTheDocument();

    rerender(<ToolCard key="missing-index" entry={{ ...baseEntry, backupInfo: { type: 'file', path: 'Guide.md' } }} onRollback={onRollback} />);
    await user.click(screen.getByRole('button', { expanded: false }));
    expect(screen.queryByRole('button', { name: /roll back operation/i })).not.toBeInTheDocument();

    rerender(<ToolCard key="with-backup" entry={{ ...baseEntry, backupInfo: { type: 'file', path: 'Guide.md', operation_index: 3 } }} onRollback={onRollback} />);
    await user.click(screen.getByRole('button', { expanded: false }));
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    await user.click(screen.getByRole('button', { name: /roll back operation/i }));
    expect(confirm).toHaveBeenCalledOnce();
    expect(onRollback).not.toHaveBeenCalled();
  });

  it('explains the one-time safety confirmation after external web content', () => {
    renderApp(
      <ToolCard
        entry={approvalEntry('pending', 'external_content')}
        onRollback={vi.fn(() => Promise.resolve(false))}
        onResolveApproval={vi.fn(() => Promise.resolve(true))}
      />,
    );

    const approval = screen.getByRole('region', { name: 'Confirm editing scope' });
    expect(approval).toHaveTextContent('The AI used external web content');
    expect(approval).toHaveTextContent('confirm this write operation');
    expect(approval).not.toHaveTextContent('outside the writable scope selected for this turn');
  });

  it('prevents duplicate rollback requests and permanently locks a successful rollback', async () => {
    let finishRollback: (success: boolean) => void = () => undefined;
    const onRollback = vi.fn(() => new Promise<boolean>((resolve) => { finishRollback = resolve; }));
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    const user = userEvent.setup();
    renderApp(<ToolCard entry={{ ...baseEntry, backupInfo: { type: 'file', path: 'Guide.md', operation_index: 3 } }} onRollback={onRollback} />);

    await user.click(screen.getByRole('button', { expanded: false }));
    const rollback = screen.getByRole('button', { name: /roll back operation/i });
    await user.click(rollback);
    expect(rollback).toBeDisabled();
    expect(rollback).toHaveAttribute('aria-busy', 'true');
    fireEvent.click(rollback);
    expect(onRollback).toHaveBeenCalledOnce();

    finishRollback(true);
    await waitFor(() => expect(screen.queryByRole('button', { name: /roll back operation/i })).not.toBeInTheDocument());
    expect(screen.getByText('Rolled back')).toBeInTheDocument();
    expect(screen.getByLabelText('Rolled back')).toBeInTheDocument();
  });

  it('shows the complete unselected target and resolves approval without duplicate requests', async () => {
    let finishApproval: (success: boolean) => void = () => undefined;
    const onResolveApproval = vi.fn(() => new Promise<boolean>((resolve) => {
      finishApproval = resolve;
    }));
    const user = userEvent.setup();
    const entry = approvalEntry('pending');
    renderApp(
      <ToolCard
        entry={entry}
        onRollback={vi.fn(() => Promise.resolve(false))}
        onResolveApproval={onResolveApproval}
      />,
    );

    const approval = screen.getByRole('region', { name: 'Confirm editing scope' });
    expect(approval).toHaveTextContent('outside the writable scope selected for this turn');
    expect(screen.getByText('Archive/设计资料/Guide.md')).toBeVisible();

    const allow = screen.getByRole('button', { name: 'Allow and edit' });
    await user.click(allow);
    expect(approval).toHaveAttribute('aria-busy', 'true');
    expect(allow).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Deny' })).toBeDisabled();
    fireEvent.click(allow);
    expect(onResolveApproval).toHaveBeenCalledOnce();
    expect(onResolveApproval).toHaveBeenCalledWith(entry, 'approve');

    finishApproval(true);
    await waitFor(() => expect(screen.getByText('The AI is allowed to edit this file')).toBeVisible());
    expect(screen.queryByRole('button', { name: 'Allow and edit' })).not.toBeInTheDocument();
  });

  it('shows a final denied state after the user refuses access', async () => {
    const onResolveApproval = vi.fn(() => Promise.resolve(true));
    const user = userEvent.setup();
    const entry = approvalEntry('pending');
    renderApp(
      <ToolCard
        entry={entry}
        onRollback={vi.fn(() => Promise.resolve(false))}
        onResolveApproval={onResolveApproval}
      />,
    );

    await user.click(screen.getByRole('button', { name: 'Deny' }));
    await waitFor(() => expect(screen.getByText('Denied; the AI did not edit this file')).toBeVisible());
    expect(onResolveApproval).toHaveBeenCalledWith(entry, 'deny');
    expect(screen.queryByRole('button', { name: 'Deny' })).not.toBeInTheDocument();
  });

  it('keeps the approval actions available when submission fails', async () => {
    const onResolveApproval = vi.fn(() => Promise.resolve(false));
    const user = userEvent.setup();
    renderApp(
      <ToolCard
        entry={approvalEntry('failed')}
        onRollback={vi.fn(() => Promise.resolve(false))}
        onResolveApproval={onResolveApproval}
      />,
    );

    expect(screen.getByRole('alert')).toHaveTextContent('Your decision could not be submitted');
    const allow = screen.getByRole('button', { name: 'Allow and edit' });
    await user.click(allow);
    await waitFor(() => expect(screen.getByRole('alert')).toBeVisible());
    expect(screen.getByRole('button', { name: 'Allow and edit' })).toBeEnabled();
  });
});
