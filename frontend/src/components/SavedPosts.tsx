import { useEffect, useState, useSyncExternalStore } from "react";
import { Bookmark } from "lucide-react";
import { api, formatCny } from "../api";
import type { DataMode, SavedPost } from "../types";
import { safeHttpUrl } from "../utils/sanitize";

const key = "radar.saved-posts.v1";
const event = "radar:saved-posts";
const empty: SavedPost[] = [];
let cached = empty;
let raw = "";
// 长表共用一份收藏快照，避免每一行重复解析完整备份。
function read() {
  try {
    const value = localStorage.getItem(key) || "[]";
    if (raw !== value) {
      const parsed = JSON.parse(value);
      if (!Array.isArray(parsed)) return empty;
      cached = parsed; raw = value;
    }
    return cached;
  } catch { return empty; }
}
function subscribe(fn:()=>void) {
  window.addEventListener(event,fn);
  window.addEventListener("storage",fn);
  return () => {window.removeEventListener(event,fn); window.removeEventListener("storage",fn);};
}
function same(a:SavedPost,b:SavedPost) { return a.post_id===b.post_id && !!a.is_demo===!!b.is_demo; }

export function SavePost({row}:{row:SavedPost}) {
  const list = useSyncExternalStore(subscribe,read,()=>empty);
  const saved = list.some(r=>same(r,row));
  function toggle() {
    if (!saved && list.length >= 200) return window.alert("已收藏 200 条，请先取消部分收藏。");
    // 只保存比较原价所需字段，避免附带交易记录后台备注。
    const {post_id,title,link,sku_key,price_mode,ask_price_cny,net_premium_cny,is_demo}=row;
    const next = saved ? list.filter(r=>!same(r,row)) :
      [{post_id,title,link,sku_key,price_mode,ask_price_cny,net_premium_cny,is_demo},...list];
    try {
      localStorage.setItem(key,JSON.stringify(next));
      window.dispatchEvent(new Event(event));
    } catch { window.alert("浏览器无法保存收藏"); }
  }
  return <button className="btn btn-sm" type="button" aria-pressed={saved} onClick={toggle}
    title={saved?"取消收藏":"收藏原帖到我的关注"}><Bookmark size={13} fill={saved?"currentColor":"none"}/>{saved?"已收藏":"收藏"}</button>;
}

export function SavedPosts({mode,refreshKey}:{mode:DataMode;refreshKey:number}) {
  const list = useSyncExternalStore(subscribe,read,()=>empty);
  const visible = list.filter(r=>mode==="all"||!!r.is_demo===(mode==="demo"));
  const ids = JSON.stringify(visible.map(r=>r.post_id));
  const [current,setCurrent] = useState<SavedPost[]>();
  const [error,setError] = useState(false);
  const [retry,setRetry] = useState(0);
  useEffect(()=>{
    if (ids==="[]") return;
    const c=new AbortController();
    setError(false);
    api.savedPosts(mode,JSON.parse(ids),c.signal).then(res=>{
      if (!c.signal.aborted) setCurrent(res.items);
    }).catch(()=>{if(!c.signal.aborted)setError(true);});
    return ()=>c.abort();
  },[ids,mode,refreshKey,retry]);
  return <section className="panel saved-posts">
    <div className="panel-title">收藏原帖 <span className="badge badge-neutral">{visible.length} 条</span></div>
    {!visible.length && <p>在价格趋势或捡漏中心收藏挂单，回到这里查看改价和完结状态。仅此浏览器可见。</p>}
    {error && <button className="btn" onClick={()=>setRetry(n=>n+1)}>更新失败，点击重试</button>}
    {visible.map(before=>{
      const item=current?.find(r=>same(r,before));
      const link=safeHttpUrl((item??before).link);
      const total=before.price_mode==="total";
      const price=total?"ask_price_cny":"net_premium_cny";
      const old=before[price], now=item?.[price];
      const status=!item ? (current?"原帖暂不可用":"正在更新…") : item.trade_status==="closed" ? "已完结" :
        item.expire_date && Date.parse(item.expire_date)<=Date.now() ? "已到期" : "未完结";
      return <div className="saved-row" key={before.post_id}>
        <div>{link?<a href={link} target="_blank" rel="noopener noreferrer">{(item??before).title} ↗</a>:before.title}
          <small>{status} · {total?"总价":"净溢价"} {formatCny(old,!total)}
          {item && (item.sku_key!==before.sku_key || item.price_mode!==before.price_mode ? " · 报价口径已变" :
            old!=null && now!=null && old!==now ? " → "+formatCny(now,!total)+" · "+(now<old?"降":"涨")+formatCny(Math.abs(now-old)):"")}</small></div>
        <SavePost row={before}/>
      </div>;
    })}
  </section>;
}
