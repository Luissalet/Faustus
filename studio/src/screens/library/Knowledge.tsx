import { Suspense } from 'react';
import { Link, NavLink, useLocation } from 'react-router';
import { Skeleton } from '../../components';
import { t } from '../../i18n';
import { lazyChunk } from '../../shell/lazyChunk';
import { LibraryNavigation } from './LibraryNavigation';
import '../library.css';

const Passages = lazyChunk(() => import('./Passages').then(m => ({ default: m.Passages })));
const MemoryScreen = lazyChunk(() => import('../Memory').then(m => ({ default: m.MemoryScreen })));
const BrainScreen = lazyChunk(() => import('../Brain').then(m => ({ default: m.BrainScreen })));

export function KnowledgeScreen() {
  const { pathname, search } = useLocation();
  const passages = pathname === '/memory' && new URLSearchParams(search).get('view') === 'passages';
  return (
    <div className="fs-screen fs-knowledge" data-testid="library-knowledge">
      <header className="fs-screen__head">
        <h1 className="fs-screen__title">{t('Knowledge')}</h1>
      </header>
      <LibraryNavigation />
      <nav className="fs-knowledge__sections" aria-label={t('Knowledge')}>
        <Link to="/memory" className="fs-link" data-testid="knowledge-memory"
          aria-current={pathname === '/memory' && !passages ? 'page' : undefined}>{t('Memory')}</Link>
        <NavLink to="/brain" className="fs-link" data-testid="knowledge-brain">{t('Brain')}</NavLink>
        <Link to="/memory?view=passages" className="fs-link" data-testid="knowledge-passages"
          aria-current={passages ? 'page' : undefined}>{t('Passages')}</Link>
      </nav>
      <div className="fs-knowledge__body">
        <Suspense fallback={<Skeleton label={t('Loading the screen')} count={4} height="56px" />}>
          {passages ? <Passages /> : pathname === '/brain' ? <BrainScreen /> : <MemoryScreen embedded />}
        </Suspense>
      </div>
    </div>
  );
}
