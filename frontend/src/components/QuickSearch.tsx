import { useEffect, useRef, useState } from "react";
import { Search, X } from "lucide-react";
import { api, isAbortError } from "../api";
import type { DataMode, SkuSummary } from "../types";

interface Props {
  mode: DataMode;
  plans: boolean;
  people: boolean;
  openSku: (vendor: string, key?: string) => void;
  openUser: (name: string) => void;
}

export function QuickSearch({ mode, plans, people, openSku, openUser }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [term, setTerm] = useState("");
  const [skus, setSkus] = useState<SkuSummary[]>([]);
  const [expanded, setExpanded] = useState(false);
  const [cursor, setCursor] = useState(0);
  const [userPage, setUserPage] = useState(1);
  const [retry, setRetry] = useState(0);
  const [userTotal, setUserTotal] = useState(0);
  const [users, setUsers] = useState<string[]>([]);
  const [planStatus, setPlanStatus] = useState("");
  const [userStatus, setUserStatus] = useState("");
  const key = "radar.search." + mode;
  const [recent, setRecent] = useState<string[]>(() => {
    try {
      const items = JSON.parse(localStorage.getItem(key) || "[]");
      return Array.isArray(items) ? items.filter(x => typeof x === "string").slice(0, 6) : [];
    } catch { return []; }
  });
  const q = term.trim().toLowerCase();

  function show() {
    if (document.querySelector("dialog[open]")) return;
    setTerm("");
    dialog.current?.showModal();
    setOpen(true);
  }

  useEffect(() => {
    function shortcut(e: KeyboardEvent) {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        show();
      }
    }
    document.addEventListener("keydown", shortcut);
    return () => document.removeEventListener("keydown", shortcut);
  }, []);

  useEffect(() => {
    if (!open || !plans) return;
    const c = new AbortController();
    setPlanStatus("正在查找机型…");
    api.getSkus(mode, "ALL", c.signal).then(res => {
      if (!c.signal.aborted) { setSkus(res.items); setPlanStatus(""); }
    }).catch(err => { if (!isAbortError(err)) setPlanStatus("机型暂不可用"); });
    return () => c.abort();
  }, [mode, open, plans]);

  // 用户名走服务端检索，不把整张榜单下载到浏览器。
  useEffect(() => {
    setExpanded(false);
    setCursor(0);
    setUserTotal(0);
    setUserPage(1);
    setUsers([]);
    setUserStatus("");
  }, [q, open]);

  useEffect(() => {
    if (!open || !people || !q) return;
    const c = new AbortController();
    setUserStatus("正在查找用户…");
    const timer = window.setTimeout(() => {
      api.queryTraders({mode, q, page: userPage, page_size: 30}, c.signal).then(res => {
        if (c.signal.aborted) return;
        setUserTotal(res.total);
        setUsers(prev => [...(userPage === 1 ? [] : prev), ...res.items.map(x => x.creator)]);
        setUserStatus("");
      }).catch(err => { if (!isAbortError(err)) setUserStatus("用户暂不可用"); });
    }, 220);
    return () => { clearTimeout(timer); c.abort(); };
  }, [mode, open, people, q, userPage, retry]);

  function save(items: string[]) {
    setRecent(items);
    try { localStorage.setItem(key, JSON.stringify(items)); } catch { /* 禁用存储时只保留本次搜索 */ }
  }
  const matches = skus.filter(s => q.split(/\s+/).every(word =>
    [s.vendor, s.sku_label, s.sku_key, s.region].join(" ").toLowerCase().includes(word)));
  const vendors = [...new Set(matches.map(s => s.vendor))].filter(v => v.toLowerCase().includes(q));
  const count = vendors.length + matches.length + userTotal;
  const results = [
    ...vendors.slice(0, expanded ? undefined : 3).map(v => ({ label: v, type: "商家", go: () => openSku(v) })),
    ...matches.slice(0, expanded ? undefined : 10).map(s => ({ label: s.sku_label, type: s.region || "机型", go: () => openSku(s.vendor, s.sku_key) })),
    ...users.slice(0, expanded ? undefined : 6).map(u => ({ label: u, type: "用户", go: () => openUser(u) })),
  ];
  function choose(item: typeof results[number]) {
    save([term.trim(), ...recent.filter(x => x !== term.trim())].slice(0, 6));
    dialog.current?.close();
    item.go();
  }

  return <>
    <button className="btn quick-open" aria-label="全局搜索" onClick={show}>
      <Search size={16} /><span>搜索　⌘ / Ctrl K</span>
    </button>
    <dialog className="quick-search" ref={dialog} onClose={() => setOpen(false)} aria-label="全局搜索">
      <div className="quote-head">
        <Search size={18} />
        <input autoFocus type="search" placeholder="商家、机型、地区、用户名" aria-label="搜索关键词"
          maxLength={120} value={term} onChange={e => setTerm(e.target.value)}
          onKeyDown={e => {
            // 拼音选词期间让输入法独占方向键和回车。
            if (e.nativeEvent.isComposing || e.keyCode === 229 || !q || !results.length) return;
            if (e.key === "Enter") choose(results[cursor] ?? results[0]);
            if (e.key === "ArrowDown" || e.key === "ArrowUp") {
              e.preventDefault();
              const next = (cursor + (e.key === "ArrowDown" ? 1 : -1) + results.length) % results.length;
              setCursor(next);
              dialog.current?.querySelectorAll(".quick-row")[next]?.scrollIntoView({block: "nearest"});
            }
          }} />
        <button className="btn" aria-label="关闭搜索" onClick={() => dialog.current?.close()}><X size={16}/></button>
      </div>
      {!q ? <>
        <div className="quote-head">最近搜索
          {!!recent.length && <button className="btn btn-sm" onClick={() => save([])}>清空</button>}
        </div>
        {recent.length ? recent.map(x => <button className="quick-row" key={x} onClick={() => setTerm(x)}>{x}</button>) : <p>暂无搜索记录</p>}
      </> : <>
        {results.map((item, i) => <button className="quick-row" aria-current={cursor === i} key={i} onClick={() => choose(item)}>
          {item.label}<small>{item.type}</small>
        </button>)}
        {!expanded && count > results.length && <button className="btn" onClick={() => {
          setExpanded(true);
          setCursor(0);
          dialog.current?.scrollTo(0, 0);
          dialog.current?.querySelector("input")?.focus();
        }}>查看全部（{count}）</button>}
        {userStatus === "用户暂不可用" && <button className="btn" onClick={() => setRetry(n => n + 1)}>重试用户搜索</button>}
        {expanded && users.length < userTotal && <button className="btn" disabled={!!userStatus}
          onClick={() => setUserPage(p => p + 1)}>加载更多用户</button>}
        <p role="status">{planStatus || userStatus || (!results.length && "没有匹配结果")}</p>
      </>}
    </dialog>
  </>;
}
