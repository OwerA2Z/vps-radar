import { lazy, Suspense, useEffect, useRef, useState } from "react";
import type { EChartsCoreOption } from "echarts/core";

const ChartCanvas = lazy(() => import("./ChartCanvas"));
export type RadarChartOption = EChartsCoreOption;

export interface EChartBoxProps {
  option: RadarChartOption;
  height?: number | "100%";
  onPointClick?: (params: unknown) => void;
}

// 先显示报价和明细，图表即将进入视口时再加载绘图库。离开视口保留缩放和图例状态。
export function EChartBox(props: EChartBoxProps) {
  const root = useRef<HTMLDivElement>(null);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!root.current || typeof IntersectionObserver === "undefined") {
      setReady(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(e => e.isIntersecting)) {
        setReady(true);
        observer.disconnect();
      }
    }, { rootMargin: "180px" });
    observer.observe(root.current);
    return () => observer.disconnect();
  }, []);
  return <div ref={root} style={{height: props.height ?? 340, minWidth: 0}}>
    {ready && <Suspense fallback={<div className="empty-state">加载图表中…</div>}>
      <ChartCanvas {...props} />
    </Suspense>}
  </div>;
}
