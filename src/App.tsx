import { DesktopExportView } from './components/DesktopExportView';

export default function App() {
  return (
    <div className="min-h-screen bg-slate-50 text-slate-900">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-4 px-4 py-3.5 sm:px-6">
          <span className="text-base font-bold tracking-tight text-slate-900 whitespace-nowrap shrink-0">
            UE AI Agent
          </span>
          <span className="text-xs font-medium text-slate-500 whitespace-nowrap shrink-0">
            Windows · Unreal Engine 5.8
          </span>
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-4 py-8 sm:px-6">
        <DesktopExportView />
      </main>
    </div>
  );
}
