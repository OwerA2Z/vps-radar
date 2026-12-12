import { useEffect, useState } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { api, formatCny } from "../api";
import type { CalendarDay, DataMode } from "../types";

export function MarketCalendar({mode, today, refreshKey, onSelect}:{
  mode:DataMode; today:string; refreshKey:number; onSelect:(vendor:string,sku:string)=>void;
}) {
  const [date,select] = useState(today);
  const [data,setData] = useState<Record<string,CalendarDay>>();
  const [error,setError] = useState(false);
  const [retry,setRetry] = useState(0);
  const month=date.slice(0,7);
  useEffect(()=>{
    const c=new AbortController();
    setData(undefined); setError(false);
    api.calendar(mode,month,c.signal).then(res=>{
      if (!c.signal.aborted) setData(res.days);
    }).catch(()=>{if(!c.signal.aborted)setError(true);});
    return ()=>c.abort();
  },[month,mode,refreshKey,retry]);
  // 日期键来自站点时区，仅按 UTC 做日历算术，避免客户端时区造成错列。
  const first=new Date(month+"-01T00:00:00Z");
  const count=new Date(Date.UTC(first.getUTCFullYear(),first.getUTCMonth()+1,0)).getUTCDate();
  function shift(n:number) {
    first.setUTCMonth(first.getUTCMonth()+n);
    const next=first.toISOString().slice(0,10);
    select(next.slice(0,7)===today.slice(0,7)?today:next);
  }
  const day=data?.[date];
  return <div className="panel market-calendar">
    <div>
      <div className="quote-head">
        <button className="btn btn-sm" aria-label="上个月" disabled={month==="2000-01"} onClick={()=>shift(-1)}><ChevronLeft size={14}/></button>
        <b>{month}</b>
        <button className="btn btn-sm" onClick={()=>select(today)}>今天</button>
        <button className="btn btn-sm" aria-label="下个月" disabled={month>=today.slice(0,7)} onClick={()=>shift(1)}><ChevronRight size={14}/></button>
      </div>
      <div className="calendar-grid">
        {Array.from("一二三四五六日").map(d=><small key={d}>{d}</small>)}
        {Array.from({length:count},(_,i)=>{
          const key=month+"-"+String(i+1).padStart(2,"0");
          const row=data?.[key];
          const low=row?.offers.some(o=>o.gap!=null);
          return <button key={key} aria-label={key} aria-pressed={key===date} disabled={key>today}
            style={i===0?{gridColumnStart:(first.getUTCDay()+6)%7+1}:undefined} onClick={()=>select(key)}>
            {i+1}<small>{row ? row.count+"帖":""}{low?" •":""}</small>
          </button>;
        })}
      </div>
      <p>数字为交易帖数，圆点表示当天有低价挂单。</p>
    </div>
    <div>
      <div className="panel-title">{date} <span className="badge badge-neutral">{day?.count??0} 帖</span></div>
      <p>同款净溢价中位数对比上个报价日。按当前收录的报价回看，低价对比此前 90 天至少 3 位其他卖家。</p>
      {error ? <button className="btn" onClick={()=>setRetry(n=>n+1)}>加载失败 · 重试</button> :
        !data ? "加载中…" : !day?.offers.length ? "当天暂无可比较的挂单" :
        <div className="calendar-offers">{day.offers.map(o=><button className="focus-item" key={o.sku+o.demo}
          onClick={()=>onSelect(o.vendor,o.sku)}>
          <span>{o.demo?"演示 · ":""}{o.label}<small>{o.count} 条 · 最低 {formatCny(o.low,true)}
            {o.gap!=null && " · 低于基准 "+formatCny(o.gap)}</small></span>
          <b>{formatCny(o.median,true)}<small>{o.delta==null?"首日报价":formatCny(o.delta,true)}</small></b>
        </button>)}</div>}
    </div>
  </div>;
}
