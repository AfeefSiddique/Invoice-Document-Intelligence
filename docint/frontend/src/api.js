const KEY = import.meta.env.VITE_API_KEY;
const headers = () => (KEY ? { "X-API-Key": KEY } : {});

async function req(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { ...headers(), ...(opts.headers || {}) } });
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch {}
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.status === 204 ? null : res.json();
}
const qs = (o) => { const p = new URLSearchParams(); Object.entries(o).forEach(([k, v]) => v !== "" && v != null && p.set(k, v)); return p.toString(); };

export const api = {
  stats: () => req("/api/stats"),
  documents: (p = {}) => req(`/api/documents?${qs(p)}`),
  document: (id) => req(`/api/documents/${id}`),
  page: (id, n) => req(`/api/documents/${id}/pages/${n}`),
  upload: (files) => { const f = new FormData(); [...files].forEach((x) => f.append("files", x)); return req("/api/documents", { method: "POST", body: f }); },
  reprocess: (id, force = false) => req(`/api/documents/${id}/reprocess?force=${force}`, { method: "POST" }),
  reprocessFailed: () => req("/api/documents/reprocess-failed", { method: "POST" }),
  remove: (id) => req(`/api/documents/${id}`, { method: "DELETE" }),
  invoices: (p = {}) => req(`/api/invoices?${qs(p)}`),
  patchInvoice: (id, body) => req(`/api/invoices/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  approve: (id) => req(`/api/invoices/${id}/approve`, { method: "POST" }),
  search: (p) => req(`/api/search?${qs(p)}`),
  fileUrl: (id) => `/api/documents/${id}/file`,
  csvUrl: "/api/invoices/export.csv",
};
