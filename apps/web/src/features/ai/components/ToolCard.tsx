import { Check, ChevronDown, RotateCcw, ShieldAlert, Wrench, X } from 'lucide-react';
import { memo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { ToolEntry } from '../model/types';
import { ToolApprovalPanel, type ToolApprovalDecision } from './ToolApprovalPanel';

function description(entry: ToolEntry, label: string): string {
  const path = typeof entry.args.path === 'string' ? entry.args.path : '';
  const query = typeof entry.args.query === 'string' ? entry.args.query : '';
  const source = typeof entry.args.source === 'string' ? entry.args.source : '';
  const target = typeof entry.args.target === 'string' ? entry.args.target : '';
  const details = path || query || [source, target].filter(Boolean).join(' → ');
  return `${label}${details ? ` · ${details}` : ''}`;
}

const MUTATING_TOOLS = new Set(['write_file', 'edit_file', 'create_file', 'create_folder', 'delete_item', 'move_item']);

interface Props {
  entry: ToolEntry;
  conversationId?: string;
  onRollback: (entry: ToolEntry) => Promise<boolean>;
  rollbackDisabled?: boolean;
  onResolveApproval?: (entry: ToolEntry, decision: ToolApprovalDecision) => Promise<boolean>;
  onCheckApproval?: (entry: ToolEntry) => Promise<boolean>;
  onClarify?: (code?: string | null) => void;
  approvalDisabled?: boolean;
}

export const ToolCard = memo(function ToolCard({
  entry,
  conversationId,
  onRollback,
  rollbackDisabled = false,
  onResolveApproval,
  onCheckApproval,
  onClarify,
  approvalDisabled = false,
}: Props) {
  const { t } = useTranslation();
  const label = description(entry, t(`tool_${entry.name}`, { defaultValue: entry.name.replaceAll('_', ' ') }));
  const [expanded, setExpanded] = useState(false);
  const [rollingBack, setRollingBack] = useState(false);
  const [rollbackSucceeded, setRollbackSucceeded] = useState(false);
  const rollbackPending = useRef(false);
  const rolledBack = entry.status === 'rolled-back' || rollbackSucceeded;
  const approvalStatus = entry.approval?.status;
  const approvalNeedsDecision = approvalStatus === 'pending' || approvalStatus === 'checking';
  const isBusy = entry.status === 'running' || rollingBack || approvalStatus === 'submitting';
  const operationIndex = entry.backupInfo?.operation_index;
  const hasAtomicRollback = Boolean(entry.backupGroupId)
    && typeof operationIndex === 'number'
    && Number.isSafeInteger(operationIndex)
    && operationIndex >= 0;
  const status = rolledBack
    ? 'rolled-back'
    : approvalStatus ? `approval-${approvalStatus}` : entry.status;
  const statusLabel = rollingBack
    ? t('toolRunning')
    : rolledBack
      ? t('rolledBack')
      : entry.code === 'no_change_required' ? t('noChange')
      : approvalStatus === 'pending'
        ? t('toolApprovalNeeded')
        : approvalStatus === 'submitting'
          ? t('toolApprovalSubmitting')
          : approvalStatus === 'approved'
            ? t(onCheckApproval ? 'approvalCommitted' : 'toolApprovalApproved')
            : approvalStatus === 'denied'
              ? t('toolApprovalDenied')
              : approvalStatus === 'failed'
                ? t('toolApprovalFailed')
                : approvalStatus === 'checking' || approvalStatus === 'processing' ? t('approvalChecking')
                  : approvalStatus === 'expired' ? t('approvalExpired')
                    : entry.status === 'running' ? t('toolRunning')
                      : entry.status === 'done' ? t('toolDone') : t(`executionStatus.${entry.status}`);
  const resultLabel = entry.code && !rolledBack
    ? t(`toolOutcome.${entry.code}`, { defaultValue: statusLabel })
    : statusLabel;
  const summarizeReceipt = MUTATING_TOOLS.has(entry.name) || entry.status !== 'done';

  const handleRollback = async () => {
    if (rollbackPending.current || rollbackDisabled || rolledBack) return;
    if (!window.confirm(`${t('toolRollback')}?\n\n${label}`)) return;
    rollbackPending.current = true;
    setRollingBack(true);
    try {
      setRollbackSucceeded(await onRollback(entry));
    } catch {
      setRollbackSucceeded(false);
    } finally {
      rollbackPending.current = false;
      setRollingBack(false);
    }
  };

  return (
    <div className={`tool-card status-${status}`}>
      <button
        type="button"
        className="tool-card-header"
        onClick={() => setExpanded((value) => !value)}
        aria-expanded={expanded}
      >
        <span className="tool-status" role="status" aria-label={statusLabel}>
          {isBusy
            ? <span className="spinner" aria-hidden="true" />
            : rolledBack
              ? <RotateCcw size={14} aria-hidden="true" />
              : approvalStatus === 'denied'
                ? <X size={14} aria-hidden="true" />
                : approvalNeedsDecision || entry.status === 'waiting-input' || entry.status === 'waiting-approval' || entry.status === 'recovery-required'
                  ? <ShieldAlert size={14} aria-hidden="true" />
                  : entry.status === 'done' ? <Check size={14} aria-hidden="true" /> : <X size={14} aria-hidden="true" />}
        </span>
        <Wrench size={14} aria-hidden="true" />
        <span>{label}</span>
        <ChevronDown className={expanded ? 'expanded' : ''} size={15} aria-hidden="true" />
      </button>

      {entry.approval && (
        <ToolApprovalPanel
          entry={entry}
          conversationId={conversationId}
          disabled={approvalDisabled}
          rolledBack={rolledBack}
          onResolve={onResolveApproval}
          onCheck={onCheckApproval}
        />
      )}
      {entry.status === 'waiting-input' && !rolledBack && <div className="tool-approval-panel" role="status"><p>{resultLabel}</p>{(entry.code === 'write_permission_required' || entry.code === 'resource_selection_required' || entry.code === 'mutation_baseline_required') && <button type="button" className="button" disabled={approvalDisabled} onClick={() => onClarify?.(entry.code)}>{t(entry.code === 'write_permission_required' ? 'aiSettings' : 'attach')}</button>}</div>}
      {(entry.status === 'failed' || entry.status === 'recovery-required') && !entry.approval && <div className="tool-approval-panel" role="alert"><strong>{statusLabel}</strong>{resultLabel !== statusLabel && <p>{resultLabel}</p>}</div>}

      {expanded && (
        <div className="tool-card-body">
          <div className="tool-arguments">
            <strong>{t('toolArguments')}</strong>
            <pre>{JSON.stringify(entry.args, null, 2)}</pre>
          </div>
          {entry.result && (
            <div>
              <strong>{t('toolResult')}</strong>
              {summarizeReceipt ? <>
                {entry.approval || rolledBack ? null : <p>{resultLabel}</p>}
                <details><summary>{t('originalReceipt')}</summary><pre>{entry.result}</pre></details>
              </> : <pre>{entry.result}</pre>}
            </div>
          )}
          {hasAtomicRollback && entry.status === 'done' && !rolledBack && (
            <button
              type="button"
              className="button button-small button-rollback"
              disabled={rollingBack || rollbackDisabled}
              aria-busy={rollingBack || rollbackDisabled || undefined}
              onClick={() => void handleRollback()}
            >
              {rollingBack
                ? <span className="spinner" aria-hidden="true" />
                : <RotateCcw size={13} aria-hidden="true" />}
              {t('toolRollback')}
            </button>
          )}
          {rolledBack && !entry.approval && <span className="rolled-back-label">{t('rolledBack')}</span>}
        </div>
      )}
    </div>
  );
});
