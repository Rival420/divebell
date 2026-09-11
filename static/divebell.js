/*
 * Divebell client.
 *
 * Everything that leaves the browser goes through the Flask proxy, and every
 * exchange it performs comes back with the full wire record. That record is
 * the spine of this file: the probe, the builder, the history, the repeater
 * and the intruder are all views onto the same list of exchanges.
 */
"use strict";

const $  = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const PROTOCOL = window.PROTOCOL_VERSION || "2025-06-18";

/* Headers that requests and urllib3 recompute on every send. Carrying them
 * into an editable request only invites a stale Content-Length. */
const SEED_SKIP = new Set(["content-length", "connection", "accept-encoding"]);

function esc(s){
  return String(s).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
}
function el(tag, cls, text){
  const n = document.createElement(tag);
  if(cls) n.className = cls;
  if(text !== undefined) n.textContent = text;
  return n;
}
function bytes(n){
  if(n === undefined || n === null) return "-";
  if(n < 1024) return n + " B";
  if(n < 1024 * 1024) return (n / 1024).toFixed(1) + " kB";
  return (n / 1048576).toFixed(1) + " MB";
}
function clock(d){
  return d.toTimeString().slice(0, 8) + "." +
         String(d.getMilliseconds()).padStart(3, "0");
}
function statusClass(s){
  if(!s) return "s0";
  return "s" + String(s)[0];
}

/* JSON syntax highlight, no dependencies. */
function highlight(obj){
  const json = typeof obj === "string" ? obj : JSON.stringify(obj, null, 2);
  return String(json).replace(
    /("(\\.|[^"\\])*")(\s*:)?|\b(true|false)\b|\bnull\b|-?\d+(\.\d+)?([eE][+-]?\d+)?/g,
    (m, str, _c, colon, bool) => {
      if(str !== undefined){
        return colon ? `<span class="tok-key">${esc(str)}</span>${colon}`
                     : `<span class="tok-str">${esc(str)}</span>`;
      }
      if(bool !== undefined) return `<span class="tok-bool">${m}</span>`;
      if(m === "null") return `<span class="tok-null">null</span>`;
      return `<span class="tok-num">${m}</span>`;
    });
}

async function post(path, body){
  const res = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  return res.json();
}

/* ===================================================================== *
 * wire rendering: the actual HTTP text, both directions
 * ===================================================================== */
function rawRequestText(w){
  if(!w) return "(no request)";
  let path = w.url, host = "";
  try{
    const u = new URL(w.url);
    path = u.pathname + u.search;
    host = u.host;
  }catch(e){ /* leave the url as-is */ }
  const h = w.headers || {};
  const lines = [`${w.method} ${path} HTTP/1.1`];
  // urllib3 adds Host at send time, so it is absent from the prepared headers.
  if(host && !Object.keys(h).some(k => k.toLowerCase() === "host"))
    lines.push(`Host: ${host}`);
  for(const [k, v] of Object.entries(h)) lines.push(`${k}: ${v}`);
  return lines.join("\n") + "\n\n" + (w.body || "");
}
function rawResponseText(w, err){
  if(!w) return err ? "(no response: " + err + ")" : "(no response)";
  const lines = [`HTTP/1.1 ${w.status} ${w.reason || ""}`.trim()];
  for(const [k, v] of Object.entries(w.headers || {})) lines.push(`${k}: ${v}`);
  return lines.join("\n") + "\n\n" + (w.body || "");
}
function curlFor(ex){
  const w = ex && ex.wire && ex.wire.request;
  if(!w) return "";
  const q = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
  const parts = [`curl -i -X ${w.method || "POST"} ` + q(w.url)];
  for(const [k, v] of Object.entries(redactHeaders(w.headers))){
    if(k.toLowerCase() === "content-length") continue;
    parts.push("  -H " + q(`${k}: ${v}`));
  }
  parts.push("  --data-raw " + q(w.body || ""));
  return parts.join(" \\\n");
}

const wireMode = {req: "pretty", res: "pretty"};

/*
 * Render one exchange as a Request | Response split. Used by history, by the
 * repeater's response pane and by the intruder's result inspector, so there is
 * exactly one place that decides how an exchange looks.
 */
function exchangePanel(host, ex, opts){
  opts = opts || {};
  host.innerHTML = "";
  if(!ex){
    host.appendChild(el("div", "empty", opts.placeholder || "nothing selected"));
    return;
  }
  const split = el("div", "split");
  split.style.flex = "1";
  split.appendChild(halfPane("req", ex, opts));
  const right = halfPane("res", ex, opts);
  right.style.borderLeft = "1px solid var(--line)";
  split.appendChild(right);
  host.appendChild(split);
}

function halfPane(which, ex, opts){
  const pane = el("div", "pane");
  pane.style.flex = "1";

  const head = el("div", "pane-head");
  head.appendChild(el("span", "t", which === "req" ? "Request" : "Response"));

  if(which === "res"){
    const w = ex.wire && ex.wire.response;
    const meta = el("span", statusClass(ex.status),
      ex.error ? "transport error"
               : `${ex.status} ${(w && w.reason) || ""}`.trim());
    head.appendChild(meta);
    head.appendChild(el("span", "", `${ex.elapsed_ms} ms`));
    head.appendChild(el("span", "", bytes(w && w.bytes)));
    if(ex.stream_truncated)
      head.appendChild(el("span", "trunc", "stream still open, read capped"));
  }else if(opts.actions){
    for(const [label, fn] of opts.actions){
      const b = el("button", "small", label);
      b.onclick = () => fn(ex);
      head.appendChild(b);
    }
  }

  head.appendChild(el("span", "spacer"));
  const seg = el("div", "seg");
  // A buffered SSE response answered with one frame but may have carried
  // several. The progress notifications are part of what the server said.
  const many = which === "res" && (ex.frames || []).length > 1;
  for(const m of (many ? ["pretty", "frames", "raw"] : ["pretty", "raw"])){
    const b = el("button", wireMode[which] === m ? "on" : "", m);
    b.onclick = () => {
      wireMode[which] = m;
      const body = pane.querySelector(".pane-body");
      body.innerHTML = paneContent(which, ex);
      [...seg.children].forEach(c => c.classList.toggle("on", c.textContent === m));
    };
    seg.appendChild(b);
  }
  head.appendChild(seg);
  pane.appendChild(head);

  const body = el("div", "pane-body");
  body.innerHTML = paneContent(which, ex);
  pane.appendChild(body);
  return pane;
}

function paneContent(which, ex){
  const w = ex.wire || {};
  if(which === "res" && wireMode.res === "frames") return framesList(ex.frames || []);
  if(wireMode[which] === "raw"){
    const text = which === "req" ? rawRequestText(w.request)
                                 : rawResponseText(w.response, ex.error);
    return `<pre style="white-space:pre-wrap">${esc(text)}</pre>`;
  }
  if(which === "req"){
    const payload = ex.request !== undefined && ex.request !== null
      ? ex.request
      : (w.request && w.request.body) || "";
    if(payload === ""){
      // GET, DELETE, HEAD and OPTIONS carry no body. Say so, rather than
      // showing a blank pane.
      const m = (w.request && w.request.method) || "request";
      return `<pre><span class="tok-null">no body (${esc(m)}). See raw for the request line.</span></pre>`;
    }
    return `<pre>${highlight(payload)}</pre>`;
  }
  if(ex.error) return `<pre style="white-space:pre-wrap"><span class="tok-null">${esc(ex.error)}</span></pre>`;
  const payload = ex.response !== undefined && ex.response !== null
    ? ex.response
    : {"_empty": "no body (202/204)"};
  return `<pre>${highlight(payload)}</pre>`;
}

/* Every SSE frame the response carried, in the order it arrived. */
function framesList(frames){
  if(!frames.length) return `<pre><span class="tok-null">no frames</span></pre>`;
  return `<div class="frames">` + frames.map(f => {
    if(f.kind === "comment")
      return `<div class="fr">${f.seq}. <b>keep-alive</b> ${esc(f.raw || "")}</div>`;
    const label = f.method || (f.payload && f.payload.error ? "error"
                : f.payload && f.payload.result ? "result" : f.type || "frame");
    return `<div class="fr">${f.seq}. <b>${esc(label)}</b>
      <div style="margin-top:4px">${f.payload ? highlight(f.payload) : esc(f.raw || "")}</div>
    </div>`;
  }).join("") + `</div>`;
}

/* ===================================================================== *
 * history: every exchange lands here
 * ===================================================================== */
const HIST_MAX = 500;
let history = [];
let histSeq = 0;
let histSel = null;

function record(ex, label){
  const e = Object.assign({}, ex, {
    id: ++histSeq,
    at: new Date(),
    label: label || ex.method || "(raw)",
  });
  history.push(e);
  if(history.length > HIST_MAX) history.shift();
  $("#histn").textContent = history.length;
  renderHistory();
  return e;
}

function renderHistory(){
  const tb = $("#histtable").querySelector("tbody");
  tb.innerHTML = "";
  for(const e of [...history].reverse()){
    const tr = el("tr");
    if(e.id === histSel) tr.className = "sel";
    tr.appendChild(el("td", "num", "#" + e.id));
    tr.appendChild(el("td", "num", clock(e.at)));
    tr.appendChild(el("td", "meth", e.label));
    tr.appendChild(el("td", statusClass(e.status), e.error ? "ERR" : e.status));
    tr.appendChild(el("td", "num", e.elapsed_ms));
    tr.appendChild(el("td", "num", bytes(e.wire && e.wire.response && e.wire.response.bytes)));
    tr.onclick = () => selectExchange(e.id);
    tb.appendChild(tr);
  }
  $("#histmeta").textContent = history.length
    ? `${history.length} exchange${history.length === 1 ? "" : "s"}` : "";
}

function byId(id){ return history.find(e => e.id === id) || null; }

function labelPath(url){
  try{ return new URL(url).pathname; }catch(e){ return url; }
}

function selectExchange(id){
  histSel = id;
  renderHistory();
  exchangePanel($("#histdetail"), byId(id), {
    placeholder: "select an exchange",
    actions: [
      ["to repeater", ex => { newSlot(ex); showView("repeater"); }],
      ["to intruder", ex => { seedIntruder(ex); showView("intruder"); }],
    ],
  });
}

/* ===================================================================== *
 * views
 * ===================================================================== */
function showView(name){
  $$("nav.views button").forEach(b => b.classList.toggle("on", b.dataset.view === name));
  $$(".view").forEach(v => v.classList.toggle("on", v.id === "view-" + name));
}

/* ===================================================================== *
 * probe
 * ===================================================================== */
let sessionId = null;

/*
 * Dialect selection. A revision implies its era, so one control carries both.
 * `auto` defers to whatever the detection ladder found for this origin. The
 * spec asks clients to cache that determination per origin, and this is where
 * it lives.
 */
const detected = {};                        // origin -> {era, version, notes}

function originOf(url){
  try{ return new URL(url).origin; }catch(e){ return url; }
}
function dialectChoice(){
  const opt = $("#dialect").selectedOptions[0];
  return {value: $("#dialect").value, era: opt ? (opt.dataset.era || "") : ""};
}
/* What will actually go on the wire right now. */
function activeDialect(){
  const choice = dialectChoice();
  if(choice.value !== "auto") return {era: choice.era, protocol: choice.value};
  const found = detected[originOf($("#url").value.trim())];
  return found ? {era: found.era, protocol: found.version}
               : {era: "auto", protocol: null};
}
function proto(){
  const p = activeDialect().protocol;
  return p === null || p === undefined ? PROTOCOL : p;
}

function ctx(){
  const d = activeDialect();
  return {
    url: $("#url").value.trim(),
    headers: headersWithSession(),
    verify: $("#verify").checked,
    era: d.era,
    protocol: d.protocol,
    claim_capabilities: $("#claimcaps").checked,
  };
}
/*
 * Header layering. The held credential belongs on every request that is meant
 * to be authenticated, including the handshake. That is why this is separate
 * from the session id the handshake itself produces.
 */
/*
 * How the held credential is written onto a request. Not every server speaks
 * OAuth: plenty take a static API key in a header of their own choosing, or a
 * token in an Authorization scheme other than Bearer.
 */
function credential(){
  const value = $("#au-token") ? $("#au-token").value.trim() : "";
  if(!value) return null;
  const scheme = $("#au-scheme") ? $("#au-scheme").value : "bearer";
  const name = (($("#au-header") && $("#au-header").value) || "X-Api-Key").trim();
  if(scheme === "header") return {scheme, header: name || "X-Api-Key", value};
  if(scheme === "raw")    return {scheme, header: "Authorization", value};
  return {scheme: "bearer", header: "Authorization", value: "Bearer " + value};
}

function withAuth(h){
  if(!($("#au-use") && $("#au-use").checked)) return h;
  const cred = credential();
  if(!cred) return h;
  // Anything the operator typed by hand into the Headers box wins.
  const already = new RegExp("^" + cred.header.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") +
                             "\\s*:", "im");
  if(already.test(h)) return h;
  return (h.trim() ? h.trim() + "\n" : "") + `${cred.header}: ${cred.value}`;
}
function headersWithSession(){
  let h = withAuth($("#headers").value);
  if(sessionId && !/mcp-session-id\s*:/i.test(h))
    h = (h.trim() ? h.trim() + "\n" : "") + "Mcp-Session-Id: " + sessionId;
  return h;
}
function initParams(){
  return {
    protocolVersion: proto() || PROTOCOL,
    capabilities: claimedCaps(),
    clientInfo: {name: "Divebell", version: "1.0"},
  };
}
/*
 * Only offer `roots`/`sampling` when the operator asks for it. Divebell has no
 * way to answer a server that takes the offer up, and the server then blocks
 * until it times out, so claiming them by default hangs targets.
 */
function claimedCaps(){
  return $("#claimcaps").checked ? {roots: {listChanged: true}, sampling: {}} : {};
}

/* The stateless era carries version, identity and capabilities per request. */
function metaBlock(){
  return {
    "io.modelcontextprotocol/protocolVersion": proto() || PROTOCOL,
    "io.modelcontextprotocol/clientInfo": {name: "Divebell", version: "1.0"},
    "io.modelcontextprotocol/clientCapabilities": claimedCaps(),
  };
}

/* ---- the era chip reflects what detection concluded for this origin ---- */
function rememberEra(url, found){
  if(!found || !found.era) return;
  detected[found.origin || originOf(url)] = {
    era: found.era, version: found.version, notes: found.notes || [],
  };
  renderEra();
}
function forgetEra(url){
  delete detected[originOf(url)];
  renderEra();
}

function renderEra(){
  const chip = $("#era");
  const choice = dialectChoice();
  const found = detected[originOf($("#url").value.trim())];
  chip.className = "era";

  if(choice.value !== "auto"){
    chip.classList.add(choice.era === "modern" ? "modern" : "legacy");
    chip.textContent = `forced ${choice.era}`;
    chip.title = found
      ? `Detection said ${found.era}${found.version ? " " + found.version : ""}, but you pinned this.`
      : "Dialect pinned by hand. Detection is not consulted.";
    return;
  }
  if(!found){
    chip.textContent = "era ?";
    chip.title = "Not yet detected. Hit detect, or Descend will work it out.";
    return;
  }
  chip.classList.add(found.era === "http+sse" ? "httpsse"
                   : found.era === "unknown" ? "unknown" : found.era);
  chip.textContent = found.version ? `${found.era} ${found.version}` : found.era;
  chip.title = (found.notes || []).join("\n") || "detected";
}

/* Name a JSON-RPC error code rather than leaving the reader a bare integer. */
function errName(code){
  const n = (window.ERROR_NAMES || {})[String(code)];
  return n ? `${code} ${n}` : String(code);
}
function needUrl(){
  if(!$("#url").value.trim()){ alert("Set an endpoint URL first."); return true; }
  return false;
}
function busy(on){
  const b = $("#descend");
  b.disabled = on;
  b.innerHTML = on ? '<span class="spin"></span> descending…' : "Descend";
}

async function raw(method, params, notification, extraHeaders){
  if(needUrl()) return null;
  const c = ctx();
  if(extraHeaders && Object.keys(extraHeaders).length){
    const lines = Object.entries(extraHeaders).map(([k, v]) => `${k}: ${v}`).join("\n");
    c.headers = (c.headers.trim() ? c.headers.trim() + "\n" : "") + lines;
  }
  const r = await post("/api/rpc", {
    url: c.url, method, params: params ?? null,
    headers: c.headers, verify: c.verify, notification: !!notification,
    era: c.era, protocol: c.protocol, claim_capabilities: c.claim_capabilities,
  });
  absorbDetection(c.url, r.detection);
  if(r.session_id) sessionId = r.session_id;
  const e = record(r, method);
  if(/\/list$/.test(method)) captureList(method, r.response);
  renderSingle(method, e);
  return e;
}

/*
 * Detection exchanges are real requests, so they belong in history like any
 * other. The verdict is cached per origin, which is what the spec asks of a
 * dual-era client.
 */
function absorbDetection(url, found){
  if(!found) return;
  for(const e of (found.exchanges || [])) record(e, `${e.method || "GET"} (detect)`);
  rememberEra(url, found);
}

async function detect(){
  if(needUrl()) return null;
  const c = ctx();
  const b = $("#detect");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span>';
  try{
    const found = await post("/api/detect", {
      url: c.url, headers: withAuth($("#headers").value), verify: c.verify,
      claim_capabilities: c.claim_capabilities,
    });
    absorbDetection(c.url, found);
    renderDetection(found);
    return found;
  }finally{
    b.disabled = false;
    b.textContent = "detect";
  }
}

function renderDetection(found){
  $("#empty")?.remove();
  $("#out").innerHTML = header("Era detection") + eraLine(found) + trailBlock(found);
}

function eraLine(found){
  const bad = found.era === "unknown";
  return `<div class="status">
    <span class="dot ${bad ? "err" : "ok"}"></span>
    <span class="code">${esc(found.era)}</span>
    ${found.version ? `<span class="meta">${esc(found.version)}</span>` : ""}
    <span class="meta">${(found.exchanges || []).length} probe${(found.exchanges || []).length === 1 ? "" : "s"}</span>
  </div>`;
}

function trailBlock(found){
  const notes = found.notes || [];
  if(!notes.length) return "";
  return `<details class="trail" open><summary>how it decided</summary>
    <ol>${notes.map(n => `<li>${esc(n)}</li>`).join("")}</ol></details>`;
}

/*
 * -32022 hands back the versions the server will accept. Offer them as
 * one-click switches rather than making the operator retype one.
 */
function versionOffer(steps){
  for(const s of steps){
    const err = s && s.response && s.response.error;
    if(!err || err.code !== -32022) continue;
    const supported = ((err.data || {}).supported || []).map(String);
    if(!supported.length) continue;
    const buttons = supported
      .map(v => `<button class="small" data-switch="${esc(v)}">switch to ${esc(v)}</button>`)
      .join("");
    return `<div class="offer">
      <p>The server rejected <code>${esc(s.protocol || proto())}</code> and named what it
         will accept. Switching re-runs the enumeration in the matching dialect.</p>
      <div class="row">${buttons}</div></div>`;
  }
  return "";
}

/* A 401 or 403 is the start of the discovery chain, not a dead end. */
function challengeOffer(steps){
  const hit = steps.find(s => s.status === 401 || s.status === 403);
  if(!hit) return "";
  const challenge = (hit.headers || {})["WWW-Authenticate"];
  return `<div class="offer">
    <p>The server answered <code>HTTP ${hit.status}</code> on
       <code>${esc(hit.step || hit.method || "a call")}</code>.
       ${challenge ? "Its challenge names where the authorization metadata lives."
                   : "It sent no <code>WWW-Authenticate</code> header to work from."}</p>
    <div class="row"><button class="small" data-auth="1">map the auth chain</button></div>
  </div>`;
}

async function probe(){
  if(needUrl()) return;
  sessionId = null;
  resetCatalog();
  busy(true);
  try{
    const c = ctx();
    const r = await post("/api/probe", {
      url: c.url, headers: withAuth($("#headers").value), verify: c.verify,
      era: c.era, protocol: c.protocol, claim_capabilities: c.claim_capabilities,
    });
    if(r.session_id) sessionId = r.session_id;
    absorbDetection(c.url, r.detection);
    renderProbe(r);
  }catch(e){
    renderError(e);
  }finally{
    busy(false);
  }
}

function statusLine(r){
  const ok = r.ok && !r.error;
  const sid = r.session_id ? `<span class="sid">session ${esc(r.session_id)}</span>` : "";
  const err = r.error ? `<span style="color:var(--err)">${esc(r.error)}</span>` : "";
  return `<div class="status">
    <span class="dot ${ok ? "ok" : "err"}"></span>
    <span class="code">HTTP ${r.status || "-"}</span>
    <span class="meta">${r.elapsed_ms || 0} ms</span>
    ${sid} ${err}
  </div>`;
}

function card(method, r, extraTag, exId){
  const isErr = !r.ok || r.error || (r.response && r.response.error);
  const tag = extraTag !== undefined ? extraTag
            : (r.error ? "transport error" : `HTTP ${r.status}`);
  const payload = r.error ? {error: r.error} : (r.response ?? {"_empty": "no body (202/204)"});
  const wire = exId ? `<button class="wirebtn" data-ex="${exId}">wire</button>` : "";
  return `<details class="card" open>
    <summary>
      <span class="chev">▸</span>
      <span class="method">${esc(method)}</span>
      ${wire}
      <span class="tag ${isErr ? "err" : "ok"}">${esc(tag)}</span>
    </summary>
    <div class="body"><pre>${highlight(payload)}</pre></div>
  </details>`;
}

function renderSingle(method, e){
  $("#empty")?.remove();
  $("#out").innerHTML = header("Single call") + statusLine(e) + card(method, e, undefined, e.id);
}

function renderProbe(r){
  $("#empty")?.remove();
  if(r.error){ renderError(r.error); return; }
  const si = r.server_info || {};
  const name = si.name ? `${esc(si.name)} ${esc(si.version || "")}` : "unknown server";
  const steps = r.steps || [];
  const answered = steps.some(s => s.response && s.response.result);

  let html = header("Enumeration");
  html += `<div class="status">
    <span class="dot ${answered ? "ok" : "err"}"></span>
    <span class="code">${name}</span>
    <span class="meta">${esc(r.era || "?")} ${esc(r.protocol || "")}</span>
    ${r.session_id
      ? `<span class="sid">session ${esc(r.session_id)}</span>`
      : (r.era === "modern"
          ? '<span class="meta">stateless, no session by design</span>'
          : '<span class="meta">no session id returned</span>')}
  </div>`;
  html += versionOffer(steps);
  html += challengeOffer(steps);
  if(r.detection) html += trailBlock(r.detection);
  if(r.capabilities){
    html += `<details class="card"><summary><span class="chev">▸</span>
      <span class="method">capabilities</span></summary>
      <div class="body"><pre>${highlight(r.capabilities)}</pre></div></details>`;
  }
  for(const s of steps){
    captureList(s.step, s.response);
    // Record every round trip the server actually made, pages included.
    const pages = Array.isArray(s.page_exchanges) ? s.page_exchanges : [s];
    const ids = pages.map(p => record(p, s.step).id);
    const rpcErr = s.response && s.response.error;
    let tag;
    if(s.error) tag = "transport error";
    else if(rpcErr) tag = `HTTP ${s.status} · ${errName(rpcErr.code)}`;
    else if(s.advertised === false) tag = `HTTP ${s.status} · not advertised`;
    else tag = `HTTP ${s.status}`
             + (s.pages > 1 ? ` · ${s.pages} pages` : "")
             + (s.truncated ? ` · ${s.truncated}` : "");
    html += card(s.step, s, tag, ids[0]);
  }
  $("#out").innerHTML = html;
}

function renderError(msg){
  $("#empty")?.remove();
  $("#out").innerHTML = header("Error") +
    `<div class="status"><span class="dot err"></span>
     <span style="color:var(--err)">${esc(String(msg))}</span></div>`;
}
function header(title){
  return `<div class="toprow"><h2>${esc(title)}</h2><div class="spacer"></div>
    <button class="copy" id="copyout">copy JSON</button></div>`;
}

/* ===================================================================== *
 * builder: tools, resources and prompts share one form engine
 * ===================================================================== */
const METHODS = {
  tools:     {method: "tools/call",     verb: "Call", empty: "no tools"},
  resources: {method: "resources/read", verb: "Read", empty: "no resources"},
  prompts:   {method: "prompts/get",    verb: "Get",  empty: "no prompts"},
};
let catalog = {tools: [], resources: [], prompts: []};
let mode = "tools";
let argFields = [];

function resetCatalog(){
  catalog = {tools: [], resources: [], prompts: []};
  refreshTabs();
  fillPicker();
}

// Fold any listing response we happen to see into the catalog.
function captureList(method, resp){
  const res = resp && resp.result;
  if(!res) return;
  if(method === "tools/list" && Array.isArray(res.tools)){
    catalog.tools = res.tools.filter(t => t && typeof t.name === "string");
  }else if(method === "resources/list" && Array.isArray(res.resources)){
    mergeResources(res.resources.map(r => normResource(r, false)));
  }else if(method === "resources/templates/list" && Array.isArray(res.resourceTemplates)){
    mergeResources(res.resourceTemplates.map(r => normResource(r, true)));
  }else if(method === "prompts/list" && Array.isArray(res.prompts)){
    catalog.prompts = res.prompts.filter(p => p && typeof p.name === "string");
  }else{
    return;
  }
  refreshTabs();
  fillPicker();
}

function normResource(r, isTemplate){
  const tpl = r.uriTemplate || (isTemplate ? r.uri : null);
  return {
    kind: tpl ? "template" : "resource",
    uri: tpl ? null : (r.uri || null),
    uriTemplate: tpl,
    name: r.title || r.name || r.uri || tpl || "(unnamed)",
    description: r.description || "",
    mimeType: r.mimeType || "",
    vars: tpl ? templateVars(tpl) : [],
  };
}
function mergeResources(list){
  for(const r of list){
    const k = r.uri || r.uriTemplate;
    const i = catalog.resources.findIndex(x => (x.uri || x.uriTemplate) === k);
    if(i >= 0) catalog.resources[i] = r; else catalog.resources.push(r);
  }
}

/* --- RFC 6570 URI templates (levels 1 to 3, which is what MCP servers use) --- */
const TPL = /\{([+#./;?&]?)([^}]+)\}/g;

function templateVars(tpl){
  const out = [];
  for(const m of String(tpl).matchAll(TPL)){
    for(const raw of m[2].split(",")){
      const name = raw.replace(/[*:].*$/, "").trim();
      if(name && !out.some(v => v.name === name)) out.push({name, op: m[1]});
    }
  }
  return out;
}
function expandTemplate(tpl, values){
  return String(tpl).replace(TPL, (_m, op, list) => {
    const names = list.split(",").map(x => x.replace(/[*:].*$/, "").trim()).filter(Boolean);
    const have = names.filter(n => values[n] !== undefined && values[n] !== "");
    const enc = v => (op === "+" || op === "#") ? encodeURI(String(v))
                                                : encodeURIComponent(String(v));
    if(!have.length) return "";
    switch(op){
      case "?": return "?" + have.map(n => n + "=" + encodeURIComponent(values[n])).join("&");
      case "&": return "&" + have.map(n => n + "=" + encodeURIComponent(values[n])).join("&");
      case "#": return "#" + have.map(n => enc(values[n])).join(",");
      case ";": return have.map(n => ";" + n + "=" + encodeURIComponent(values[n])).join("");
      case ".":
      case "/": return have.map(n => op + enc(values[n])).join("");
      default:  return have.map(n => enc(values[n])).join(",");
    }
  });
}

/* ---- x-mcp-header ---------------------------------------------------- *
 * A modern server may designate tool parameters to be mirrored into
 * `Mcp-Param-{Name}` headers, and MUST reject a call whose headers disagree
 * with its body. Clients MUST honour the annotation, and MUST reject a tool
 * whose annotation breaks the rules. Hiding such a tool would hide evidence,
 * so Divebell flags it and still lets you fire.
 * ---------------------------------------------------------------------- */
const TCHAR = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;
const HEADER_SAFE = /^[\x21-\x7e](?:[\x20\x09\x21-\x7e]*[\x21-\x7e])?$/;
const COMPOSITION = new Set(["items", "prefixItems", "contains", "oneOf", "anyOf",
  "allOf", "not", "if", "then", "else", "$defs", "definitions",
  "additionalProperties", "patternProperties"]);

function headerValue(v){
  const text = v === true ? "true" : v === false ? "false" : String(v);
  const sentinel = text.startsWith("=?base64?") && text.endsWith("?=");
  if(text && HEADER_SAFE.test(text) && !sentinel) return text;
  const b = new TextEncoder().encode(text);
  return "=?base64?" + btoa(String.fromCharCode(...b)) + "?=";
}

/*
 * Collect every `x-mcp-header` in a tool schema and check it against the
 * constraints. `pure` tracks whether we are still on a chain of `properties`
 * keys. An annotation reached any other way is invalid by definition.
 */
function xMcpAnnotations(schema){
  const found = [], problems = [];
  const taken = new Set();

  const visit = (node, path, pure) => {
    if(!node || typeof node !== "object") return;
    if(Array.isArray(node)){ node.forEach(n => visit(n, path, false)); return; }

    if(Object.prototype.hasOwnProperty.call(node, "x-mcp-header")){
      const name = node["x-mcp-header"];
      const at = path.length ? path.join(".") : "(schema root)";
      const type = schemaType(node);
      if(!pure || !path.length)
        problems.push(`${at}: annotation is not on a plain properties chain`);
      else if(typeof name !== "string" || !name)
        problems.push(`${at}: x-mcp-header must be a non-empty string`);
      else if(!TCHAR.test(name))
        problems.push(`${at}: "${name}" is not a valid HTTP header token`);
      else if(taken.has(name.toLowerCase()))
        problems.push(`${at}: "${name}" duplicates another annotation`);
      else if(!["string", "integer", "boolean"].includes(type))
        problems.push(`${at}: only string, integer or boolean may be mirrored (this is ${type})`);
      else{
        taken.add(name.toLowerCase());
        found.push({path, name, type});
      }
    }

    for(const [key, value] of Object.entries(node)){
      if(key === "properties" && value && typeof value === "object" && !Array.isArray(value)){
        for(const [pk, pv] of Object.entries(value)) visit(pv, path.concat(pk), pure);
      }else if(COMPOSITION.has(key)){
        visit(value, path.concat(`<${key}>`), false);
      }
    }
  };
  visit(schema, [], true);
  return {found, problems};
}

function digPath(obj, path){
  let node = obj;
  for(const key of path){
    if(!node || typeof node !== "object") return undefined;
    node = node[key];
  }
  return node;
}

/* Build the Mcp-Param-* headers for one call. Absent values omit the header. */
function xMcpHeaders(annotations, args){
  const out = {};
  for(const a of annotations){
    const v = digPath(args, a.path);
    if(v === undefined || v === null) continue;
    out["Mcp-Param-" + a.name] = headerValue(v);
  }
  return out;
}

function setMode(m){ mode = m; refreshTabs(); fillPicker(); }
function refreshTabs(){
  for(const m of Object.keys(METHODS)){
    const b = $("#tab-" + m);
    b.classList.toggle("on", m === mode);
    const n = catalog[m].length;
    b.innerHTML = esc(m) + (n ? ` <span class="n">${n}</span>` : "");
  }
}
function keyOf(item){ return mode === "resources" ? (item.uri || item.uriTemplate) : item.name; }
function labelOf(item){
  if(mode !== "resources") return item.name;
  return (item.kind === "template" ? "⟨tpl⟩ " : "") + (item.uri || item.uriTemplate);
}
function selected(){ return catalog[mode].find(x => keyOf(x) === $("#pick").value) || null; }

function fillPicker(){
  const sel = $("#pick"), btn = $("#fire");
  const prev = sel.value;
  const items = catalog[mode];
  sel.innerHTML = "";
  btn.textContent = METHODS[mode].verb;
  if(!items.length){
    sel.innerHTML = `<option value="">${METHODS[mode].empty} loaded</option>`;
    sel.disabled = btn.disabled = true;
    $("#builderhint").hidden = false;
    renderBuilder();
    return;
  }
  for(const it of items){
    const o = document.createElement("option");
    o.value = keyOf(it);
    o.textContent = labelOf(it);
    sel.appendChild(o);
  }
  sel.disabled = btn.disabled = false;
  $("#builderhint").hidden = true;
  if(items.some(x => keyOf(x) === prev)) sel.value = prev;
  renderBuilder();
  fillStreamTools();
}

function renderBuilder(){
  const host = $("#args");
  host.innerHTML = "";
  argFields = [];
  $("#argerr").hidden = true;
  const it = selected();
  for(const id of ["#pickdesc", "#pickuri", "#pickmime"]) $(id).hidden = true;
  if(!it){ $("#builderactions").hidden = true; return; }

  $("#previewlabel").textContent = METHODS[mode].method + " params, as they will be sent";
  if(it.description){
    $("#pickdesc").hidden = false;
    $("#pickdesc").textContent = it.description;
  }

  if(mode === "tools"){
    const schema = it.inputSchema || it.input_schema || null;
    buildFromSchema(host, schema);
    annotationNotice(host, schema);
  }else if(mode === "resources"){
    $("#pickuri").hidden = false;
    $("#pickuri").textContent = it.uri || it.uriTemplate;
    if(it.mimeType){
      $("#pickmime").hidden = false;
      $("#pickmime").textContent = it.mimeType;
    }
    if(it.kind === "template"){
      if(!it.vars.length) host.appendChild(note("template declares no variables"));
      for(const v of it.vars)
        host.appendChild(buildField(v.name,
          {type: "string", description: "URI template variable"}, true));
    }else{
      host.appendChild(note("no parameters. Reads this URI directly"));
    }
  }else{
    const args = Array.isArray(it.arguments) ? it.arguments : [];
    if(!args.length) host.appendChild(note("no arguments"));
    for(const a of args)
      host.appendChild(buildField(a.name,
        {type: "string", description: a.description}, !!a.required));
  }
  $("#builderactions").hidden = false;
  updatePreview();
}

function annotationNotice(host, schema){
  if(!schema) return;
  const {found, problems} = xMcpAnnotations(schema);
  if(problems.length){
    const p = el("p", "warn");
    p.textContent = "A conformant client would reject this tool: " + problems.join("; ")
                  + ". Divebell still lets you call it.";
    host.appendChild(p);
  }
  if(found.length){
    const modern = activeDialect().era === "modern";
    const p = el("p", "warn");
    p.textContent = found.map(a => `${a.path.join(".")} becomes Mcp-Param-${a.name}`).join(", ")
      + (modern ? ". Mirrored into headers on send."
                : ". Only mirrored in the modern dialect.");
    host.appendChild(p);
  }
}

function buildFromSchema(host, schema){
  const props = schema && schema.properties && typeof schema.properties === "object"
              ? schema.properties : null;
  const required = Array.isArray(schema && schema.required) ? schema.required : [];
  if(!schema){ host.appendChild(rawArgsField()); return; }
  if(!props || !Object.keys(props).length){ host.appendChild(note("no arguments")); return; }
  for(const [key, sub] of Object.entries(props))
    host.appendChild(buildField(key, sub || {}, required.includes(key)));
}
function note(text){ return el("p", "noargs", text); }

/* JSON Schema `type` is sometimes a list, sometimes absent. Normalize. */
function schemaType(sub){
  let t = sub && sub.type;
  if(Array.isArray(t)) t = t.find(x => x !== "null") || "string";
  if(!t){
    if(sub && sub.properties) return "object";
    if(sub && sub.items) return "array";
    return "string";
  }
  return t;
}

function buildField(key, sub, req){
  const wrap = el("div", "arg");
  const type = schemaType(sub);
  const isEnum = Array.isArray(sub.enum) && sub.enum.length > 0;

  const lab = el("label");
  lab.appendChild(el("span", "nm", key));
  lab.appendChild(el("span", "ty", isEnum ? "enum" : type));
  if(req){
    const r = el("span", "req", "*");
    r.title = "required";
    lab.appendChild(r);
  }
  wrap.appendChild(lab);

  let element, kind = type;
  if(isEnum || type === "boolean"){
    // Both render as a picker. Lead with an empty option unless the schema
    // states a default. Otherwise a required flag like `force` would quietly
    // send the first value, which the user never picked.
    kind = "choice";
    element = document.createElement("select");
    if(sub.default === undefined) element.appendChild(opt("", req ? "choose one" : "unset"));
    else if(!req)                 element.appendChild(opt("", "unset"));
    for(const v of (isEnum ? sub.enum : [true, false]))
      element.appendChild(opt(JSON.stringify(v), typeof v === "string" ? v : String(v)));
    if(sub.default !== undefined) element.value = JSON.stringify(sub.default);
  }else if(type === "integer" || type === "number"){
    element = document.createElement("input");
    element.type = "number";
    element.step = type === "integer" ? "1" : "any";
    if(sub.minimum !== undefined) element.min = sub.minimum;
    if(sub.maximum !== undefined) element.max = sub.maximum;
    if(sub.default !== undefined) element.value = String(sub.default);
    element.placeholder = type;
  }else if(type === "object" || type === "array"){
    element = document.createElement("textarea");
    element.rows = 3;
    element.spellcheck = false;
    element.placeholder = type === "array" ? "[]" : "{}";
    if(sub.default !== undefined) element.value = JSON.stringify(sub.default, null, 1);
  }else{
    element = document.createElement("input");
    element.type = "text";
    element.spellcheck = false;
    if(sub.default !== undefined) element.value = String(sub.default);
    if(sub.format) element.placeholder = sub.format;
  }
  element.addEventListener("input", updatePreview);
  element.addEventListener("change", updatePreview);
  wrap.appendChild(element);

  if(sub.description) wrap.appendChild(el("p", "d", sub.description));
  argFields.push({key, type: kind, el: element, req, wrap});
  return wrap;
}

/* Escape hatch for tools that publish no inputSchema at all. */
function rawArgsField(){
  const wrap = el("div", "arg");
  const lab = el("label");
  lab.appendChild(el("span", "nm", "arguments"));
  lab.appendChild(el("span", "ty", "raw JSON, no schema published"));
  wrap.appendChild(lab);
  const t = document.createElement("textarea");
  t.rows = 4;
  t.spellcheck = false;
  t.placeholder = "{}";
  t.addEventListener("input", updatePreview);
  wrap.appendChild(t);
  argFields.push({key: null, type: "__raw__", el: t, req: false, wrap});
  return wrap;
}
function opt(value, text){
  const o = document.createElement("option");
  o.value = value;
  o.textContent = text;
  return o;
}

/*
 * Read the form into a plain object. `strict` turns required-field checks on.
 * The live preview stays quiet while you type. The send button does not.
 */
function collectArgs(strict){
  const args = {};
  const missing = [];
  for(const f of argFields) f.wrap.classList.remove("bad");

  for(const f of argFields){
    if(f.type === "__raw__"){
      const text = f.el.value.trim();
      if(!text) return {};
      let v;
      try{ v = JSON.parse(text); }
      catch(e){ return bad(f, "arguments: invalid JSON. " + e.message); }
      if(v === null || typeof v !== "object" || Array.isArray(v))
        return bad(f, "arguments must be a JSON object");
      return v;
    }
    const raw = f.el.value;
    if(raw === "" || raw === null){
      if(f.req){ missing.push(f.key); if(strict) f.wrap.classList.add("bad"); }
      continue;                       // omit rather than send an empty value
    }
    if(f.type === "choice"){
      try{ args[f.key] = JSON.parse(raw); }catch(e){ args[f.key] = raw; }
    }else if(f.type === "integer" || f.type === "number"){
      const n = Number(raw);
      if(!Number.isFinite(n)) return bad(f, f.key + ": not a number");
      if(f.type === "integer" && !Number.isInteger(n))
        return bad(f, f.key + ": expected an integer");
      args[f.key] = n;
    }else if(f.type === "object" || f.type === "array"){
      let v;
      try{ v = JSON.parse(raw); }
      catch(e){ return bad(f, f.key + ": invalid JSON. " + e.message); }
      args[f.key] = v;
    }else{
      args[f.key] = raw;
    }
  }
  if(strict && missing.length) throw new Error("missing required: " + missing.join(", "));
  return args;
}
function bad(f, message){ f.wrap.classList.add("bad"); throw new Error(message); }

function buildParams(strict){
  const it = selected();
  if(mode === "resources"){
    if(it.kind !== "template") return {uri: it.uri};
    return {uri: expandTemplate(it.uriTemplate, collectArgs(strict))};
  }
  return {name: it.name, arguments: collectArgs(strict)};
}

function updatePreview(){
  if(!selected()) return;
  const out = $("#previewbody");
  try{
    out.innerHTML = highlight(buildParams(false));
    $("#argerr").hidden = true;
  }catch(e){
    out.innerHTML = `<span class="tok-null">${esc(e.message)}</span>`;
  }
}

async function fire(){
  if(needUrl()) return;
  if(!selected()){ alert("Enumerate first. Hit Descend."); return; }
  let params;
  try{ params = buildParams(true); }
  catch(e){
    $("#argerr").hidden = false;
    $("#argerr").textContent = e.message;
    return;
  }
  $("#argerr").hidden = true;
  let extra;
  if(mode === "tools" && activeDialect().era === "modern"){
    const schema = selected().inputSchema || selected().input_schema || null;
    if(schema)
      extra = xMcpHeaders(xMcpAnnotations(schema).found, params.arguments || {});
  }

  const b = $("#fire");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span> sending…';
  try{ await raw(METHODS[mode].method, params, false, extra); }
  finally{ b.disabled = false; b.textContent = METHODS[mode].verb; }
}

/* The repeater and intruder start from a real message, so it has to be shaped
 * for whichever era is active, including the _meta block a modern server
 * requires. */
function builderBody(){
  const params = buildParams(false);
  if(activeDialect().era === "modern") params._meta = metaBlock();
  return JSON.stringify(
    {jsonrpc: "2.0", id: crypto.randomUUID(), method: METHODS[mode].method, params},
    null, 2);
}

/* ===================================================================== *
 * repeater
 * ===================================================================== */
let slots = [];
let slotSeq = 0;
let slotSel = null;

function seedHeaders(h){
  return Object.entries(h || {})
    .filter(([k]) => !SEED_SKIP.has(k.toLowerCase()))
    .map(([k, v]) => `${k}: ${v}`).join("\n");
}

function newSlot(ex){
  const w = (ex && ex.wire && ex.wire.request) || null;
  const s = {
    id: ++slotSeq,
    name: (ex && ex.label) || (ex && ex.method) || "request",
    httpMethod: (w && w.method) || "POST",
    url: w ? w.url : $("#url").value.trim(),
    headers: w ? seedHeaders(w.headers) : headersWithSession(),
    body: w ? w.body : "",
    result: null,
  };
  slots.push(s);
  slotSel = s.id;
  renderSlots();
  loadSlot();
  return s;
}
function currentSlot(){ return slots.find(s => s.id === slotSel) || null; }

function renderSlots(){
  const bar = $("#slotbar");
  bar.innerHTML = "";
  for(const s of slots){
    const b = el("button", "slot" + (s.id === slotSel ? " on" : ""), `${s.id}. ${s.name}`);
    b.onclick = () => { saveSlot(); slotSel = s.id; renderSlots(); loadSlot(); };
    bar.appendChild(b);
  }
  const add = el("button", "add", "+");
  add.title = "new empty request";
  add.onclick = () => { saveSlot(); newSlot(null); };
  bar.appendChild(add);
}

function saveSlot(){
  const s = currentSlot();
  if(!s) return;
  s.httpMethod = $("#rep-method").value;
  s.url = $("#rep-url").value;
  s.headers = $("#rep-headers").value;
  s.body = $("#rep-body").value;
}
function loadSlot(){
  const s = currentSlot();
  $("#rep-method").value = s ? s.httpMethod : "POST";
  $("#rep-url").value = s ? s.url : "";
  $("#rep-headers").value = s ? s.headers : "";
  $("#rep-body").value = s ? s.body : "";
  markBodyless();
  exchangePanel($("#rep-response"), s && s.result,
    {placeholder: "send the request to see the response"});
}

/* GET, DELETE, HEAD and OPTIONS carry no body. Say so, rather than dropping
 * it silently. */
const BODYLESS = new Set(["GET", "HEAD", "DELETE", "OPTIONS"]);
function markBodyless(){
  $("#rep-bodynote").hidden = !BODYLESS.has($("#rep-method").value);
}

async function repSend(){
  saveSlot();
  const s = currentSlot();
  if(!s || !s.url.trim()){ alert("This tab has no URL."); return; }
  const b = $("#rep-send");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span>';
  try{
    const r = await post("/api/replay", {
      url: s.url, http_method: s.httpMethod, headers: s.headers, body: s.body,
      verify: $("#verify").checked, protocol: activeDialect().protocol,
    });
    s.result = record(r, r.method || `${s.httpMethod} ${labelPath(s.url)}`);
    if(r.session_id) sessionId = r.session_id;
    loadSlot();
  }finally{
    b.disabled = false;
    b.textContent = "Send";
  }
}

/* ===================================================================== *
 * intruder
 * ===================================================================== */
const MARK = "§";
let attack = {running: false, abort: false, rows: [], seq: 0, sel: null};

/* Split a marked body into the payload-free text plus the positions to fill. */
function parsePositions(text){
  const positions = [];
  let out = "", i = 0;
  for(;;){
    const a = text.indexOf(MARK, i);
    if(a < 0){ out += text.slice(i); break; }
    const b = text.indexOf(MARK, a + 1);
    if(b < 0){ out += text.slice(i); break; }
    out += text.slice(i, a);
    const value = text.slice(a + 1, b);
    positions.push({start: out.length, end: out.length + value.length, value});
    out += value;
    i = b + 1;
  }
  return {stripped: out, positions};
}
function applyPayloads(stripped, positions, values){
  let out = "", cur = 0;
  positions.forEach((p, i) => {
    out += stripped.slice(cur, p.start);
    out += values[i] !== undefined ? values[i] : p.value;
    cur = p.end;
  });
  return out + stripped.slice(cur);
}

/* Wrap every scalar under `params` in markers. Those are the values worth
 * fuzzing. */
function autoMark(bodyText){
  let doc;
  try{ doc = JSON.parse(bodyText); }
  catch(e){ alert("Body is not valid JSON, so values can't be found automatically."); return null; }

  const ser = (v, inParams, indent) => {
    const pad = "  ".repeat(indent), padIn = "  ".repeat(indent + 1);
    if(Array.isArray(v)){
      if(!v.length) return "[]";
      return "[\n" + v.map(x => padIn + ser(x, inParams, indent + 1)).join(",\n") + "\n" + pad + "]";
    }
    if(v && typeof v === "object"){
      const keys = Object.keys(v);
      if(!keys.length) return "{}";
      return "{\n" + keys.map(k =>
        padIn + JSON.stringify(k) + ": " +
        ser(v[k], inParams || k === "params", indent + 1)
      ).join(",\n") + "\n" + pad + "}";
    }
    const lit = JSON.stringify(v);
    if(!inParams || v === null) return lit;
    // Mark the value itself, inside the quotes for strings.
    return typeof v === "string" ? `"${MARK}${lit.slice(1, -1)}${MARK}"`
                                 : `${MARK}${lit}${MARK}`;
  };
  return ser(doc, false, 0);
}

function refreshPositions(){
  const {positions} = parsePositions($("#int-body").value);
  const p = $("#int-positions");
  p.innerHTML = positions.length
    ? `<b>${positions.length}</b> insertion point${positions.length === 1 ? "" : "s"}: ` +
      positions.map(x => esc(JSON.stringify(x.value))).join(", ")
    : `no insertion points. Wrap a value in ${MARK}…${MARK}`;
}

function seedIntruder(ex){
  const w = (ex && ex.wire && ex.wire.request) || null;
  $("#int-url").value = w ? w.url : $("#url").value.trim();
  $("#int-headers").value = w ? seedHeaders(w.headers) : headersWithSession();
  $("#int-body").value = w ? w.body : "";
  refreshPositions();
}

const PRESETS = {
  numbers:   () => Array.from({length: 51}, (_, i) => i),
  tools:     () => catalog.tools.map(t => t.name),
  uris:      () => catalog.resources.map(r => r.uri || r.uriTemplate),
  traversal: () => ["../", "../../etc/passwd", "..%2f..%2f", "file:///etc/passwd",
                    "/", "\\", "%00", "....//"],
  fuzz:      () => ["", " ", "null", "true", "0", "-1", "999999999999",
                    "1e400", '"', "{}", "[]", "'", "<script>", "${7*7}",
                    "{{7*7}}", "\\u0000", "A".repeat(2048)],
};

async function startAttack(){
  const url = $("#int-url").value.trim();
  if(!url){ alert("Set a URL."); return; }
  const {stripped, positions} = parsePositions($("#int-body").value);
  if(!positions.length){ alert(`Wrap at least one value in ${MARK}…${MARK}.`); return; }

  // Drop only trailing blank lines: an empty payload is a legitimate test case,
  // a trailing newline in the textarea is not.
  const payloads = $("#int-payloads").value.split("\n");
  while(payloads.length && payloads[payloads.length - 1] === "") payloads.pop();
  if(!payloads.length){ alert("Add some payloads."); return; }

  const jsonEscape = $("#int-escape").checked;
  const enc = p => jsonEscape ? JSON.stringify(String(p)).slice(1, -1) : String(p);
  const type = $("#int-type").value;

  const jobs = [];
  if(type === "sniper"){
    positions.forEach((_, i) => payloads.forEach(p => jobs.push({
      pos: i + 1, payload: p,
      body: applyPayloads(stripped, positions, positions.map((_, j) => j === i ? enc(p) : undefined)),
    })));
  }else{
    payloads.forEach(p => jobs.push({
      pos: "all", payload: p,
      body: applyPayloads(stripped, positions, positions.map(() => enc(p))),
    }));
  }

  attack = {running: true, abort: false, rows: [], seq: 0, sel: null};
  $("#inttable").querySelector("tbody").innerHTML = "";
  $("#int-detail").innerHTML = "";
  $("#int-start").disabled = true;
  $("#int-stop").disabled = false;

  const headers = $("#int-headers").value;
  const verify = $("#verify").checked;
  const grep = $("#int-grep").value;
  const delay = Math.max(0, Number($("#int-delay").value) || 0);
  const conc = Math.max(1, Math.min(16, Number($("#int-conc").value) || 4));

  let next = 0, done = 0;
  const worker = async () => {
    while(!attack.abort){
      const i = next++;
      if(i >= jobs.length) return;
      const job = jobs[i];
      if(delay) await new Promise(r => setTimeout(r, delay));
      let r;
      try{
        r = await post("/api/replay",
                       {url, headers, body: job.body, verify,
                        protocol: activeDialect().protocol});
      }catch(e){
        r = {ok: false, status: 0, elapsed_ms: 0, error: String(e), wire: null};
      }
      done++;
      addResult(job, r, grep);
      $("#int-fill").style.width = (done / jobs.length * 100) + "%";
      $("#int-meta").textContent = `${done}/${jobs.length}`;
    }
  };
  try{
    await Promise.all(Array.from({length: Math.min(conc, jobs.length)}, worker));
  }finally{
    attack.running = false;
    $("#int-start").disabled = false;
    $("#int-stop").disabled = true;
    $("#int-meta").textContent =
      `${done}/${jobs.length}` + (attack.abort ? " · stopped" : " · done");
  }
}

function rpcSummary(r){
  const resp = r && r.response;
  if(!resp || typeof resp !== "object") return "-";
  if(resp.error) return errName(resp.error.code ?? "?");
  if(resp.result){
    // A tool that reports failure in-band still returns result.isError.
    return resp.result.isError ? "isError" : "ok";
  }
  return "-";
}

function addResult(job, r, grep){
  const row = {
    n: ++attack.seq,
    pos: job.pos,
    payload: job.payload,
    status: r.status,
    error: r.error,
    rpc: rpcSummary(r),
    ms: r.elapsed_ms,
    bytes: r.wire && r.wire.response ? r.wire.response.bytes : null,
    grep: grep ? ((r.wire && r.wire.response && r.wire.response.body || "").includes(grep)) : null,
    ex: r,
  };
  attack.rows.push(row);

  const tr = el("tr");
  tr.appendChild(el("td", "num", row.n));
  tr.appendChild(el("td", "num", row.pos));
  tr.appendChild(el("td", "trunc", row.payload));
  tr.appendChild(el("td", statusClass(row.status), row.error ? "ERR" : row.status));
  tr.appendChild(el("td", /^-\d/.test(row.rpc) || row.rpc === "isError" ? "s4" : "", row.rpc));
  tr.appendChild(el("td", "num", row.ms));
  tr.appendChild(el("td", "num", bytes(row.bytes)));
  tr.appendChild(el("td", row.grep ? "flag" : "num", row.grep === null ? "" : (row.grep ? "✓" : "")));
  tr.onclick = () => {
    attack.sel = row.n;
    [...$("#inttable").querySelectorAll("tbody tr")].forEach(x => x.classList.remove("sel"));
    tr.classList.add("sel");
    exchangePanel($("#int-detail"), row.ex, {
      actions: [["to repeater", ex => { newSlot(ex); showView("repeater"); }]],
    });
  };
  $("#inttable").querySelector("tbody").appendChild(tr);
}

function download(name, text){
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], {type: "application/json"}));
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

/* ===================================================================== *
 * stream: watching a channel while it is open
 * ===================================================================== */
/*
 * The proxy reports a live request as NDJSON: one JSON object per line, so a
 * frame becomes visible here the moment it lands upstream rather than when the
 * response finishes. Aborting the fetch closes the socket at the far end too.
 */
let live = {abort: null, frames: [], seq: 0, started: 0, open: false, sel: null};

async function* ndjsonLines(response){
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for(;;){
    const {value, done} = await reader.read();
    if(done) break;
    buffer += decoder.decode(value, {stream: true});
    let cut;
    while((cut = buffer.indexOf("\n")) >= 0){
      const line = buffer.slice(0, cut).trim();
      buffer = buffer.slice(cut + 1);
      if(line) yield JSON.parse(line);
    }
  }
  if(buffer.trim()) yield JSON.parse(buffer.trim());
}

function streamState(text, cls){
  const el = $("#st-state");
  el.className = cls || "meta";
  el.textContent = text;
}

function streamRequest(){
  const c = ctx();
  const mode = $("#st-mode").value;
  const base = {
    url: c.url, headers: c.headers, verify: c.verify,
    era: c.era, protocol: c.protocol, claim_capabilities: c.claim_capabilities,
    session_id: sessionId,
    max_seconds: Number($("#st-max").value) || 120,
    idle_seconds: Number($("#st-idle").value) || 60,
  };

  if(mode === "get") return {...base, http_method: "GET"};

  if(mode === "listen"){
    const notifications = {};
    if($("#st-tools").checked) notifications.toolsListChanged = true;
    if($("#st-prompts").checked) notifications.promptsListChanged = true;
    if($("#st-resources").checked) notifications.resourcesListChanged = true;
    const uris = $("#st-uris").value.split("\n").map(x => x.trim()).filter(Boolean);
    if(uris.length) notifications.resourceSubscriptions = uris;
    return {...base, method: "subscriptions/listen", params: {notifications}};
  }

  if(mode === "call"){
    const name = $("#st-tool").value;
    if(!name) throw new Error("No tool selected. Enumerate the server first.");
    let args;
    try{ args = JSON.parse($("#st-args").value || "{}"); }
    catch(e){ throw new Error("arguments is not valid JSON: " + e.message); }
    const params = {name, arguments: args};
    // A server MUST NOT send progress notifications for a request that did not
    // ask for them, so the token is the entire opt-in.
    if($("#st-progress").checked)
      params._meta = {progressToken: "divebell-" + Date.now()};
    return {...base, method: "tools/call", params};
  }

  return {...base, http_method: "POST", body: $("#st-body").value};
}

async function openStream(){
  if(needUrl()) return;
  if(live.open) return;

  let body;
  try{ body = streamRequest(); }
  catch(e){ alert(e.message); return; }

  live = {abort: new AbortController(), frames: [], seq: 0,
          started: Date.now(), open: true, sel: null};
  $("#sttable").querySelector("tbody").innerHTML = "";
  $("#st-detail").innerHTML = "";
  $("#st-open").disabled = true;
  $("#st-stop").disabled = false;
  $("#st-fill").style.width = "0%";
  streamState("connecting…", "live");

  let opened = null, filed = false;
  const budget = (body.max_seconds || 120) * 1000;
  const tick = setInterval(() => {
    if(!live.open) return;
    const pct = Math.min(100, (Date.now() - live.started) / budget * 100);
    $("#st-fill").style.width = pct + "%";
  }, 250);

  try{
    const res = await fetch("/api/stream", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
      signal: live.abort.signal,
    });
    for await (const ev of ndjsonLines(res)){
      if(ev.t === "start"){ opened = ev; }
      else if(ev.t === "open"){
        opened = {...opened, ...ev};
        streamState(ev.streaming ? `live · HTTP ${ev.status}`
                                 : `HTTP ${ev.status} · not a stream`, "live");
      }
      else if(ev.t === "frame" || ev.t === "comment") addFrame(ev);
      else if(ev.t === "close"){
        streamState(`closed · ${ev.reason} · ${ev.frames} frames`, "meta");
        recordStream(opened, ev);
        filed = true;
      }
      else if(ev.t === "error"){
        streamState("error · " + ev.message, "");
        $("#st-state").style.color = "var(--err)";
      }
    }
  }catch(e){
    if(e.name === "AbortError") streamState(`stopped by you · ${live.frames.length} frames`, "meta");
    else streamState("transport error · " + e.message, "");
  }finally{
    // Stopping by hand kills the fetch before any `close` event arrives, so
    // file the transcript here rather than losing what was already watched.
    if(!filed && opened){
      recordStream(opened, {
        reason: live.abort ? "stopped by operator" : "connection ended",
        frames: live.frames.filter(f => f.t === "frame").length,
        bytes: live.frames.reduce((n, f) => n + (f.raw || "").length, 0),
        ms: Date.now() - live.started,
      });
    }
    clearInterval(tick);
    live.open = false;
    live.abort = null;
    $("#st-open").disabled = false;
    $("#st-stop").disabled = true;
    $("#st-fill").style.width = "0%";
  }
}

function addFrame(ev){
  const isComment = ev.t === "comment";
  if(isComment && !$("#st-keepalives").checked){
    live.seq = ev.seq;              // still counted, just not listed
    $("#streamn").textContent = live.frames.length;
    return;
  }
  live.frames.push(ev);
  live.seq = ev.seq;
  $("#streamn").textContent = live.frames.length;

  const kind = isComment ? "comment" : (ev.type || "other");
  const tr = el("tr", isComment ? "comment" : "");
  tr.appendChild(el("td", "num", ev.seq));
  tr.appendChild(el("td", "num", Math.round(ev.ms)));
  tr.appendChild(el("td", "kind-" + kind, kind));
  tr.appendChild(el("td", "trunc", frameSummary(ev, isComment)));
  tr.appendChild(el("td", "num", bytes((ev.raw || "").length)));
  tr.onclick = () => {
    [...$("#sttable").querySelectorAll("tbody tr")].forEach(x => x.classList.remove("sel"));
    tr.classList.add("sel");
    showFrame(ev);
  };
  const body = $("#sttable").querySelector("tbody");
  body.appendChild(tr);
  if($("#st-follow").checked) tr.scrollIntoView({block: "nearest"});
}

/* One line that says what a frame actually was. */
function frameSummary(ev, isComment){
  if(isComment) return "keep-alive";
  const p = ev.payload;
  if(!p) return ev.raw ? ev.raw.slice(0, 120) : "(unparsed)";
  if(ev.method === "notifications/progress"){
    const q = p.params || {};
    const of = q.total !== undefined ? ` / ${q.total}` : "";
    return `progress ${q.progress}${of}${q.message ? ": " + q.message : ""}`;
  }
  if(ev.method) return ev.method;
  if(p.error) return `error ${errName(p.error.code)}: ${p.error.message || ""}`;
  if(p.result) return "result";
  return "(no method)";
}

function showFrame(ev){
  const host = $("#st-detail");
  host.innerHTML = "";
  const head = el("div", "pane-head");
  head.appendChild(el("span", "t", `Frame ${ev.seq}`));
  head.appendChild(el("span", "", `+${Math.round(ev.ms)} ms`));
  if(ev.method) head.appendChild(el("span", "", ev.method));
  host.appendChild(head);
  const pane = el("div", "pane-body");
  pane.innerHTML = ev.payload
    ? `<pre>${highlight(ev.payload)}</pre>`
    : `<pre style="white-space:pre-wrap">${esc(ev.raw || "")}</pre>`;
  host.appendChild(pane);
}

/* When the channel closes, file the whole thing in History as one exchange. */
function recordStream(opened, closing){
  if(!opened) return;
  const req = opened.request || {};
  const text = live.frames.map(f => `data: ${f.raw}`).join("\n\n");
  record({
    ok: (opened.status || 0) < 400,
    status: opened.status || 0,
    elapsed_ms: closing.ms,
    error: null,
    request: opened.payload || null,
    response: (live.frames.filter(f => f.type === "response").pop() || {}).payload || null,
    frames: live.frames.map(f => ({
      seq: f.seq, kind: f.t === "comment" ? "comment" : "frame",
      type: f.type, method: f.method, raw: f.raw, payload: f.payload,
    })),
    stream_truncated: /budget/.test(closing.reason || ""),
    wire: {
      request: req,
      response: {
        status: opened.status || 0, reason: opened.reason || "",
        headers: opened.headers || {}, body: text,
        bytes: closing.bytes || 0, truncated: false,
      },
    },
  }, `${opened.payload?.method || req.method || "stream"} ⋯`);
}

function streamModeChanged(){
  const mode = $("#st-mode").value;
  $("#st-listen-opts").hidden = mode !== "listen";
  $("#st-call-opts").hidden = mode !== "call";
  $("#st-raw-opts").hidden = mode !== "raw";
  if(mode === "call") fillStreamTools();
}
function fillStreamTools(){
  const sel = $("#st-tool");
  const prev = sel.value;
  sel.innerHTML = "";
  for(const t of catalog.tools) sel.appendChild(opt(t.name, t.name));
  if(!catalog.tools.length) sel.appendChild(opt("", "enumerate first"));
  if(catalog.tools.some(t => t.name === prev)) sel.value = prev;
}

/* ===================================================================== *
 * auth: discovery first, credentials afterwards
 * ===================================================================== */
/*
 * The token lives in this closure and nowhere else: not in localStorage, not
 * in the proxy, not in an export. A page reload loses it, which is the right
 * trade for a credential you did not have to store.
 */
let auth = {
  discovery: null,
  token: null,
  refresh: null,
  pkce: null,
  issuer: null,
  issAdvertised: false,
};

function authTarget(){
  const c = ctx();
  return {url: c.url, headers: $("#headers").value, verify: c.verify,
          era: c.era === "auto" ? "legacy" : c.era, protocol: c.protocol};
}
function authState(text){ $("#au-state").textContent = text; }
function authOut(html){ $("#au-out").innerHTML = html; }

function primaryAS(){
  const list = (auth.discovery || {}).authorization_servers || [];
  return list.find(a => a.metadata) || null;
}

/* ---- 1. discovery ---- */
async function discoverAuth(){
  if(needUrl()) return;
  const b = $("#au-discover");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span> mapping…';
  authState("walking the chain…");
  try{
    const found = await post("/api/auth/discover", authTarget());
    auth.discovery = found;
    for(const e of (found.exchanges || [])) record(e, `${e.method || "GET"} (auth)`);

    const as = primaryAS();
    if(as){
      auth.issuer = as.issuer;
      auth.issAdvertised = !!(as.metadata || {}).authorization_response_iss_parameter_supported;
    }
    // Seed the scope box from the challenge, then from the metadata. Least
    // privilege first, which is the order the spec asks for.
    const bearer = (found.challenges || []).find(c => c.scheme.toLowerCase() === "bearer");
    const scope = (bearer && bearer.params.scope)
      || ((found.protected_resource_metadata || {}).scopes_supported || []).join(" ");
    if(scope && !$("#au-scope").value) $("#au-scope").value = scope;

    $("#authn").textContent = (found.findings || []).length || "0";
    authState(`HTTP ${found.status} · ${(found.findings || []).length} findings`);
    authOut(renderChain(found) + renderFindings(found.findings));
  }finally{
    b.disabled = false;
    b.textContent = "Map the auth chain";
  }
}

function kv(pairs){
  const rows = pairs.filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(
      Array.isArray(v) ? v.join(", ") : String(v))}</dd>`).join("");
  return rows ? `<dl class="kv">${rows}</dl>` : "";
}

function renderChain(d){
  let html = `<div class="sect">the chain</div><div class="chain">`;

  const bearer = (d.challenges || []).find(c => c.scheme.toLowerCase() === "bearer");
  html += `<div class="node"><div class="h">1 · challenge</div>
    ${kv([["status", d.status],
          ["scheme", bearer ? bearer.scheme : (d.challenges || []).map(c => c.scheme).join(", ") || "none"],
          ...(bearer ? Object.entries(bearer.params) : [])])}</div>`;

  const prm = d.protected_resource_metadata;
  html += `<div class="node"><div class="h">2 · protected resource metadata</div>`;
  if(prm){
    html += `<div class="u">${esc(d.protected_resource_metadata_url)}</div>` + kv([
      ["resource", prm.resource],
      ["authorization_servers", prm.authorization_servers],
      ["scopes_supported", prm.scopes_supported],
      ["bearer_methods_supported", prm.bearer_methods_supported],
      ["resource_documentation", prm.resource_documentation],
    ]);
  }else{
    html += `<p class="hint" style="margin:0">nothing served. RFC 9728 is mandatory for MCP servers</p>`;
  }
  html += `</div>`;

  for(const a of (d.authorization_servers || [])){
    const m = a.metadata;
    html += `<div class="node"><div class="h">3 · authorization server</div>
      <div class="u">${esc(a.issuer)}</div>`;
    html += m ? kv([
      ["metadata", a.metadata_url],
      ["issuer", m.issuer],
      ["authorization_endpoint", m.authorization_endpoint],
      ["token_endpoint", m.token_endpoint],
      ["registration_endpoint", m.registration_endpoint],
      ["jwks_uri", m.jwks_uri],
      ["scopes_supported", m.scopes_supported],
      ["grant_types_supported", m.grant_types_supported],
      ["code_challenge_methods_supported", m.code_challenge_methods_supported],
      ["iss in authorization response", m.authorization_response_iss_parameter_supported],
      ["token_endpoint_auth_methods_supported", m.token_endpoint_auth_methods_supported],
    ]) : `<p class="hint" style="margin:0">no metadata document found</p>`;
    html += `</div>`;
  }
  return html + `</div>`;
}

function renderFindings(findings){
  if(!findings || !findings.length)
    return `<div class="sect">findings</div>
      <div class="chain"><p class="hint" style="margin:0">Nothing to report against the
      checks Divebell knows how to make.</p></div>`;
  return `<div class="sect">findings</div>` + findings.map(f => `
    <div class="find ${esc(f.level)}">
      <div class="lv">${esc(f.level)}</div>
      <h4>${esc(f.title)}</h4>
      <p>${esc(f.detail)}</p>
    </div>`).join("");
}

/* ---- 2. client registration ---- */
async function registerClient(){
  const as = primaryAS();
  const endpoint = as && as.metadata && as.metadata.registration_endpoint;
  if(!endpoint){ alert("No registration_endpoint. Map the auth chain first."); return; }
  const env = await post("/api/auth/register", {
    registration_endpoint: endpoint,
    redirect_uris: [redirectUri()],
    scope: $("#au-scope").value,
    verify: $("#verify").checked,
  });
  record(env, "POST /register (auth)");
  const body = env.response || {};
  if(body.client_id){
    $("#au-client").value = body.client_id;
    authState(`registered as ${body.client_id}`);
  }else{
    authState(`registration failed, HTTP ${env.status}`);
    alert("Registration failed: " + JSON.stringify(body).slice(0, 300));
  }
}

function redirectUri(){ return location.origin + "/callback"; }

/* ---- 3. the authorization code flow ---- */
async function startPkce(){
  const as = primaryAS();
  if(!as || !as.metadata){ alert("Map the auth chain first."); return; }
  const clientId = $("#au-client").value.trim();
  if(!clientId){ alert("Set a client_id, or register dynamically."); return; }

  const c = ctx();
  auth.pkce = await post("/api/auth/pkce", {url: c.url});

  const query = new URLSearchParams({
    response_type: "code",
    client_id: clientId,
    redirect_uri: redirectUri(),
    state: auth.pkce.state,
    code_challenge: auth.pkce.code_challenge,
    code_challenge_method: "S256",
    // RFC 8707: name the resource the token is for, whether or not the
    // authorization server claims to support it.
    resource: auth.pkce.resource,
  });
  const scope = $("#au-scope").value.trim();
  if(scope) query.set("scope", scope);

  const url = as.metadata.authorization_endpoint + "?" + query.toString();
  const win = window.open(url, "divebell-oauth", "width=560,height=720");
  if(!win){ alert("The authorization window was blocked. Allow popups for this page."); return; }
  authState("waiting for the authorization server…");
}

window.addEventListener("message", async ev => {
  if(ev.origin !== location.origin) return;
  const d = ev.data;
  if(!d || d.source !== "divebell-oauth") return;

  if(d.error){
    authState(`authorization refused: ${d.error}`);
    return;
  }
  if(!auth.pkce || d.state !== auth.pkce.state){
    authState("state mismatch. The response does not belong to this flow");
    alert("state did not match. The authorization response was discarded.");
    return;
  }

  const as = primaryAS();
  authState("redeeming the code…");
  const env = await post("/api/auth/token", {
    token_endpoint: as.metadata.token_endpoint,
    client_id: $("#au-client").value.trim(),
    code: d.code,
    redirect_uri: redirectUri(),
    code_verifier: auth.pkce.code_verifier,
    resource: auth.pkce.resource,
    scope: $("#au-scope").value.trim(),
    returned_iss: d.iss ?? null,
    expected_issuer: auth.issuer,
    iss_advertised: auth.issAdvertised,
    verify: $("#verify").checked,
  });
  record(env, "POST /token (auth)");

  const check = env.iss_check || {};
  if(!check.ok){
    authState("iss validation failed, token discarded");
    authOut(renderFindings([{
      level: "high", title: "RFC 9207 issuer validation failed",
      detail: check.reason + ". The authorization code was not redeemed for use.",
    }]) + $("#au-out").innerHTML);
    return;
  }

  const body = env.response || {};
  if(!body.access_token){
    authState(`token endpoint returned HTTP ${env.status}`);
    alert("No access_token: " + JSON.stringify(body).slice(0, 300));
    return;
  }
  auth.token = body.access_token;
  auth.refresh = body.refresh_token || null;
  $("#au-token").value = auth.token;
  $("#au-scheme").value = "bearer";      // OAuth always yields a bearer token
  schemeChanged();
  $("#au-use").checked = true;
  authState(`token held · scope ${body.scope || "(unstated)"}` +
            (body.expires_in ? ` · expires in ${body.expires_in}s` : ""));
});

/* ---- 4. checks ---- */
async function runAuthChecks(){
  if(needUrl()) return;
  const token = $("#au-token").value.trim();
  const foreign = $("#au-foreign").value.trim();
  if($("#au-query").checked && token &&
     !confirm("This sends a real credential in a URL. It will be written to the " +
              "target's access logs and any proxy in between. Continue?")) return;

  const b = $("#au-check");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span> checking…';
  authState("running checks…");
  try{
    const out = await post("/api/auth/checks", {
      ...authTarget(), token, foreign_token: foreign,
      scheme: $("#au-scheme").value,
      header_name: $("#au-header").value.trim() || "X-Api-Key",
      allow_query_token: $("#au-query").checked,
    });
    for(const r of out.results) record(r.exchange, `${r.check} (check)`);
    const failed = out.results.filter(r => !r.pass).length;
    $("#authn").textContent = (out.findings || []).length || "0";
    authState(`${out.results.length} checks · ${failed} failed`);
    authOut(renderChecks(out.results) + renderFindings(out.findings));
  }finally{
    b.disabled = false;
    b.textContent = "Run checks";
  }
}

function renderChecks(results){
  return `<div class="sect">checks</div>` + results.map(r => `
    <div class="ck ${r.pass ? "pass" : "fail"}">
      <span class="v">${r.pass ? "pass" : "fail"}</span>
      <span>${esc(r.check)}</span>
      <span class="m">HTTP ${r.status} · ${r.accepted ? "accepted" : "refused"}</span>
    </div>`).join("");
}

/* Show the header that will be sent, with the value masked. Guessing wrong
 * about how a credential is carried is the most likely reason a request 401s,
 * so the answer should be visible rather than inferred. */
function schemeChanged(){
  const scheme = $("#au-scheme").value;
  $("#au-headerrow").hidden = scheme !== "header";
  const cred = credential();
  const hint = $("#au-preview");
  if(!cred){
    hint.textContent = scheme === "raw"
      ? "Write the whole value, for example \"Token abc123\" or \"ApiKey abc123\"."
      : "";
    return;
  }
  const shown = cred.value.length > 14
    ? cred.value.slice(0, 10) + "\u2026" + cred.value.slice(-4)
    : cred.value;
  hint.textContent = `Sends  ${cred.header}: ${shown}`;
}

/* Redact credentials from anything that leaves the page. */
const SECRET_HEADERS = new Set(["authorization", "cookie", "set-cookie",
                                "proxy-authorization", "x-api-key", "api-key",
                                "x-auth-token"]);
function redactHeaders(headers){
  // Whatever header the operator chose to carry the credential is a secret too,
  // even if its name is one Divebell has never seen before.
  const chosen = $("#au-header") ? $("#au-header").value.trim().toLowerCase() : "";
  const out = {};
  for(const [k, v] of Object.entries(headers || {})){
    const key = k.toLowerCase();
    out[k] = (SECRET_HEADERS.has(key) || (chosen && key === chosen))
      ? "[redacted by Divebell]" : v;
  }
  return out;
}

/* ===================================================================== *
 * scan: enumerate, then report what is wrong with what came back
 * ===================================================================== */
let scan = {result: null, evidence: []};

async function runScan(){
  if(needUrl()) return;
  const c = ctx();
  const passive = $("#sc-passive").checked;
  const selected = $$(".sc-check").filter(b => b.checked).map(b => b.value);

  const b = $("#sc-run");
  b.disabled = true;
  b.innerHTML = '<span class="spin"></span> scanning…';
  $("#sc-state").textContent = "enumerating…";
  try{
    const out = await post("/api/scan", {
      url: c.url, headers: withAuth($("#headers").value), verify: c.verify,
      era: c.era, protocol: c.protocol, claim_capabilities: c.claim_capabilities,
      active: !passive, checks: selected,
      // so the unauth probe knows which header to take off
      credential_headers: credential() ? [credential().header] : [],
    });
    if(out.error){ $("#sc-state").textContent = out.error; return; }

    scan.result = out;
    // Every exchange the scan made lands in History, and each finding keeps a
    // handle on the ones that produced it, so you can open the evidence.
    scan.evidence = (out.exchanges || []).map(
      e => record(e, `${e.method || e.step || "probe"} (scan)`).id);
    if(out.detection) rememberEra(c.url, out.detection);

    const n = (out.findings || []).length;
    $("#scann").textContent = n;
    $("#sc-state").textContent =
      `${out.era} ${out.protocol} · ${n} findings · ${(out.exchanges || []).length} requests`;
    renderTally(out.counts);
    $("#sc-out").innerHTML = renderScanFindings(out.findings);
    $("#sc-coverage").innerHTML = renderCoverage(out.checks);
  }finally{
    b.disabled = false;
    b.textContent = "Scan this target";
  }
}

function renderTally(counts){
  const box = $("#sc-tally");
  box.hidden = false;
  box.innerHTML = ["high", "medium", "low", "info"].map(level =>
    `<div class="${level}"><b>${counts[level] || 0}</b>${level}</div>`).join("");
}

function renderCoverage(list){
  if(!list || !list.length) return "";
  return `<p class="group-title">Coverage</p><div class="cov">` + list.map(k => {
    const ran = k.status.startsWith("ran");
    return `<div><span class="${ran ? "ran" : "skip"}">${ran ? "▪" : "▫"}</span>
      <b>${esc(k.id)}</b> ${esc(k.status)}</div>`;
  }).join("") + `</div>`;
}

function renderScanFindings(findings){
  if(!findings || !findings.length)
    return `<div class="empty">Nothing found against the checks Divebell knows how
      to make. That is not the same as nothing being wrong.</div>`;
  return findings.map((f, i) => `
    <div class="find ${esc(f.level)}">
      <div class="lv">${esc(f.level)}${f.subject ? `<span class="subj">${esc(f.subject)}</span>` : ""}</div>
      <h4>${esc(f.title)}</h4>
      <p>${esc(f.detail)}</p>
      ${f.spec ? `<div class="spec">${esc(f.spec)}</div>` : ""}
      ${(f.evidence || []).length
        ? `<div class="ev"><button class="small" data-finding="${i}">open the ${f.evidence.length} request${f.evidence.length === 1 ? "" : "s"} behind this</button></div>`
        : ""}
    </div>`).join("");
}

/* A report you can paste into a ticket. */
function scanMarkdown(){
  const r = scan.result;
  if(!r) return "";
  const lines = [
    `# Divebell scan of ${r.url}`, "",
    `- era: \`${r.era}\` at \`${r.protocol}\``,
    `- requests made: ${(r.exchanges || []).length}`,
    `- findings: ${r.counts.high} high, ${r.counts.medium} medium, ` +
      `${r.counts.low} low, ${r.counts.info} info`, "",
  ];
  for(const level of ["high", "medium", "low", "info"]){
    const group = (r.findings || []).filter(f => f.level === level);
    if(!group.length) continue;
    lines.push(`## ${level}`, "");
    for(const f of group){
      lines.push(`### ${f.title}${f.subject ? ` (\`${f.subject}\`)` : ""}`, "",
                 f.detail, "");
      if(f.spec) lines.push(`> ${f.spec}`, "");
    }
  }
  lines.push("## Coverage", "");
  for(const k of r.checks || []) lines.push(`- \`${k.id}\`: ${k.status}`);
  return lines.join("\n");
}

/* ===================================================================== *
 * wiring
 * ===================================================================== */
$("#descend").onclick = probe;
$("#fire").onclick = fire;
$("#pick").onchange = renderBuilder;
$("#toraw").onclick = () => {
  if(!selected()) return;
  let params;
  try{ params = buildParams(false); }catch(e){ params = {}; }
  $("#method").value = METHODS[mode].method;
  $("#params").value = JSON.stringify(params, null, 2);
  $("#params").focus();
};
$("#torepeater").onclick = () => {
  if(!selected()) return;
  const s = newSlot(null);
  s.name = METHODS[mode].method;
  s.url = $("#url").value.trim();
  s.headers = headersWithSession();
  try{ s.body = builderBody(); }catch(e){ s.body = ""; }
  renderSlots();
  loadSlot();
  showView("repeater");
};
$("#rawsend").onclick = () => {
  const m = $("#method").value.trim();
  if(!m){ alert("Enter a method."); return; }
  let params = $("#params").value.trim();
  if(params){
    try{ params = JSON.parse(params); }
    catch(e){ alert("params is not valid JSON: " + e.message); return; }
  }else params = null;
  raw(m, params, $("#asnote").checked);
};
$$(".quick button[data-rpc]").forEach(b => {
  b.onclick = () => raw(b.dataset.rpc, b.dataset.init ? initParams() : undefined);
});

/* The modern dialect adds `_meta` itself; under a legacy or undetected dialect
 * we add it by hand so the call still goes out in the shape it needs. */
$("#discover").onclick = () =>
  raw("server/discover",
      activeDialect().era === "modern" ? {} : {_meta: metaBlock()});

$("#detect").onclick = detect;
$("#dialect").addEventListener("change", () => { renderEra(); renderBuilder(); });

/* A new target tells us nothing yet: drop the era verdict, the session, and
 * the catalog, so the builder can never offer another server's tools. */
$("#url").addEventListener("change", () => {
  forgetEra($("#url").value.trim());
  sessionId = null;
  resetCatalog();
});
$$(".tabs .tab").forEach(b => { b.onclick = () => setMode(b.dataset.mode); });
$$("nav.views button").forEach(b => { b.onclick = () => showView(b.dataset.view); });

$("#out").addEventListener("click", e => {
  const sw = e.target.closest("[data-switch]");
  if(sw){
    const v = sw.dataset.switch;
    const opt = [...$("#dialect").options].find(o => o.value === v);
    if(opt){ $("#dialect").value = v; renderEra(); probe(); }
    else alert(`Divebell does not implement ${v}.`);
    return;
  }
  if(e.target.closest("[data-auth]")){
    showView("auth");
    discoverAuth();
    return;
  }
  const w = e.target.closest("[data-ex]");
  if(w){
    e.preventDefault();
    showView("history");
    selectExchange(Number(w.dataset.ex));
    return;
  }
  if(e.target.id === "copyout"){
    navigator.clipboard.writeText(
      [...document.querySelectorAll("#out pre")].map(p => p.innerText).join("\n\n"));
  }
});

$("#hist-clear").onclick = () => {
  history = []; histSel = null; histSeq = 0;
  $("#histn").textContent = "0";
  renderHistory();
  $("#histdetail").innerHTML = "";
};
/* Exports leave the browser, so credentials are stripped on the way out. Copy
 * a token deliberately from the Auth view if you actually need it elsewhere. */
$("#hist-export").onclick = () => download("divebell-history.json",
  JSON.stringify(history.map(e => ({
    id: e.id, at: e.at, label: e.label, status: e.status,
    elapsed_ms: e.elapsed_ms, error: e.error,
    wire: e.wire && {
      request: e.wire.request && {...e.wire.request,
                                  headers: redactHeaders(e.wire.request.headers)},
      response: e.wire.response && {...e.wire.response,
                                    headers: redactHeaders(e.wire.response.headers)},
    },
  })), null, 2));
$("#hist-curl").onclick = () => {
  const ex = byId(histSel);
  if(!ex){ alert("Select an exchange first."); return; }
  navigator.clipboard.writeText(curlFor(ex));
};

$("#rep-method").onchange = () => { saveSlot(); markBodyless(); };
$("#rep-send").onclick = repSend;
$("#rep-pretty").onclick = () => {
  const t = $("#rep-body");
  try{ t.value = JSON.stringify(JSON.parse(t.value), null, 2); }
  catch(e){ alert("Body is not valid JSON: " + e.message); }
};
$("#rep-close").onclick = () => {
  const s = currentSlot();
  if(!s) return;
  slots = slots.filter(x => x.id !== s.id);
  slotSel = slots.length ? slots[slots.length - 1].id : null;
  renderSlots();
  loadSlot();
};
$("#rep-tointruder").onclick = () => {
  saveSlot();
  const s = currentSlot();
  if(!s) return;
  $("#int-url").value = s.url;
  $("#int-headers").value = s.headers;
  $("#int-body").value = s.body;
  refreshPositions();
  showView("intruder");
};

$("#sc-run").onclick = runScan;
$("#sc-md").onclick = () => navigator.clipboard.writeText(scanMarkdown());
$("#sc-json").onclick = () => {
  if(!scan.result) return;
  download("divebell-scan.json", JSON.stringify({
    url: scan.result.url, era: scan.result.era, protocol: scan.result.protocol,
    counts: scan.result.counts, findings: scan.result.findings,
    checks: scan.result.checks,
  }, null, 2));
};
$("#sc-out").addEventListener("click", e => {
  const el = e.target.closest("[data-finding]");
  if(!el) return;
  const f = scan.result.findings[Number(el.dataset.finding)];
  const first = (f.evidence || [])[0];
  if(first === undefined) return;
  showView("history");
  selectExchange(scan.evidence[first]);
});

$("#au-discover").onclick = discoverAuth;
$("#au-register").onclick = registerClient;
$("#au-authorize").onclick = startPkce;
$("#au-check").onclick = runAuthChecks;
$("#au-scheme").onchange = schemeChanged;
$("#au-header").oninput = schemeChanged;
$("#au-token").oninput = schemeChanged;
$("#au-reveal").onclick = () => {
  const f = $("#au-token");
  f.type = f.type === "password" ? "text" : "password";
  $("#au-reveal").textContent = f.type === "password" ? "show" : "hide";
};
$("#au-copy").onclick = () => navigator.clipboard.writeText($("#au-out").innerText);
$("#au-redirect").value = location.origin + "/callback";
schemeChanged();

$("#st-open").onclick = openStream;
$("#st-stop").onclick = () => { if(live.abort) live.abort.abort(); };
$("#st-mode").onchange = streamModeChanged;
$("#st-clear").onclick = () => {
  live.frames = [];
  $("#sttable").querySelector("tbody").innerHTML = "";
  $("#st-detail").innerHTML = "";
  $("#streamn").textContent = "0";
};

$("#int-start").onclick = startAttack;
$("#int-stop").onclick = () => { attack.abort = true; };
$("#int-body").addEventListener("input", refreshPositions);
$("#int-automark").onclick = () => {
  const marked = autoMark($("#int-body").value);
  if(marked !== null){ $("#int-body").value = marked; refreshPositions(); }
};
$$("[data-preset]").forEach(b => {
  b.onclick = () => {
    const vals = PRESETS[b.dataset.preset]();
    if(!vals.length){ alert("Nothing to use. Enumerate the server first."); return; }
    $("#int-payloads").value = vals.join("\n");
  };
});
$("#int-export").onclick = () => download("divebell-attack.json",
  JSON.stringify(attack.rows.map(r => ({
    n: r.n, pos: r.pos, payload: r.payload, status: r.status,
    rpc: r.rpc, ms: r.ms, bytes: r.bytes, grep: r.grep,
    request: r.ex.wire && r.ex.wire.request,
    response: r.ex.wire && r.ex.wire.response,
  })), null, 2));

/* Ctrl/Cmd+Enter: descend on the probe view, send on repeater/intruder. */
document.addEventListener("keydown", e => {
  if(!(e.ctrlKey || e.metaKey) || e.key !== "Enter") return;
  if($("#view-repeater").classList.contains("on")) repSend();
  else if($("#view-intruder").classList.contains("on")) startAttack();
  else if($("#view-stream").classList.contains("on")) openStream();
  else probe();
});

resetCatalog();
renderSlots();
refreshPositions();
renderEra();
streamModeChanged();
