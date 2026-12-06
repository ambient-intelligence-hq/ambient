"""Search viewer for an Ambient video index: type a query, see the moments with
their captions, metadata, ranking signals and the clip itself.

A tiny proxy in front of the Ambient API (no CORS needed, the API key stays
server-side):

    uv run --no-project --with fastapi --with uvicorn --with httpx \
        python evals/fineart/viewer.py --api http://127.0.0.1:8097 --port 8098

Each search embeds the query once (a fraction of a cent).
"""
from __future__ import annotations

import argparse
import os

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

API = os.environ.get("AMBIENT_BASE_URL", "http://127.0.0.1:8097").rstrip("/")
KEY = os.environ.get("AMBIENT_API_KEY", "dev-token")
app = FastAPI()


async def _api(method: str, path: str, **kw):
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.request(method, f"{API}{path}", headers={"x-api-key": KEY}, **kw)
        try:
            return JSONResponse(r.json(), status_code=r.status_code)
        except ValueError:
            return JSONResponse({"error": r.text[:500]}, status_code=r.status_code)


@app.get("/api/collections")
async def collections():
    return await _api("GET", "/v1/collections")


@app.get("/api/videos")
async def videos(collection: str):
    return await _api("GET", f"/v1/collections/{collection}/videos")


@app.post("/api/search")
async def search(request: Request):
    return await _api("POST", "/v1/search", json=await request.json())


@app.get("/api/moment")
async def moment(id: str):
    return await _api("GET", "/v1/moments", params={"id": id})


@app.get("/video/{video_id}")
async def video(video_id: str, request: Request):
    """Stream the source video with Range support so the player can seek."""
    headers = {"x-api-key": KEY}
    if request.headers.get("range"):
        headers["range"] = request.headers["range"]
    client = httpx.AsyncClient(timeout=None)
    req = client.build_request("GET", f"{API}/v1/files/{video_id}/content", headers=headers)
    r = await client.send(req, stream=True)
    keep = {k: v for k, v in r.headers.items()
            if k.lower() in ("content-type", "content-length", "content-range", "accept-ranges")}

    async def body():
        try:
            async for chunk in r.aiter_bytes():
                yield chunk
        finally:
            await r.aclose()
            await client.aclose()

    return StreamingResponse(body(), status_code=r.status_code, headers=keep)


@app.get("/", response_class=HTMLResponse)
async def page():
    return PAGE


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Index search viewer</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--ink:#1f1f1d;--muted:#6b6a64;--line:#e4e2db;--accent:#2b5fd9;--chip:#eef1f8;--good:#1d7a4f}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:14px 20px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;max-width:1200px;margin:0 auto}
input,select,button{font:inherit;border:1px solid var(--line);border-radius:8px;padding:8px 10px;background:#fff;color:var(--ink)}
input[type=text]{flex:1;min-width:260px}button{background:var(--ink);color:#fff;border-color:var(--ink);cursor:pointer}
button.ghost{background:#fff;color:var(--ink)}
.stats{max-width:1200px;margin:6px auto 0;color:var(--muted);font-size:13px}
main{max-width:1200px;margin:18px auto;padding:0 20px;display:grid;gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;display:grid;grid-template-columns:minmax(0,420px) minmax(0,1fr);overflow:hidden}
@media (max-width:820px){.card{grid-template-columns:1fr}}
video{width:100%;background:#000;display:block;aspect-ratio:4/3}
.vid{position:relative}.rank{position:absolute;top:8px;left:8px;background:rgba(0,0,0,.65);color:#fff;border-radius:6px;padding:2px 8px;font-size:13px}
.body{padding:14px 16px;display:flex;flex-direction:column;gap:8px;min-width:0}
.label{font-weight:600;font-size:16px}.cap{color:#33322e}
.chips{display:flex;flex-wrap:wrap;gap:6px}.chip{background:var(--chip);border-radius:6px;padding:2px 8px;font-size:12.5px;color:#2d3a5a}
.chip.t{background:#eaf5ee;color:var(--good)}
.why{font-size:12.5px;color:var(--muted);font-family:ui-monospace,Menlo,monospace}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.mid{font-family:ui-monospace,Menlo,monospace;font-size:12px;color:var(--muted);word-break:break-all}
details{font-size:13.5px}summary{cursor:pointer;color:var(--accent)}
.seg{padding:6px 0;border-top:1px dashed var(--line)}.seg b{font-weight:600}
.empty{color:var(--muted);text-align:center;padding:40px}
.err{color:#a3261b}
</style></head><body>
<header><div class="bar">
  <select id="col" title="Collection"></select>
  <input id="q" type="text" placeholder="Search moments, e.g. closing a zip bag" autofocus>
  <select id="camera"><option value="">Any camera</option></select>
  <select id="task"><option value="">Any task</option></select>
  <select id="k"><option>5</option><option selected>10</option><option>20</option></select>
  <label class="row" style="font-size:13px;color:var(--muted)"><input id="rerank" type="checkbox"> rerank</label>
  <button id="go">Search</button>
</div><div class="stats" id="stats"></div></header>
<main id="out"><div class="empty">Type a query and press Enter.</div></main>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=t=>{t=+t;const m=Math.floor(t/60),s=(t%60).toFixed(1).padStart(4,"0");return `${m}:${s}`};
async function j(url,opt){const r=await fetch(url,opt);const d=await r.json();if(!r.ok)throw new Error(d?.detail?.error?.message||d.error||r.status);return d}
async function loadCollections(){
  const d=await j("/api/collections");const cols=d.data.filter(c=>c.counts.files>0);
  $("#col").innerHTML=cols.map(c=>`<option value="${c.id}">${esc(c.name)} · ${c.counts.indexed}/${c.counts.files} indexed</option>`).join("");
  await loadFacets();
}
async function loadFacets(){
  const id=$("#col").value; if(!id)return;
  const d=await j(`/api/videos?collection=${id}`);const cams=new Set(),tasks=new Set();
  d.data.forEach(v=>{if(v.metadata.camera)cams.add(v.metadata.camera);if(v.metadata.task)tasks.add(v.metadata.task)});
  $("#camera").innerHTML='<option value="">Any camera</option>'+[...cams].sort().map(c=>`<option>${esc(c)}</option>`).join("");
  $("#task").innerHTML='<option value="">Any task</option>'+[...tasks].sort().map(t=>`<option>${esc(t)}</option>`).join("");
  const ready=d.data.filter(v=>v.index_status==="ready").length;
  $("#stats").textContent=`${ready} of ${d.data.length} videos indexed in this collection. Results only cover indexed videos.`;
}
function bindClip(v,start,end){
  v.addEventListener("loadedmetadata",()=>{v.currentTime=start},{once:true});
  v.addEventListener("timeupdate",()=>{if(v.currentTime>=end){v.pause();v.currentTime=start}});
  v.addEventListener("play",()=>{if(v.currentTime<start-0.2||v.currentTime>=end)v.currentTime=start});
}
async function run(){
  const q=$("#q").value.trim(); if(!q)return;
  const filter={}; if($("#camera").value)filter.camera=$("#camera").value; if($("#task").value)filter.task=$("#task").value;
  const body={query:q,collection_id:$("#col").value,k:+$("#k").value,filter:Object.keys(filter).length?filter:null,rerank:$("#rerank").checked};
  $("#out").innerHTML='<div class="empty">Searching…</div>';const t0=performance.now();
  let d;try{d=await j("/api/search",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify(body)})}
  catch(e){$("#out").innerHTML=`<div class="empty err">${esc(e.message)}</div>`;return}
  const ms=Math.round(performance.now()-t0);
  $("#stats").textContent=`${d.data.length} moments in ${ms} ms`+(d.pending_files?` · ${d.pending_files} videos still indexing`:"");
  if(!d.data.length){$("#out").innerHTML='<div class="empty">No moments found.</div>';return}
  $("#out").innerHTML=d.data.map((m,i)=>{
    const md=m.metadata||{}, why=Object.entries(m.why||{}).map(([k,v])=>`${k}=${v}`).join("  ");
    const chips=[["task",md.task],["episode",md.episode_index],["camera",md.camera],["dataset",md.dataset]].filter(x=>x[1]!=null)
      .map(([k,v])=>`<span class="chip ${k==="task"?"t":""}">${k}: ${esc(v)}</span>`).join("");
    return `<article class="card">
      <div class="vid"><span class="rank">#${i+1} · ${fmt(m.start)}–${fmt(m.end)}</span>
        <video preload="metadata" controls muted playsinline data-s="${m.start}" data-e="${m.end}" src="/video/${m.video_id}#t=${m.start},${m.end}"></video></div>
      <div class="body"><div class="label">${esc(m.label||"(no label)")}</div>
        <div class="cap">${esc(m.caption||"")}</div>
        ${m.transcript_snippet?`<div class="cap"><i>Speech:</i> ${esc(m.transcript_snippet)}</div>`:""}
        <div class="chips">${chips}<span class="chip">${(m.end-m.start).toFixed(1)} s</span></div>
        <div class="why">score ${(+m.score).toFixed(4)} · ${esc(why)}</div>
        <div class="mid">${esc(m.moment_id)}</div>
        <details data-id="${esc(m.moment_id)}"><summary>Segments and neighbours</summary><div class="more">Loading…</div></details>
      </div></article>`}).join("");
  document.querySelectorAll("video").forEach(v=>bindClip(v,+v.dataset.s,+v.dataset.e));
  document.querySelectorAll("details").forEach(dt=>dt.addEventListener("toggle",async()=>{
    if(!dt.open||dt.dataset.done)return;dt.dataset.done=1;
    try{const m=await j(`/api/moment?id=${encodeURIComponent(dt.dataset.id)}`);
      dt.querySelector(".more").innerHTML=m.segments.map(s=>`<div class="seg"><b>${fmt(s.start)}–${fmt(s.end)}</b> ${esc(s.label||"")}<br>${esc(s.caption||"")}</div>`).join("")
        +`<div class="seg mid">prev: ${esc(m.prev_moment_id||"—")}<br>next: ${esc(m.next_moment_id||"—")}</div>`}
    catch(e){dt.querySelector(".more").innerHTML=`<span class="err">${esc(e.message)}</span>`}}));
}
$("#go").onclick=run;$("#q").addEventListener("keydown",e=>{if(e.key==="Enter")run()});$("#col").onchange=loadFacets;
loadCollections().catch(e=>$("#stats").innerHTML=`<span class="err">${esc(e.message)}</span>`);
</script></body></html>"""


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default=API)
    ap.add_argument("--port", type=int, default=8098)
    a = ap.parse_args()
    API = a.api.rstrip("/")
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")
