import { useEffect, useState, type FormEvent } from "react";
import { Plus, Wallet } from "lucide-react";
import { api, formatCny } from "../api";
import type { OwnedAsset, CalculatorMetaResponse } from "../types";
import { computeCalculatorResult, SUPPORTED_CURRENCIES } from "../utils/calculator";
import { LoadingRows, EmptyState } from "./PageFeedback";

const storageKey = "radar.assets.v1";
const blank: OwnedAsset = {name:"", sku_key:"", cost:0, renew_price:0, renew_currency:"USD",
  billing_cycle:"yearly", expire_date:"", remind:false};

export default function AssetsTab({admin, refreshKey, onNotify}: {
  admin:boolean; refreshKey:number; onNotify:(msg:string, error?:boolean)=>void;
}) {
  const [assets, setAssets] = useState<OwnedAsset[]>([]);
  const [meta, setMeta] = useState<CalculatorMetaResponse>();
  const [draft, edit] = useState<OwnedAsset>();
  const [busy, setBusy] = useState(false);
  const [warning, setWarning] = useState("");
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [prices, setPrices] = useState<Record<string, number | null>>({});
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    const c = new AbortController();
    setError("");
    async function load() {
      const cfg = await api.getCalculatorMeta(c.signal);
      const server = admin ? await api.assets(c.signal) : null;
      if (c.signal.aborted) return;
      if (server) setWarning([!server.channels && "尚未启用推送渠道", !server.scheduler && "未检测到定时任务运行"]
        .filter(Boolean).join("，"));
      const rows = server ? server.items : JSON.parse(localStorage.getItem(storageKey) || "[]");
      if (!Array.isArray(rows)) throw new Error("资产记录格式无效");
      if (!c.signal.aborted) {setAssets(rows); setMeta(cfg);}
    }
    load().catch(e => {if (!c.signal.aborted) setError(e.message || "资产加载失败");});
    return () => c.abort();
  }, [admin, refreshKey, retry]);

  useEffect(() => {
    const c = new AbortController();
    // 资产始终引用真实行情，不因站点切换到演示数据而虚增估值。
    const keys = [...new Set(assets.map(a => a.sku_key))];
    async function load() {
      for (const key of keys) {
        if (c.signal.aborted) break;
        const band = await api.getOffers("real",c.signal,key).then(res => res.estimates[0]).catch(() => null);
        if (!c.signal.aborted) setPrices(old => ({...old,[key]:band?.median ?? null}));
      }
    }
    void load();
    return () => c.abort();
  }, [assets]);

  async function save(e:FormEvent) {
    e.preventDefault();
    if (busy || !draft || !draft.name.trim()) return;
    setBusy(true);
    try {
      const id = admin ? (await api.saveAsset(draft)).id : draft.id ?? crypto.randomUUID();
      const next = [...assets.filter(a => a.id !== id), {...draft,id}];
      if (!admin) localStorage.setItem(storageKey,JSON.stringify(next));
      setAssets(next); edit(undefined);
      onNotify("资产已保存");
    } catch(e) {onNotify(e instanceof Error ? e.message : "保存失败",true);}
    finally {setBusy(false);}
  }
  async function remove(asset: OwnedAsset) {
    if (busy || !asset.id || !confirm("移除「" + asset.name + "」并停止提醒？")) return;
    setBusy(true);
    try {
      const next = assets.filter(a => a.id !== asset.id);
      if (admin) await api.removeAsset(asset.id);
      else localStorage.setItem(storageKey,JSON.stringify(next));
      setAssets(next); edit(undefined);
    } catch { onNotify("移除失败",true); }
    finally {setBusy(false);}
  }

  if (error) return <button className="btn" onClick={() => setRetry(n=>n+1)}>{error} · 重试</button>;
  if (!meta) return <LoadingRows/>;
  const rows = assets.map(a => {
    const calc = computeCalculatorResult({renewPriceText:String(a.renew_price),renewCurrency:a.renew_currency,
      billingCycle:a.billing_cycle,expireDate:a.expire_date,askPriceText:"",fxRates:meta.fx_rates,nowMs:now});
    const mid = prices[a.sku_key];
    const value = mid != null && calc.residualCny != null ? calc.residualCny + mid : null;
    const days = Math.ceil((Date.parse(a.expire_date)-now)/86400000);
    return {a,calc,days,value:value != null && value > 0 ? value : null};
  }).sort((a,b)=>a.days-b.days);
  return <section className="panel portfolio">
    <div className="panel-header">
      <h2 className="panel-title"><Wallet size={17}/>我的资产 <span className="badge badge-neutral">{rows.length} 台</span></h2>
      <button className="btn btn-primary" disabled={!!draft} onClick={()=>edit(blank)}><Plus size={15}/>添加资产</button>
    </div>
    <p>{admin ? "管理员共享资产 · 开启续费提醒后，通过后台已启用的渠道在到期前 30、7、3、1 天通知。需运行定时任务。"
      : "仅保存在本浏览器。到期状态在本页查看，离线提醒需管理员配置。"}</p>
    {warning && (draft?.remind || assets.some(a=>a.remind)) &&
      <p className="admin-inline-warn" role="status">{warning}。提醒设置可保存，暂时无法自动发送。</p>}
    <div className="quote-grid">
      <span>购入成本<b>{formatCny(assets.reduce((s,a)=>s+a.cost,0))}</b></span>
      <span>当前估值 · {rows.filter(r=>r.value!=null).length} 台<b>{formatCny(rows.some(r=>r.value!=null) ? rows.reduce((s,r)=>s+(r.value??0),0) : null)}</b></span>
      <span>30 天内到期<b>{rows.filter(r=>r.days>0 && r.days<=30).length} 台</b></span>
    </div>
    {draft && <form className="asset-form" onSubmit={save}>
      <label>资产名称<input required maxLength={80} className="text-input" value={draft.name}
        onChange={e=>edit({...draft,name:e.target.value})} placeholder="如：香港主机"/></label>
      <label>机型<select required className="select-input" value={draft.sku_key} onChange={e=>{
        const p=meta.sku_presets.find(x=>x.sku_key===e.target.value);
        if (p) edit({...draft,sku_key:p.sku_key,name:draft.name||p.label,renew_price:p.default_renew_price??0,
          renew_currency:p.default_renew_currency||"USD",billing_cycle:meta.billing_cycles.find(c=>c.key===p.default_billing_cycle)?.key||"yearly"});
      }}><option value="" disabled>选择机型</option>{meta.sku_presets.map(p=><option key={p.sku_key} value={p.sku_key}>{p.label} · {p.region}</option>)}</select></label>
      <label>购入成本（元）<input className="text-input" type="number" min="0" max="100000000" step=".01" required value={draft.cost} onChange={e=>edit({...draft,cost:Number(e.target.value)})}/></label>
      <label>续费金额<input className="text-input" type="number" min=".01" max="100000000" step=".01" required value={draft.renew_price||""} onChange={e=>edit({...draft,renew_price:Number(e.target.value)})}/></label>
      <label>续费币种<select className="select-input" value={draft.renew_currency} onChange={e=>edit({...draft,renew_currency:e.target.value})}>
        {SUPPORTED_CURRENCIES.map(c=><option key={c}>{c}</option>)}</select></label>
      <label>计费周期<select className="select-input" value={draft.billing_cycle} onChange={e=>edit({...draft,billing_cycle:e.target.value as OwnedAsset["billing_cycle"]})}>
        {meta.billing_cycles.map(c=><option value={c.key} key={c.key}>{c.label}</option>)}</select></label>
      <label>到期日期（UTC）<input required className="text-input" type="date" value={draft.expire_date} onChange={e=>edit({...draft,expire_date:e.target.value})}/></label>
      {admin && <label><input type="checkbox" checked={draft.remind} onChange={e=>edit({...draft,remind:e.target.checked})}/> 发送续费提醒</label>}
      <div className="deal-actions"><button className="btn btn-primary" disabled={busy||!draft.name.trim()}>保存资产</button>
        <button className="btn" type="button" disabled={busy} onClick={()=>edit(undefined)}>取消</button></div>
    </form>}
    {!rows.length && !draft && <EmptyState>添加第一台 VPS，查看剩余价值和续费日期。</EmptyState>}
    {rows.map(({a,days,calc,value})=><article key={a.id} className="asset-row">
      <div><b>{a.name}</b><small>{meta.sku_presets.find(p=>p.sku_key===a.sku_key)?.vendor} · {a.sku_key.split(":").pop()}</small></div>
      <div>{a.expire_date}<small>{days<=0?"已到期":"剩余 "+days+" 天"}{a.remind?(warning?" · 提醒待启用":" · 已设提醒"):""}</small></div>
      <div>{a.renew_price} {a.renew_currency} / {calc.cycleLabel}<small>成本 {formatCny(a.cost)}</small></div>
      <div>估值 {formatCny(value)}<small>残值 {formatCny(calc.residualCny)}</small></div>
      <div className="deal-actions"><button className="btn btn-sm" disabled={busy} onClick={()=>edit(a)}>编辑续费</button>
        <button className="btn btn-sm" disabled={busy} onClick={()=>void remove(a)}>移除</button></div>
    </article>)}
    {!!rows.length && <p>估值按剩余价值加近 90 天同款真实挂单净溢价中位数计算。行情不足或已过期时不计入合计。</p>}
  </section>;
}
