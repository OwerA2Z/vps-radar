import { Component, type ErrorInfo, type ReactNode } from "react";
import { AlertCircle, RefreshCw } from "lucide-react";

interface TabErrorBoundaryProps {
  resetKey: string;
  children: ReactNode;
}

interface TabErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

function formatBoundaryMessage(error: Error): string {
  const raw = error?.message || "";
  if (
    /dynamically imported module|loading chunk|failed to fetch|importing a module script/i.test(raw)
  ) {
    return "请刷新页面后重试。";
  }
  return raw || "当前视图渲染发生意外错误，可切换其他标签页或重新加载页面。";
}

export class TabErrorBoundary extends Component<TabErrorBoundaryProps, TabErrorBoundaryState> {
  state: TabErrorBoundaryState = {
    hasError: false,
    errorMessage: "",
  };

  static getDerivedStateFromError(error: Error): TabErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: formatBoundaryMessage(error),
    };
  }

  componentDidCatch(_error: Error, _info: ErrorInfo): void {
    // 错误已由状态边界安全承接，顶部导航保持可用
  }

  componentDidUpdate(prevProps: TabErrorBoundaryProps): void {
    if (prevProps.resetKey !== this.props.resetKey && this.state.hasError) {
      this.setState({ hasError: false, errorMessage: "" });
    }
  }

  render(): ReactNode {
    if (this.state.hasError) {
      return (
        <div className="boot-state-wrap">
          <div className="panel boot-state-card">
            <div className="boot-state-icon error">
              <AlertCircle size={24} />
            </div>
            <h2 className="boot-state-title">页面加载失败</h2>
            <p className="boot-state-desc">{this.state.errorMessage}</p>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => window.location.reload()}
            >
              <RefreshCw size={14} />
              重新加载页面
            </button>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}
