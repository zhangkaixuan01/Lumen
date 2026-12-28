import '@fontsource-variable/inter/opsz.css';
import './index.css';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { ErrorBoundary } from '@/components/common/ErrorBoundary';
import { App } from './App';
import { pruneExpiredDrafts } from '@/store/tabDrafts';
import { persistComposer } from '@/store/composerDrafts';
import { useRuntimeStore } from '@/store/useRuntimeStore';

pruneExpiredDrafts();
const stopDraftSync = useRuntimeStore.subscribe(persistComposer);
if (import.meta.hot) import.meta.hot.dispose(stopDraftSync);

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary variant="page">
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
