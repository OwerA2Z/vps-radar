import { useEffect, useState, type ReactNode } from "react";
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

export function BackToTop() {
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    // 独立于页面数据，滚动时只在越过首屏时切换按钮。
    const update = () => setVisible(window.scrollY > window.innerHeight * 0.8);
    update();
    window.addEventListener("scroll", update, { passive: true });
    return () => window.removeEventListener("scroll", update);
  }, []);
  if (!visible) return null;
  return (
    <button className="back-top" aria-label="返回顶部" title="返回顶部" onClick={() => {
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      window.scrollTo({ top: 0, behavior: reduced ? "instant" : "smooth" });
    }}>
      <ArrowUp size={20} />
    </button>
  );
}
