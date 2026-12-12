import { useEffect, useState, type ReactNode, type RefObject } from "react";
import { ArrowUp, Radar } from "lucide-react";

export function LoadingRows({ label = "加载中" }: { label?: string }) {
  return (
    <div className="loading-rows" role="status" aria-label={label}>
      <i /><i /><i />
    </div>
  );
}

export function EmptyState({ children }: { children: ReactNode }) {
  return (
    <div className="empty-state empty-radar">
      <Radar aria-hidden="true" size={28} />
      {children}
    </div>
  );
}

export function BackToTop({ pane }: { pane?: RefObject<HTMLElement | null> }) {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    // 独立于页面数据，滚动时只在越过首屏时切换按钮。
    const el = pane?.current;
    const target = el ?? window;
    const update = () => setVisible(el ? el.scrollTop > el.clientHeight * 0.8 : window.scrollY > window.innerHeight * 0.8);
    update();
    target.addEventListener("scroll", update, { passive: true });
    return () => target.removeEventListener("scroll", update);
  }, [pane]);
  if (!visible) return null;
  return (
    <button className="back-top" aria-label="返回顶部" title="返回顶部" onClick={() => {
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      (pane?.current ?? window).scrollTo({ top: 0, behavior: reduced ? "instant" : "smooth" });
    }}>
      <ArrowUp size={20} />
    </button>
  );
}
