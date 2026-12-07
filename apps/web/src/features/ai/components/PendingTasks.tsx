import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { PendingTask } from '@/shared/api';
import { AttachmentPicker } from './AttachmentPicker';

interface Props {
  tasks: PendingTask[];
  reload: () => Promise<boolean>;
  disabled: boolean;
  writeEnabled: boolean;
  onAct: (task: PendingTask, action: 'resume' | 'cancel', target?: string) => void;
}

async function jumpToProposal(id: string, reload: () => Promise<boolean>) {
  if (!document.getElementById(`proposal-${id}`)) {
    if (!await reload()) return;
    await new Promise<void>(resolve => requestAnimationFrame(() => resolve()));
  }
  const card = document.getElementById(`proposal-${id}`);
  card?.scrollIntoView({ block: 'nearest' });
  card?.focus({ preventScroll: true });
}

export function PendingTasks({ tasks, disabled, writeEnabled, onAct, reload }: Props) {
  const { t } = useTranslation();
  const [selecting, setSelecting] = useState<PendingTask>();
  if (!tasks.length) return null;
  return <details className="pending-tasks" open key={tasks.map(task => task.id).join('-')}>
    <summary>{t('pendingWork', { count: tasks.length })}</summary>
    <ul>{tasks.map(task => <li key={task.id}>
      <strong>{t(`wf_${task.reason}`, { defaultValue: t('wf_proposal_required') })}</strong>
      <small title={task.title}>{task.title}</small>
      {task.reason !== 'select_target' && task.targets.map(path => <code dir="auto" key={path}>{path}</code>)}
      <div className="pending-actions">
        {task.approval_ids.length ? task.approval_ids.map((id, i) => <button className="button button-small" key={id} onClick={() => void jumpToProposal(id, reload)}>{t('openReview')}{task.approval_ids.length > 1 ? ` ${i + 1}` : ''}</button>) : <>
          {task.reason === 'select_target' ? task.targets.length ? task.targets.map(path =>
            <button className="button button-small" key={path} disabled={disabled} onClick={() => onAct(task, 'resume', path)}>{path}</button>)
            : <button className="button button-small" disabled={disabled} onClick={() => setSelecting(task)}>{t('selectTarget')}</button>
            : <button className="button button-small" disabled={disabled} onClick={() => onAct(task, 'resume')}>{t(task.mode !== 'review' && (!writeEnabled || task.reason === 'write_permission_required') ? 'grantTask' : 'resumeTask')}</button>}
          <button className="button button-small task-dismiss" disabled={disabled} onClick={() => onAct(task, 'cancel')}>{t('cancelTask')}</button>
        </>}
      </div>
    </li>)}</ul>
    {selecting && <AttachmentPicker open selected={[]} limit={1} onChange={paths => { if (paths[0]) onAct(selecting, 'resume', paths[0]); }} onClose={() => setSelecting(undefined)} />}
  </details>;
}
