import { CheckCircle2, RotateCcw, ShieldAlert, XCircle } from 'lucide-react';
import { memo, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useInfiniteQuery } from '@tanstack/react-query';
import { aiApi } from '../api/aiApi';
import type { ToolEntry } from '../model/types';

export type ToolApprovalDecision = 'approve' | 'deny';

type ApprovalStatus = NonNullable<ToolEntry['approval']>['status'];

interface Props {
  entry: ToolEntry;
  conversationId?: string;
  disabled: boolean;
  rolledBack?: boolean;
  onResolve?: (entry: ToolEntry, decision: ToolApprovalDecision) => Promise<boolean>;
  onCheck?: (entry: ToolEntry) => Promise<boolean>;
}

interface LocalStatus {
  approvalId: string;
  baseStatus: ApprovalStatus;
  status: ApprovalStatus;
}

function FullPreview({ conversationId, approvalId }: { conversationId: string; approvalId: string }) {
  const { t } = useTranslation();
  const [opened, setOpened] = useState(false);
  const pages = useInfiniteQuery({
    queryKey: ['approval-preview', conversationId, approvalId],
    initialPageParam: 0,
    queryFn: ({ pageParam }) => aiApi.reviewPage(conversationId, approvalId, pageParam),
    getNextPageParam: (page) => page.next_offset ?? undefined,
    enabled: opened,
    staleTime: Infinity,
    retry: false,
  });
  if (!opened) return <button type="button" className="button button-small" onClick={() => setOpened(true)}>{t('reviewFull')}</button>;
  const text = pages.data?.pages.map(page => page.text).join('') ?? '';
  return <div className="full-diff">
    {pages.data && <><small>{t('reviewProgress', { shown: Array.from(text).length, total: pages.data.pages[0]?.total })}</small>
      <pre tabIndex={0} aria-label={t('reviewFull')}>{text}</pre></>}
    {pages.isFetching && <span role="status">{t('loading')}</span>}
    {pages.isError && <button className="button button-small" onClick={() => void (pages.isFetchNextPageError ? pages.fetchNextPage() : pages.refetch())}>{t('retry')}</button>}
    {pages.hasNextPage && !pages.isError && <button className="button button-small" disabled={pages.isFetching} onClick={() => void pages.fetchNextPage()}>{t('reviewMore')}</button>}
  </div>;
}

export const ToolApprovalPanel = memo(function ToolApprovalPanel({
  entry,
  conversationId,
  disabled,
  rolledBack = entry.status === 'rolled-back',
  onResolve,
  onCheck,
}: Props) {
  const { t } = useTranslation();
  const headingId = useId();
  const submitting = useRef(false);
  const [localStatus, setLocalStatus] = useState<LocalStatus | null>(null);
  const approval = entry.approval;

  if (!approval) return null;

  const localStatusApplies = localStatus?.approvalId === approval.id
    && localStatus.baseStatus === approval.status;
  const status = localStatusApplies ? localStatus.status : approval.status;
  const awaitingDecision = !rolledBack && (status === 'pending' || (!onCheck && status === 'failed'));
  const isSubmitting = !rolledBack && status === 'submitting';
  const controlsDisabled = rolledBack || disabled || !onResolve || isSubmitting;
  const reason = approval.requested_review ? t('requestedReview') : approval.reason === 'external_content'
    ? t('toolApprovalExternalContentReason')
    : approval.reason === 'batch_review' ? t('approvalBatchReview') : t('toolApprovalUnselectedReason');

  const statusTitles: Record<ApprovalStatus, string> = {
    pending: 'toolApprovalNeeded', submitting: 'toolApprovalSubmitting', checking: 'approvalChecking',
    processing: 'approvalChecking', approved: 'appliedChange', denied: 'executionStatus.denied',
    failed: 'toolApprovalFailed', expired: 'approvalExpired', recovery_required: 'approvalRecoveryRequired',
  };
  const resolve = async (decision: ToolApprovalDecision) => {
    if (submitting.current || controlsDisabled || !onResolve) return;
    submitting.current = true;
    setLocalStatus({
      approvalId: approval.id,
      baseStatus: approval.status,
      status: 'submitting',
    });
    try {
      const succeeded = await onResolve(entry, decision);
      if (onCheck) setLocalStatus(null);
      else setLocalStatus({
        approvalId: approval.id,
        baseStatus: approval.status,
        status: succeeded ? (decision === 'approve' ? 'approved' : 'denied') : 'failed',
      });
    } catch {
      if (onCheck) setLocalStatus(null);
      else setLocalStatus({
        approvalId: approval.id,
        baseStatus: approval.status,
        status: 'failed',
      });
    } finally {
      submitting.current = false;
    }
  };

  return (
    <section
      id={`proposal-${approval.id}`}
      tabIndex={-1}
      className={`tool-approval-panel approval-${rolledBack ? 'rolled-back' : status}`}
      aria-labelledby={headingId}
      aria-busy={isSubmitting || undefined}
    >
      <div className="tool-approval-heading">
        <span className="tool-approval-heading-icon" aria-hidden="true">
          {rolledBack ? <RotateCcw size={17} /> : <ShieldAlert size={17} />}
        </span>
        <div>
          <strong id={headingId}>{t(rolledBack ? 'rolledBack' : awaitingDecision ? 'toolApprovalNeeded' : statusTitles[status])}</strong>
          {awaitingDecision && <p>{reason}</p>}
        </div>
      </div>

      <div className="tool-approval-target">
        <span>{t('toolApprovalTarget')}</span>
        <code dir="auto" title={approval.target}>{approval.target}</code>
      </div>
      {approval.source && approval.source !== approval.target && <div className="tool-approval-target"><span>{t('approvalSource')}</span><code dir="auto">{approval.source}</code></div>}
      {approval.destination && <div className="tool-approval-target"><span>{t('approvalDestination')}</span><code dir="auto">{approval.destination}</code></div>}
      {approval.expires_at && awaitingDecision && <small>{t('approvalExpiresAt', { time: new Date(approval.expires_at).toLocaleString() })}</small>}
      {approval.preview && <details><summary>{t('approvalPreview')}</summary><pre tabIndex={0} aria-label={t('approvalPreview')}>{approval.preview}</pre>
        {conversationId && (approval.preview_truncated ?? (approval.preview_length != null && approval.preview_length > Array.from(approval.preview).length)) &&
          <FullPreview key={approval.id} conversationId={conversationId} approvalId={approval.id} />}
      </details>}

      {!rolledBack && status === 'failed' && (
        <p className="tool-approval-feedback is-error" role="alert">
          {t(onCheck ? 'approvalExecutionFailed' : 'toolApprovalFailed')}
        </p>
      )}
      {!rolledBack && (status === 'checking' || status === 'processing') && <div className="tool-approval-feedback" role="status"><span>{t('approvalChecking')}</span><button type="button" className="button" disabled={disabled} onClick={() => void onCheck?.(entry)}>{t('approvalCheckStatus')}</button></div>}
      
      

      {(awaitingDecision || isSubmitting) && (
        <div className="tool-approval-actions">
          <button
            type="button"
            className="button tool-approval-deny"
            disabled={controlsDisabled}
            onClick={() => void resolve('deny')}
          >
            {t('toolApprovalDeny')}
          </button>
          <button
            type="button"
            className="button button-primary tool-approval-approve"
            disabled={controlsDisabled}
            onClick={() => void resolve('approve')}
          >
            {t('toolApprovalApprove')}
          </button>
        </div>
      )}

      {isSubmitting && (
        <div className="tool-approval-feedback" role="status">
          <span className="spinner" aria-hidden="true" />
          {t('toolApprovalSubmitting')}
        </div>
      )}

      {rolledBack && status === 'approved' && <small>{t('rollbackApprovedHistory')}</small>}
      {!rolledBack && status === 'approved' && (
        <div className="tool-approval-feedback is-approved" role="status">
          <CheckCircle2 size={16} aria-hidden="true" />
          {t(onCheck ? 'approvalCommitted' : 'toolApprovalApproved')}
        </div>
      )}

      {!rolledBack && status === 'denied' && (
        <div className="tool-approval-feedback is-denied" role="status">
          <XCircle size={16} aria-hidden="true" />
          {t('toolApprovalDenied')}
        </div>
      )}
    </section>
  );
});
