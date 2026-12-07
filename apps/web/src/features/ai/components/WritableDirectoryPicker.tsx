import { useQuery } from '@tanstack/react-query';
import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { libraryApi } from '@/features/library/api/libraryApi';
import { LibraryTreePicker } from '@/features/library/components/LibraryTreePicker';
import { buildFolderTree } from '@/features/library/model/libraryTree';
import { errorMessage } from '@/shared/api';
import { Modal } from '@/shared/ui/Modal';

interface Props {
  selected: string[];
  onChange: (paths: string[]) => void;
  onClose: () => void;
}

export function WritableDirectoryPicker({ selected, onChange, onClose }: Props) {
  const { t } = useTranslation();
  const folders = useQuery({ queryKey: ['library-folders'], queryFn: libraryApi.folders });
  const [draft, setDraft] = useState(() => new Set(selected));
  const [expanded, setExpanded] = useState(() => new Set(['']));
  const tree = useMemo(() => buildFolderTree(folders.data?.folders ?? [], t('root')), [folders.data?.folders, t]);

  return <Modal open title={t('chooseWritableDirectories')} onClose={onClose} size="medium">
    <div className="modal-body form-stack">
      <p>{t('writableDirectoriesHint')}</p>
      {folders.isPending ? <p role="status">{t('loading')}</p> : folders.isError ? <div role="alert">
        <p>{errorMessage(folders.error)}</p><button type="button" className="button" onClick={() => void folders.refetch()}>{t('retry')}</button>
      </div> : <LibraryTreePicker
        label={t('writableDirectories')}
        nodesByParent={tree}
        expandedPaths={expanded}
        selectedPaths={draft}
        selectableType="folder"
        multiple
        loadingLabel={t('loading')}
        emptyLabel={t('emptyFolder')}
        retryLabel={t('retry')}
        onToggleFolder={(path) => setExpanded((current) => {
          const next = new Set(current);
          if (next.has(path)) next.delete(path); else next.add(path);
          return next;
        })}
        onSelect={(node) => setDraft((current) => {
          const next = new Set(current);
          if (next.has(node.path)) next.delete(node.path); else next.add(node.path);
          return next;
        })}
        onRetry={() => void folders.refetch()}
      />}
      <ul>{[...draft].map((path) => <li key={path}>{path ? `/${path}` : `/${t('root')}`}</li>)}</ul>
      <div className="modal-actions"><button type="button" className="button" onClick={onClose}>{t('cancel')}</button><button type="button" className="button button-primary" disabled={folders.isPending || folders.isError || draft.size > 100} onClick={() => { onChange([...draft]); onClose(); }}>{t('confirm')}</button></div>
    </div>
  </Modal>;
}
