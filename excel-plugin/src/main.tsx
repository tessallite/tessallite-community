import React from 'react';
import ReactDOM from 'react-dom/client';
import 'charts.css';
import App from './App';
import { strings } from './i18n/strings';
import { initialiseLocale } from './i18n/runtime';
import { markOfficeReady } from './utils/officeReady';

// Registers TESSALLITE.*. Excel runs this one page for each open workbook, for
// its pane and its formulas together, so both use that workbook's own scope.
import './functions';

// TEST PROFILE build only (VITE_TESSALLITE_TEST_PROFILE=1). A constant `false`
// branch in every ordinary build, removed by the bundler.
import { isTestProfileBuild, applyTestProfile } from './testProfile';


class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { error: Error | null }
> {
  state = { error: null as Error | null };
  static getDerivedStateFromError(error: Error) { return { error }; }
  componentDidCatch(error: Error, info: React.ErrorInfo) {
    // Log the full stack trace to the console for debugging; never expose
    // it in the UI (Bug-5780).
    console.error('[Tessallite ErrorBoundary]', error, info.componentStack);
  }
  render() {
    if (this.state.error) {
      return (
        <div style={{ padding: 24, fontFamily: 'sans-serif', fontSize: 13, color: '#333', textAlign: 'center' }}>
          <b style={{ fontSize: 15 }}>{strings.errorBoundary.title}</b>
          <p style={{ marginTop: 8 }}>
            {strings.errorBoundary.description}
          </p>
          <p style={{ marginTop: 4, fontSize: 11, color: '#888' }}>
            {strings.errorBoundary.persistNote}
          </p>
        </div>
      );
    }
    return this.props.children;
  }
}

let rendered = false;

function renderApp() {
  if (rendered) return;
  rendered = true;
  initialiseLocale();
  ReactDOM.createRoot(document.getElementById('root')!).render(
    <React.StrictMode>
      <ErrorBoundary>
        <App />
      </ErrorBoundary>
    </React.StrictMode>,
  );
}

function start(): void {
  if (typeof Office !== 'undefined' && Office.onReady) {
    Office.onReady(() => { markOfficeReady(); renderApp(); });
    // The pane still renders if Office is slow; its startup storage reads wait
    // for Office.onReady through startupRead (Bug-13213).
    window.setTimeout(renderApp, 1500);
  } else {
    markOfficeReady();
    renderApp();
  }
}

if (isTestProfileBuild) {
  // Seed the session BEFORE React mounts, so `useAuth` restores it on its first
  // effect and the login screen never appears. Never rejects.
  void (typeof Office !== 'undefined' && Office.onReady ? Office.onReady() : Promise.resolve())
    .then(applyTestProfile).then(start);
} else {
  start();
}
