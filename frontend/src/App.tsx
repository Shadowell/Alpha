import { Component, type ErrorInfo, type ReactNode } from 'react';
import { CommandSearch } from '@/components/common/CommandSearch';
import { ErrorBlock } from '@/components/common/ErrorBlock';
import { ToastContainer } from '@/components/common/ToastContainer';
import { WriteTokenModal } from '@/components/common/WriteTokenModal';
import { StockDrawer360 } from '@/components/drawer/StockDrawer360';
import { Sidebar } from '@/components/layout/Sidebar';
import { Topbar } from '@/components/layout/Topbar';
import { TerminalProvider, useTerminal } from '@/context/TerminalContext';
import { AgentWorkspace } from '@/workspaces/agent/AgentWorkspace';
import { DabanWorkspace } from '@/workspaces/daban/DabanWorkspace';
import { DataWorkspace } from '@/workspaces/data/DataWorkspace';
import { MarketWorkspace } from '@/workspaces/market/MarketWorkspace';
import { PaperWorkspace } from '@/workspaces/paper/PaperWorkspace';
import { ScreeningWorkspace } from '@/workspaces/screening/ScreeningWorkspace';

class WorkspaceBoundary extends Component<
  { children: ReactNode; resetKey: string },
  { hasError: boolean; message: string }
> {
  constructor(props: { children: ReactNode; resetKey: string }) {
    super(props);
    this.state = { hasError: false, message: '' };
  }

  static getDerivedStateFromError(error: Error) {
    return { hasError: true, message: error.message || '组件渲染异常' };
  }

  componentDidUpdate(prevProps: { resetKey: string }) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.hasError) {
      this.setState({ hasError: false, message: '' });
    }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    // Isolate workspace rendering faults cleanly
    void error;
    void info;
  }

  render() {
    if (this.state.hasError) {
      return (
        <ErrorBlock
          title="工作区渲染降级"
          message={this.state.message}
          onRetry={() => this.setState({ hasError: false, message: '' })}
        />
      );
    }
    return this.props.children;
  }
}

function TerminalShell() {
  const { activeTab } = useTerminal();

  return (
    <div className="flex h-screen w-screen overflow-hidden bg-[#090B10] text-[#F1F5F9]">
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col overflow-hidden">
        <Topbar />
        <main className="flex-1 overflow-y-auto p-3.5">
          <div className="mx-auto max-w-[1840px]">
            <WorkspaceBoundary resetKey={activeTab}>
              {activeTab === 'market' && <MarketWorkspace />}
              {activeTab === 'daban' && <DabanWorkspace />}
              {activeTab === 'screening' && <ScreeningWorkspace />}
              {activeTab === 'paper' && <PaperWorkspace />}
              {activeTab === 'agent' && <AgentWorkspace />}
              {activeTab === 'data' && <DataWorkspace />}
            </WorkspaceBoundary>
          </div>
        </main>
      </div>

      <StockDrawer360 />
      <CommandSearch />
      <WriteTokenModal />
      <ToastContainer />
    </div>
  );
}

export function App() {
  return (
    <TerminalProvider>
      <TerminalShell />
    </TerminalProvider>
  );
}
export default App;
