import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";

const STATUS_LABEL = { queued: "Queued", processing: "Processing", completed: "Completed", needs_review: "Needs review", failed: "Failed",
  validated: "Validated", corrected: "Corrected", approved: "Approved" };
const money = (v, c) => (v == null ? "—" : `${Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}${c ? " " + c : ""}`);

function Badge({ status }) { return <span className={`badge ${status}`}>{STATUS_LABEL[status] || status}</span>; }
function Err({ error }) { return error ? <div className="error" role="alert">{String(error.message || error)}</div> : null; }

function usePolling(fn, deps, active, ms = 1500) {
  useEffect(() => {
    let stop = false, t;
    const tick = async () => { try { await fn(); } catch {} if (!stop && active()) t = setTimeout(tick, ms); };
    tick();
    return () => { stop = true; clearTimeout(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
}

/* ---------------------------------------------------------------- Upload + dashboard */
function Dashboard({ go }) {
  const [docs, setDocs] = useState({ items: [], total: 0 });
  const [stats, setStats] = useState(null);
  const [filter, setFilter] = useState("");
  const [msg, setMsg] = useState(null);
  const [error, setError] = useState(null);
  const [drag, setDrag] = useState(false);
  const [uploading, setUploading] = useState(false);
  const busy = useRef(true);

  const load = useCallback(async () => {
    const [d, s] = await Promise.all([api.documents({ status: filter, limit: 200 }), api.stats()]);
    setDocs(d); setStats(s);
    busy.current = d.items.some((x) => x.status === "queued" || x.status === "processing");
  }, [filter]);
  const [tick, setTick] = useState(0);   // bump to restart polling after an upload / retry
  usePolling(load, [filter, tick], () => busy.current);

  const onFiles = async (files) => {
    if (!files || !files.length) return;
    setError(null); setMsg(null); setUploading(true);
    try {
      const r = await api.upload(files);
      setMsg(`${r.documents.length} file(s) queued` + (r.rejected.length ? `, ${r.rejected.length} rejected: ${r.rejected.map((x) => `${x.filename} (${x.reason})`).join("; ")}` : ""));
      setTick((t) => t + 1); await load();
    } catch (e) { setError(e); } finally { setUploading(false); }
  };

  const counts = stats?.documents || {};
  return (
    <div>
      <div className={`drop ${drag ? "drag" : ""}`} onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); onFiles(e.dataTransfer.files); }}>
        <p><strong>Drop invoices here</strong> — PDF, JPG, PNG, TIFF, XLSX, XLS, CSV (many files allowed)</p>
        <label className="btn primary">{uploading ? "Uploading…" : "Choose files"}
          <input type="file" multiple hidden accept=".pdf,.jpg,.jpeg,.png,.tif,.tiff,.xlsx,.xls,.csv" onChange={(e) => { onFiles(e.target.files); e.target.value = ""; }} />
        </label>
      </div>
      {msg && <div className="note">{msg}</div>}
      <Err error={error} />
      <div className="cards">
        {["queued", "processing", "completed", "needs_review", "failed"].map((s) => (
          <button key={s} className={`card ${filter === s ? "sel" : ""}`} onClick={() => setFilter(filter === s ? "" : s)}>
            <div className="num">{counts[s] || 0}</div><div>{STATUS_LABEL[s]}</div></button>))}
        <div className="card static"><div className="num">{stats?.avg_processing_ms != null ? (stats.avg_processing_ms / 1000).toFixed(1) + "s" : "—"}</div><div>avg time / doc</div></div>
      </div>
      <div className="row-between"><h2>Documents {filter && <small>({STATUS_LABEL[filter]})</small>}</h2>
        {(counts.failed || 0) > 0 && <button className="btn" onClick={async () => { await api.reprocessFailed(); setTick((t) => t + 1); }}>Retry all failed</button>}</div>
      <table>
        <thead><tr><th>File</th><th>Type</th><th>Status</th><th>Progress</th><th>Invoices</th><th>Pages</th><th>Time</th><th></th></tr></thead>
        <tbody>
          {docs.items.map((d) => (
            <tr key={d.id} className="clickable" onClick={() => go(`#/doc/${d.id}`)}>
              <td>{d.filename}{d.error_message && <div className="muted small" title={d.error_message}>{d.error_code}: {d.error_message.slice(0, 80)}</div>}</td>
              <td>{d.file_type}</td><td><Badge status={d.status} /></td>
              <td style={{ width: 140 }}>{d.status === "processing" || d.status === "queued" ? <div className="bar"><div style={{ width: `${Math.round(d.progress * 100)}%` }} /></div> : ""}
                <span className="small muted">{d.status === "processing" ? `${d.stage} ${Math.round(d.progress * 100)}%` : ""}</span></td>
              <td>{d.invoice_count ?? 0}{d.needs_review_count ? <span className="warn"> ({d.needs_review_count} to review)</span> : ""}</td>
              <td>{d.page_count || ""}</td><td>{d.processing_ms != null ? (d.processing_ms / 1000).toFixed(1) + "s" : ""}</td>
              <td onClick={(e) => e.stopPropagation()}>{d.status === "failed" && <button className="btn small" onClick={async () => { await api.reprocess(d.id); setTick((t) => t + 1); }}>Retry</button>}</td>
            </tr>))}
          {!docs.items.length && <tr><td colSpan="8" className="muted center">No documents yet.</td></tr>}
        </tbody>
      </table>
    </div>
  );
}
/* ---------------------------------------------------------------- Invoice editor */
const FIELDS = [["invoice_number", "Invoice number"], ["invoice_date", "Invoice date"], ["supplier_name", "Supplier"], ["customer_name", "Customer"],
  ["currency", "Currency"], ["subtotal", "Subtotal"], ["tax", "Tax"], ["total", "Total"]];
const NUMERIC = new Set(["subtotal", "tax", "total"]);

function InvoiceCard({ inv, onChanged }) {
  const [edit, setEdit] = useState(false);
  const [form, setForm] = useState({});
  const [items, setItems] = useState(inv.line_items);
  const [err, setErr] = useState(null);
  const [saving, setSaving] = useState(false);
  useEffect(() => { setForm(Object.fromEntries(FIELDS.map(([k]) => [k, inv[k] ?? ""]))); setItems(inv.line_items); }, [inv]);
  const issuesFor = (f) => inv.issues.filter((i) => i.field === f && i.severity !== "info");
  const save = async () => {
    setSaving(true); setErr(null);
    const body = {};
    FIELDS.forEach(([k]) => {
      const cur = inv[k] ?? "", nv = form[k];
      if (String(cur) !== String(nv)) body[k] = nv === "" ? null : NUMERIC.has(k) ? Number(nv) : nv;
    });
    if (JSON.stringify(items) !== JSON.stringify(inv.line_items)) body.line_items = items.map((i) => ({ description: i.description, quantity: i.quantity, unit_price: i.unit_price, amount: i.amount }));
    try { if (Object.keys(body).length) await api.patchInvoice(inv.id, body); setEdit(false); onChanged(); } catch (e) { setErr(e); } finally { setSaving(false); }
  };
  const setItem = (idx, k, v) => setItems(items.map((it, i) => (i === idx ? { ...it, [k]: k === "description" ? v : v === "" ? null : Number(v) } : it)));
  const blocking = inv.issues.filter((i) => i.severity !== "info");
  return (
    <div className="inv">
      <div className="row-between">
        <h3>Invoice {inv.invoice_number || <em>(no number)</em>} <Badge status={inv.status} />
          <span className="muted small"> {inv.sheet_name ? `sheet ${inv.sheet_name}` : inv.page_start ? `page${inv.page_end !== inv.page_start ? "s " + inv.page_start + "–" + inv.page_end : " " + inv.page_start}` : ""}</span></h3>
        <div>{!edit ? <button className="btn" onClick={() => setEdit(true)}>Edit</button> : <><button className="btn primary" disabled={saving} onClick={save}>{saving ? "Saving…" : "Save & re-validate"}</button> <button className="btn" onClick={() => setEdit(false)}>Cancel</button></>}
          {inv.status !== "approved" && <button className="btn good" onClick={async () => { await api.approve(inv.id); onChanged(); }}>Approve</button>}</div>
      </div>
      <Err error={err} />
      {blocking.length > 0 && <ul className="issues">{blocking.map((i) => <li key={i.id} className={i.severity}><b>{i.code}</b> — {i.message}</li>)}</ul>}
      <div className="grid">
        {FIELDS.map(([k, label]) => {
          const meta = inv.fields?.[k]; const conf = meta?.confidence ?? 0; const issues = issuesFor(k);
          return (
            <label key={k} className={issues.length ? "field bad" : conf > 0 && conf < 0.6 ? "field low" : "field"}>
              <span>{label}{meta?.value != null && <span className={`conf ${conf >= 0.85 ? "hi" : conf >= 0.6 ? "mid" : "lo"}`} title={`${meta.source}; evidence: ${meta.evidence || "—"}${meta.note ? "; " + meta.note : ""}`}>{Math.round(conf * 100)}%</span>}</span>
              {edit ? <input value={form[k] ?? ""} onChange={(e) => setForm({ ...form, [k]: e.target.value })} placeholder={k === "invoice_date" ? "YYYY-MM-DD" : ""} />
                : <div className="val">{inv[k] == null ? <em className="muted">not found</em> : NUMERIC.has(k) ? money(inv[k]) : inv[k]}</div>}
              {!edit && meta?.evidence && <small className="muted ev" title={meta.evidence}>{meta.evidence}</small>}
            </label>);
        })}
      </div>
      <h4>Line items ({items.length})</h4>
      <table className="items"><thead><tr><th>Description</th><th>Qty</th><th>Unit price</th><th>Amount</th></tr></thead>
        <tbody>{items.map((it, i) => (
          <tr key={i}>{["description", "quantity", "unit_price", "amount"].map((k) => (
            <td key={k} className={k === "description" ? "" : "num"}>{edit ? <input value={it[k] ?? ""} onChange={(e) => setItem(i, k, e.target.value)} /> : k === "description" ? it[k] : it[k] == null ? "—" : Number(it[k]).toLocaleString(undefined, { minimumFractionDigits: k === "quantity" ? 0 : 2 })}</td>))}</tr>))}
          {!items.length && <tr><td colSpan="4" className="muted">No line items extracted.</td></tr>}</tbody></table>
      {inv.corrections.length > 0 && <details><summary>{inv.corrections.length} manual change(s)</summary><ul className="small">{inv.corrections.map((c, i) => <li key={i}>{c.at.slice(0, 19)} — {c.field}: {String(c.old ?? "∅").slice(0, 60)} → {String(c.new ?? "∅").slice(0, 60)}</li>)}</ul></details>}
    </div>);
}

function DocumentView({ id, go }) {
  const [doc, setDoc] = useState(null); const [error, setError] = useState(null); const [page, setPage] = useState(null);
  const load = useCallback(async () => { try { setDoc(await api.document(id)); } catch (e) { setError(e); } }, [id]);
  usePolling(load, [id], () => !doc || doc.status === "queued" || doc.status === "processing");
  if (error) return <Err error={error} />;
  if (!doc) return <p>Loading…</p>;
  const showPage = async (n) => setPage(await api.page(id, n));
  return (
    <div>
      <p><a href="#/" onClick={(e) => { e.preventDefault(); go("#/"); }}>← All documents</a></p>
      <div className="row-between"><h2>{doc.filename} <Badge status={doc.status} /></h2>
        <div><a className="btn" href={api.fileUrl(id)}>Download original</a> <button className="btn" onClick={async () => { if (confirm("Re-process replaces extracted data and manual corrections. Continue?")) { await api.reprocess(id, true); load(); } }}>Re-process</button>
          <button className="btn danger" onClick={async () => { if (confirm("Delete this document?")) { await api.remove(id); go("#/"); } }}>Delete</button></div></div>
      {(doc.status === "queued" || doc.status === "processing") && <div className="bar big"><div style={{ width: `${Math.round(doc.progress * 100)}%` }} /><span>{doc.stage} {Math.round(doc.progress * 100)}%</span></div>}
      {doc.error_message && <div className={doc.status === "failed" ? "error" : "note"}><b>{doc.error_code}</b>: {doc.error_message}</div>}
      {doc.invoices.map((inv) => <InvoiceCard key={inv.id} inv={inv} onChanged={load} />)}
      <details><summary>Processing history ({doc.events.length})</summary>
        <table className="items"><tbody>{doc.events.map((e, i) => <tr key={i}><td>{e.at.slice(11, 19)}</td><td>{e.stage}</td><td><Badge status={e.status === "ok" ? "completed" : e.status === "error" ? "failed" : "needs_review"} /></td><td>{e.message}</td><td>{e.duration_ms != null ? e.duration_ms + " ms" : ""}</td></tr>)}</tbody></table></details>
      <details><summary>Extracted text by page ({doc.pages.length})</summary>
        <div className="pages">{doc.pages.slice(0, 200).map((p) => (<button key={p.page_no} className={`btn small ${page?.page_no === p.page_no ? "primary" : ""}`} title={p.warnings.join("; ")} onClick={() => showPage(p.page_no)}>
          {p.label || p.page_no} · {p.method}{p.ocr_confidence != null ? ` ${Math.round(p.ocr_confidence)}%` : ""}</button>))}</div>
        {page && <pre className="text">{page.text}</pre>}</details>
    </div>);
}

/* ---------------------------------------------------------------- Invoices / review queue */
function Invoices({ go, reviewOnly }) {
  const [f, setF] = useState({ q: "", status: reviewOnly ? "needs_review" : "", currency: "", date_from: "", date_to: "", min_total: "", max_total: "" });
  const [res, setRes] = useState({ items: [], total: 0 }); const [error, setError] = useState(null);
  useEffect(() => { setF((x) => ({ ...x, status: reviewOnly ? "needs_review" : "" })); }, [reviewOnly]);
  useEffect(() => { const t = setTimeout(() => api.invoices({ ...f, limit: 200 }).then(setRes).catch(setError), 250); return () => clearTimeout(t); }, [f]);
  const set = (k) => (e) => setF({ ...f, [k]: e.target.value });
  return (
    <div><div className="row-between"><h2>{reviewOnly ? "Review queue" : "Invoices"} <small>({res.total})</small></h2><a className="btn" href={api.csvUrl}>Export CSV</a></div>
      <div className="filters"><input placeholder="Supplier, customer or number" value={f.q} onChange={set("q")} />
        {!reviewOnly && <select value={f.status} onChange={set("status")}><option value="">Any status</option>{["needs_review", "validated", "corrected", "approved"].map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}</select>}
        <input placeholder="Currency" size="5" value={f.currency} onChange={set("currency")} /><input type="date" value={f.date_from} onChange={set("date_from")} title="From" /><input type="date" value={f.date_to} onChange={set("date_to")} title="To" />
        <input placeholder="Min total" size="8" value={f.min_total} onChange={set("min_total")} /><input placeholder="Max total" size="8" value={f.max_total} onChange={set("max_total")} /></div>
      <Err error={error} />
      <table><thead><tr><th>Number</th><th>Date</th><th>Supplier</th><th>Customer</th><th>Total</th><th>Status</th><th>Why</th></tr></thead><tbody>
        {res.items.map((i) => (<tr key={i.id} className="clickable" onClick={() => go(`#/doc/${i.document_id}`)}><td>{i.invoice_number || <em className="muted">—</em>}</td><td>{i.invoice_date || "—"}</td><td>{i.supplier_name || "—"}</td>
          <td>{i.customer_name || "—"}</td><td className="num">{money(i.total, i.currency)}</td><td><Badge status={i.status} /></td><td className="small muted">{(i.review_reasons || []).slice(0, 3).join(", ")}</td></tr>))}
        {!res.items.length && <tr><td colSpan="7" className="muted center">Nothing here.</td></tr>}</tbody></table></div>);
}

/* ---------------------------------------------------------------- Search */
function Search({ go }) {
  const [q, setQ] = useState(""); const [mode, setMode] = useState("hybrid"); const [res, setRes] = useState(null); const [error, setError] = useState(null); const [loading, setLoading] = useState(false);
  const run = async (e) => { e?.preventDefault(); if (!q.trim()) return; setLoading(true); setError(null); try { setRes(await api.search({ q, mode, limit: 30 })); } catch (x) { setError(x); } finally { setLoading(false); } };
  return (
    <div><h2>Search</h2>
      <form className="filters" onSubmit={run}><input style={{ flex: 1 }} autoFocus placeholder="Invoice number, supplier, customer, text… or describe what you need" value={q} onChange={(e) => setQ(e.target.value)} />
        <select value={mode} onChange={(e) => setMode(e.target.value)}><option value="hybrid">Hybrid</option><option value="keyword">Keyword</option><option value="semantic">Semantic</option></select>
        <button className="btn primary">{loading ? "…" : "Search"}</button></form>
      <Err error={error} />
      {res && <p className="muted">{res.results.length} result(s) · {res.mode}</p>}
      {res?.results.map((r) => (<div key={r.chunk_id} className="result clickable" onClick={() => go(`#/doc/${r.document_id}`)}>
        <div className="row-between"><b>{r.invoice_number ? `Invoice ${r.invoice_number}` : r.filename}</b><span className="muted small">{r.kind === "page" ? `page ${r.page_no} text` : "invoice"} · score {r.score}</span></div>
        <div className="small">{r.supplier_name && <>{r.supplier_name} · </>}{r.total != null && <>{money(r.total, r.currency)} · </>}<span className="muted">{r.filename}</span> {r.invoice_status && <Badge status={r.invoice_status} />}</div>
        <div className="snippet">{r.snippet}</div></div>))}
    </div>);
}

/* ---------------------------------------------------------------- shell */
export default function App() {
  const [hash, setHash] = useState(window.location.hash || "#/");
  useEffect(() => { const h = () => setHash(window.location.hash || "#/"); window.addEventListener("hashchange", h); return () => window.removeEventListener("hashchange", h); }, []);
  const go = (h) => { window.location.hash = h; };
  const m = hash.match(/^#\/doc\/(\d+)/);
  let view;
  if (m) view = <DocumentView id={m[1]} go={go} />;
  else if (hash.startsWith("#/review")) view = <Invoices go={go} reviewOnly />;
  else if (hash.startsWith("#/invoices")) view = <Invoices go={go} />;
  else if (hash.startsWith("#/search")) view = <Search go={go} />;
  else view = <Dashboard go={go} />;
  const nav = (h, label) => <a href={h} className={(hash === h || (h === "#/" && !m && hash === "#/")) ? "active" : ""}>{label}</a>;
  return (<div><header><span className="brand">Invoice Intelligence</span><nav>{nav("#/", "Upload & documents")}{nav("#/review", "Review queue")}{nav("#/invoices", "Invoices")}{nav("#/search", "Search")}</nav></header><main>{view}</main></div>);
}
