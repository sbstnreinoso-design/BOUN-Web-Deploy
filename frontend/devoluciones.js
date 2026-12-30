// ── DEVOLUCIONES ─────────────────────────────────────────────────────────────
// Productos que vuelven de MercadoLibre, reconocibles por su foto. La skill
// diaria trae el estado; el equipo registra aquí cómo llegó cada uno.
// Usa los helpers globales de app.js: api, esc, isAdmin, openModal, closeModal.

let DV = null, DV_TAB = "revisar", DV_DONDE = "", DV_Q = "", DV_REV = null;

const DV_SIT = {
  reclamo:     ["Reclamo abierto", "r"],
  espera:      ["Reclamo · espera al comprador", "b"],
  revisar:     ["Llegó · falta revisar", "a"],
  llego:       ["Llegó · plazo cerrado", "y"],
  camino:      ["Viene en camino", "b"],
  comprador:   ["El comprador no la ha enviado", "m"],
  full_retiro: ["En Full · pedir retiro", "v"],
  full_ok:     ["En Full · volvió a la venta", "g"],
  cerrado:     ["Cerrado sin devolución", "m"],
  otro:        ["Estado sin clasificar", "m"],
};
const DV_DON = { bogota: "Bodega Bogotá", yopal: "Yopal", full: "Centro Full" };
const DV_TABS = [
  ["revisar",  "Por revisar",   i => i.sit === "revisar"],
  ["reclamo",  "Reclamos",      i => i.sit === "reclamo" || i.sit === "espera"],
  ["llego",    "Ubicar en bodega", i => i.sit === "llego" && !i.rev],
  ["camino",   "En camino",     i => i.sit === "camino"],
  ["comprador","Sin enviar",    i => i.sit === "comprador"],
  ["full",     "En Full",       i => i.sit === "full_retiro" || i.sit === "full_ok"],
  ["revisadas","Revisadas",     i => !!i.rev],
  ["cerrado",  "Sin devolución", i => i.sit === "cerrado" || i.sit === "otro"],
  ["todas",    "Todas",         () => true],
];
const DV_VACIO = {
  revisar: "No hay productos pendientes de revisión.",
  reclamo: "No hay reclamos abiertos por responder.",
  llego: "Todo lo que llegó ya tiene su revisión registrada.",
  camino: "No viene ninguna devolución en camino.",
  comprador: "No hay devoluciones esperando que el comprador las envíe.",
  full: "No hay devoluciones en el centro Full.",
  revisadas: "Aún no se ha registrado ninguna revisión.",
  cerrado: "No hay casos cerrados sin devolución.",
  todas: "Aún no hay devoluciones. Aparecerán con la primera lectura diaria.",
};

// Escape seguro también dentro de atributos.
const dvE = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
const dvDia = s => s ? new Date(s.slice(0, 10) + "T12:00:00").toLocaleDateString("es-CO", { day: "numeric", month: "short" }).replace(".", "") : "";
const dvCuando = s => s ? new Date(s).toLocaleString("es-CO", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) : "—";
const dvDias = (a, b) => Math.round((new Date(b + "T12:00:00") - new Date(a + "T12:00:00")) / 864e5);
const dvNom = i => ((i.productos || [])[0] || {}).nombre || "Producto sin nombre";

async function refreshDevolBadge() {
  try {
    const r = await api("/devoluciones/count");
    const b = document.getElementById("badge-devoluciones");
    if (b) { b.textContent = r.count > 0 ? r.count : ""; b.style.display = r.count > 0 ? "inline-block" : "none"; }
  } catch (e) {}
}

async function renderDevoluciones() {
  const v = document.getElementById("view");
  v.innerHTML = `<div id="dvRoot"><div class="loading"><span class="spinner"></span> Cargando devoluciones…</div></div>`;
  try {
    DV = await api("/devoluciones");
    drawDevoluciones();
    refreshDevolBadge();
  } catch (e) {
    const el = document.getElementById("dvRoot");
    if (el) el.innerHTML = `<div class="dv-empty"><b>No se pudieron cargar las devoluciones</b><span>${dvE(e.message)}</span><button class="btn-acc" onclick="renderDevoluciones()">Reintentar</button></div>`;
  }
}

const dvSit = i => i.sit === "revisar" && i.rev ? ["Revisada · falta responder en ML", "a"] : (DV_SIT[i.sit] || DV_SIT.otro);
function dvPlazo(i) {
  if (!i.limite || (i.sit !== "revisar" && i.sit !== "reclamo")) return null;
  const n = dvDias(DV.hoy, i.limite);
  if (n < 0) return ["Venció el " + dvDia(i.limite), "x"];
  if (n === 0) return ["Vence hoy", "x"];
  if (n === 1) return ["Vence mañana", "x"];
  return [`Hasta el ${dvDia(i.limite)} · ${n} días`, "ok"];
}

function dvFiltra(fn) {
  const q = DV_Q.trim().toLowerCase();
  return DV.items.filter(i => fn(i) && (!DV_DONDE || i.donde === DV_DONDE) && (!q ||
    [i.id, i.comprador, i.motivo, i.mco, i.reclamo_num, ...(i.productos || []).flatMap(p => [p.nombre, p.sku, p.variante])].join(" ").toLowerCase().includes(q)));
}

function drawDevoluciones() {
  const el = document.getElementById("dvRoot"); if (!el || !DV) return;
  const c = DV.counts, cor = DV.corrida;
  const viejo = cor && (Date.now() - new Date(cor.fecha)) > 36 * 36e5;
  el.innerHTML = `
    <div class="dv-head">
      <div>
        <div class="page-title">Devoluciones</div>
        <div class="page-sub">Lo que vuelve de MercadoLibre BOUN: qué llegó, qué falta revisar y cuánto plazo queda.</div>
      </div>
      <div class="dv-act ${viejo ? "old" : ""}">${cor ? `Leído en MercadoLibre<b>${dvCuando(cor.fecha)}</b>${viejo ? "<i>La lectura diaria no ha corrido</i>" : ""}` : "Sin lecturas todavía"}</div>
    </div>
    ${c.vencen || c.reclamo ? `<div class="dv-alert">${[
      c.vencen ? `<b>${c.vencen} ${c.vencen === 1 ? "producto vence" : "productos vencen"} hoy o mañana.</b> Si no respondes en MercadoLibre, asume que llegó bien.` : "",
      c.reclamo ? `<b>${c.reclamo} ${c.reclamo === 1 ? "reclamo abierto" : "reclamos abiertos"}</b> por responder.` : ""].filter(Boolean).join(" ")}</div>` : ""}
    <div class="dv-tabs" role="tablist">${DV_TABS.map(([id, t, fn]) => {
      const n = DV.items.filter(fn).length;
      return `<button role="tab" aria-selected="${DV_TAB === id}" class="${DV_TAB === id ? "on" : ""} ${(id === "revisar" && n || id === "reclamo" && c.reclamo) ? "hot" : ""}" onclick="dvTab('${id}')">${t}<b>${n}</b></button>`; }).join("")}</div>
    <div class="dv-tools">
      <input class="dv-q" type="search" placeholder="Buscar producto, SKU, venta o comprador" aria-label="Buscar" value="${dvE(DV_Q)}" oninput="DV_Q=this.value;dvGrid()">
      <div class="dv-seg" role="group" aria-label="Dónde está">${[["", "Todo"], ["bogota", "Bogotá"], ["yopal", "Yopal"], ["full", "Full"]].map(([k, t]) =>
        `<button class="${DV_DONDE === k ? "on" : ""}" aria-pressed="${DV_DONDE === k}" onclick="DV_DONDE='${k}';drawDevoluciones()">${t}</button>`).join("")}</div>
    </div>
    <div id="dvGrid"></div>`;
  dvGrid();
}
function dvTab(t) { DV_TAB = t; drawDevoluciones(); }

function dvGrid() {
  const g = document.getElementById("dvGrid"); if (!g) return;
  const fn = (DV_TABS.find(t => t[0] === DV_TAB) || DV_TABS[0])[2];
  const k = i => (i.limite && (i.sit === "revisar" || i.sit === "reclamo")) ? "0" + i.limite : "1" + (99999999 - (+(i.llego || i.creado || "").slice(0, 10).replace(/-/g, "") || 0));
  const xs = dvFiltra(fn).sort((a, b) => k(a) < k(b) ? -1 : k(a) > k(b) ? 1 : 0);
  if (!xs.length) {
    const f = DV_Q || DV_DONDE;
    g.innerHTML = `<div class="dv-empty"><b>${f ? "Nada coincide con el filtro" : DV_VACIO[DV_TAB]}</b>${f ? `<button class="btn-ghost" onclick="DV_Q='';DV_DONDE='';drawDevoluciones()">Quitar filtros</button>` : ""}</div>`;
    return;
  }
  g.className = "dv-grid"; g.innerHTML = xs.map(dvCard).join("");
}

function dvCuenta(i) {
  const v = i.media.filter(m => m.tipo === "video").length, f = i.media.length - v;
  return [f && `${f} foto${f > 1 ? "s" : ""}`, v && `${v} video${v > 1 ? "s" : ""}`].filter(Boolean).join(" · ");
}
function dvFoto(i, cls) {
  return i.foto ? `<img class="${cls || ""}" src="${dvE(i.foto)}" alt="${dvE(dvNom(i))}" loading="lazy" referrerpolicy="no-referrer" onerror="this.outerHTML='<span class=dv-nof>Sin foto</span>'">` : `<span class="dv-nof">Sin foto</span>`;
}

function dvCard(i) {
  const s = dvSit(i), pz = dvPlazo(i), p = (i.productos || [])[0] || {}, mas = (i.productos || []).length - 1;
  const u = (p.unidades || "").match(/\d+/), r = i.rev;
  const lugar = i.sit === "camino" ? "Va para " + (DV_DON[i.donde] || "bodega") : i.sit === "comprador" ? "La tiene el comprador" : (DV_DON[i.donde] || (i.sit === "llego" ? "Lugar sin confirmar" : ""));
  const fis = ["revisar", "llego", "full_retiro", "camino"].includes(i.sit);
  return `<article class="dv-card ${pz && pz[1] === "x" ? "urg" : ""}">
    <button class="dv-ph" onclick="dvModal('${i.id}')" aria-label="Ver ${dvE(dvNom(i))}">${dvFoto(i)}
      ${pz ? `<span class="dv-pz ${pz[1]}">${pz[0]}</span>` : ""}
      ${(i.media || []).length ? `<span class="dv-mc">${dvCuenta(i)}</span>` : ""}
      ${u && +u[0] > 1 ? `<span class="dv-u">× ${u[0]}</span>` : ""}
    </button>
    <div class="dv-b">
      <span class="dv-s ${s[1]}">${s[0]}</span>
      <h3>${dvE(dvNom(i))}</h3>
      <div class="dv-v">${dvE([p.variante, p.sku].filter(Boolean).join(" · "))}${mas > 0 ? ` <b>+ ${mas} producto${mas > 1 ? "s" : ""}</b>` : ""}</div>
      ${i.motivo ? `<div class="dv-m">${dvE(i.motivo)}</div>` : ""}
      <div class="dv-l">${[lugar, i.llego ? "llegó el " + dvDia(i.llego) : ""].filter(Boolean).map(dvE).join(" · ")}</div>
      ${r ? `<div class="dv-r"><b>${dvE(r.estado || (r.tenemos === "No" ? "No lo tenemos" : "Buscándolo"))}</b>${r.accion ? " · " + dvE(r.accion) : ""}<small>${dvE(r.por)} · ${dvCuando(r.fecha)}</small></div>` : ""}
      <div class="dv-f">
        ${fis || r ? `<button class="${r ? "btn-ghost" : "btn-acc"}" onclick="dvModal('${i.id}')">${r ? "Editar revisión" : "Registrar revisión"}</button>` : ""}
        <a class="btn-ghost" href="https://www.mercadolibre.com.co/ventas/${i.id}/detalle" target="_blank" rel="noopener">${i.sit === "revisar" || i.sit === "reclamo" ? "Responder en ML" : "Ver en ML"} ↗</a>
      </div>
    </div></article>`;
}

function dvModal(id) {
  const i = DV.items.find(x => x.id === id); if (!i) return;
  const o = DV.opciones, s = dvSit(i), pz = dvPlazo(i);
  DV_REV = Object.assign({ id, tenemos: "", estado: "", completo: "", funciona: "", accion: "", nota: "" }, i.rev || {}, { id });
  const g = (k, t) => `<fieldset><legend>${t}</legend><div class="dv-ops">${o[k].map(v =>
    `<button type="button" data-k="${k}" data-v="${dvE(v)}" aria-pressed="${DV_REV[k] === v}" onclick="dvPick(this)">${dvE(v)}</button>`).join("")}</div></fieldset>`;
  const dato = (t, v) => v ? `<div><dt>${t}</dt><dd>${v}</dd></div>` : "";
  openModal(`<div class="dv-mo">
    <div class="dv-mi">${dvFoto(i)}<small>Foto de la publicación</small></div>
    <div class="dv-mt">
      <button class="dv-x" onclick="closeModal()" aria-label="Cerrar">✕</button>
      <span class="dv-s ${s[1]}">${s[0]}</span>${pz ? `<span class="dv-pz in ${pz[1]}">${pz[0]}</span>` : ""}
      ${(i.productos || []).map(p => `<h3>${dvE(p.nombre)}</h3><div class="dv-v">${dvE([p.variante, p.sku && "SKU " + p.sku, p.unidades, p.precio].filter(Boolean).join(" · "))}</div>`).join("")}
      <dl>
        ${dato("Motivo", dvE(i.motivo))}${dato("Qué pasó", dvE(i.problema))}
        ${dato("En MercadoLibre", dvE(i.titulo))}
        ${dato("Dónde", dvE([DV_DON[i.donde], i.llego && "llegó el " + dvDia(i.llego)].filter(Boolean).join(" · ")))}
        ${dato("Venta", `#${i.id}${i.fecha_venta ? " · " + dvE(i.fecha_venta.replace(/ hs$/, "")) : ""}`)}
        ${dato("Reclamo", i.reclamo_num ? "#" + dvE(i.reclamo_num) + " · " + dvE(i.reclamo_fecha) : "")}
        ${dato("Comprador", dvE(i.comprador))}${dato("Reputación", dvE(i.reputacion))}
      </dl>
      <div class="dv-f">
        <a class="btn-ghost" href="https://www.mercadolibre.com.co/ventas/${i.id}/detalle" target="_blank" rel="noopener">Venta en ML ↗</a>
        ${i.mco ? `<a class="btn-ghost" href="https://articulo.mercadolibre.com.co/MCO-${i.mco}" target="_blank" rel="noopener">Publicación ↗</a>` : ""}
      </div>
    </div></div>
    <section class="dv-ev" aria-label="Fotos y video de cómo llegó"><h4>Fotos y video de cómo llegó</h4><div id="dvMedia"></div></section>
    <form class="dv-fo" onsubmit="dvGuardar(event)">
      <h4>¿Cómo llegó?</h4>
      ${g("tenemos", "¿Lo tenemos?")}${g("estado", "Estado del producto")}
      <div class="dv-2">${g("completo", "¿Está completo?")}${g("funciona", "¿Funciona?")}</div>
      ${g("accion", "Qué hacer con él")}
      <fieldset><legend><label for="dvNota">Observaciones</label></legend><textarea id="dvNota" maxlength="600" rows="2" placeholder="Ej.: caja rota, falta el cable">${dvE(DV_REV.nota)}</textarea></fieldset>
      ${i.sit === "revisar" ? `<p class="dv-note">Esto guarda la revisión en BOUN. A MercadoLibre hay que responderle aparte, en la venta, con «Ya la revisé».</p>` : ""}
      <div id="dvErr" class="err" role="alert"></div>
      <div class="dv-fa">${i.rev ? `<button type="button" class="btn-danger" onclick="dvBorrar()">Quitar revisión</button>` : ""}<span></span>
        <button type="button" class="btn-ghost" onclick="closeModal()">Cancelar</button><button class="btn-acc" id="dvOk">Guardar</button></div>
    </form>`, true);
  dvMedia(i);
}
function dvPick(b) {
  const k = b.dataset.k, v = b.dataset.v;
  DV_REV[k] = DV_REV[k] === v ? "" : v;
  b.parentElement.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", x.dataset.v === DV_REV[k]));
}
async function dvEnviar(body) {
  const ok = document.getElementById("dvOk"), er = document.getElementById("dvErr");
  ok.disabled = true; er.textContent = "";
  try {
    const r = await api("/devoluciones/revision", { method: "POST", body: JSON.stringify(body) });
    const n = DV.items.findIndex(x => x.id === r.item.id);
    if (n >= 0) DV.items[n] = r.item;
    DV.counts = r.counts; closeModal(); drawDevoluciones(); refreshDevolBadge();
  } catch (e) { er.textContent = e.message; ok.disabled = false; }
}
function dvGuardar(ev) { ev.preventDefault(); DV_REV.nota = document.getElementById("dvNota").value; dvEnviar(DV_REV); }
function dvBorrar() { dvEnviar({ id: DV_REV.id, borrar: true }); }

// ── Fotos y clips ────────────────────────────────────────────────────────────
// Se comprimen en el celular antes de subir: foto a 1600 px, clip a 640 px y
// 20 segundos como máximo. Suben al elegirlos, sin esperar a «Guardar».
const DV_SEG = 20, DV_BLOB = {};
let DV_SUBE = "";

async function dvHttp(path, opts) {
  const r = await fetch("/api/devoluciones/" + path, Object.assign({}, opts, { headers: Object.assign({ Authorization: "Bearer " + TOKEN }, (opts || {}).headers) }));
  if (r.status === 401) { logoutLocal(); throw new Error("Sesión expirada"); }
  if (!r.ok) { const j = await r.json().catch(() => ({})); throw new Error(j.detail || "No se pudo completar. Intenta de nuevo."); }
  return r;
}
async function dvBlobUrl(id, m) {
  if (!DV_BLOB[m.id]) DV_BLOB[m.id] = URL.createObjectURL(new Blob([await (await dvHttp(`${id}/media/${m.id}`)).arrayBuffer()], { type: m.mime }));
  return DV_BLOB[m.id];
}
function dvMedia(i, err) {
  const el = document.getElementById("dvMedia"); if (!el || !DV_REV || DV_REV.id !== i.id) return;
  const ms = i.media || [];
  el.innerHTML = `
    ${ms.length ? `<div class="dv-mg">${ms.map((m, n) => `<figure data-m="${m.id}"><div class="dv-mv"><span class="spinner"></span></div>
      <figcaption><button type="button" onclick="dvBaja('${i.id}','${m.id}')">Descargar</button><button type="button" class="del" onclick="dvQuita(this,'${i.id}','${m.id}')">Borrar</button></figcaption></figure>`).join("")}</div>`
      : `<p class="dv-v">Aún no hay fotos ni video de este producto.</p>`}
    <div class="dv-up">
      <label class="btn-ghost ${DV_SUBE ? "off" : ""}">＋ Fotos<input type="file" id="dvInF" accept="image/*" multiple ${DV_SUBE ? "disabled" : ""} onchange="dvSube(this,'${i.id}')"></label>
      <label class="btn-ghost ${DV_SUBE ? "off" : ""}">＋ Video<input type="file" id="dvInV" accept="video/*" ${DV_SUBE ? "disabled" : ""} onchange="dvSube(this,'${i.id}')"></label>
      ${ms.length > 1 ? `<button type="button" class="btn-ghost" onclick="dvZip('${i.id}')">Descargar todo</button>` : ""}
      <span class="dv-us" role="status">${DV_SUBE ? `<span class="spinner"></span> ${dvE(DV_SUBE)}` : `Hasta 8 fotos y 2 clips de ${DV_SEG} segundos`}</span>
    </div>
    <div class="err" role="alert" id="dvMErr">${dvE(err || "")}</div>`;
  ms.forEach(async m => {
    const box = () => el.querySelector(`[data-m="${m.id}"] .dv-mv`);
    try {
      const u = await dvBlobUrl(i.id, m), b = box(); if (!b) return;
      b.innerHTML = m.tipo === "video" ? `<video src="${u}" controls playsinline preload="metadata"></video>` : `<a href="${u}" target="_blank" rel="noopener"><img src="${u}" alt="Foto de cómo llegó"></a>`;
    } catch (e) { const b = box(); if (b) b.innerHTML = `<small>No se pudo cargar</small>`; }
  });
}
function dvPon(it) {
  const n = DV.items.findIndex(x => x.id === it.id);
  if (n >= 0) DV.items[n] = it;
  dvGrid();
}
async function dvSube(inp, id) {
  const fs = [...inp.files]; if (!fs.length || DV_SUBE) return;
  let it = DV.items.find(x => x.id === id), err = "";
  for (let k = 0; k < fs.length; k++) {
    const vid = fs[k].type.startsWith("video/") || /\.(mp4|mov|webm|m4v)$/i.test(fs[k].name);
    const paso = t => { DV_SUBE = t; const s = document.querySelector("#dvMedia .dv-us"); if (s) s.innerHTML = `<span class="spinner"></span> ${dvE(t)}`; };
    try {
      DV_SUBE = vid ? "Preparando el video…" : `Subiendo foto ${k + 1} de ${fs.length}…`; dvMedia(it);
      const b = vid ? await dvVideo(fs[k], paso) : await dvImagen(fs[k]);
      if (vid) paso("Subiendo el video…");
      it = (await (await dvHttp(id + "/media", { method: "POST", body: b, headers: { "Content-Type": "application/octet-stream" } })).json()).item;
      dvPon(it);
    } catch (e) { err = e.message; break; }
  }
  DV_SUBE = ""; dvMedia(it, err);
}
async function dvImagen(f) {
  const u = URL.createObjectURL(f);
  try {
    const im = new Image(); im.src = u;
    try { await im.decode(); } catch (e) { throw new Error("No se pudo abrir la foto. Prueba con otra en JPG o PNG."); }
    const k = Math.min(1, 1600 / Math.max(im.naturalWidth, im.naturalHeight));
    const c = document.createElement("canvas"); c.width = Math.round(im.naturalWidth * k); c.height = Math.round(im.naturalHeight * k);
    const x = c.getContext("2d"); x.fillStyle = "#fff"; x.fillRect(0, 0, c.width, c.height); x.drawImage(im, 0, 0, c.width, c.height);
    const b = await new Promise(r => c.toBlob(r, "image/jpeg", .82));
    if (!b) throw new Error("No se pudo preparar la foto. Intenta de nuevo.");
    return b;
  } finally { URL.revokeObjectURL(u); }
}
// Vuelve a grabar el clip más liviano. Si el equipo no puede, sube el original
// cuando pesa poco.
async function dvVideo(f, paso) {
  const MB = 1048576, u = URL.createObjectURL(f), v = document.createElement("video");
  let ac = null;
  const liviano = f.size <= 11.5 * MB;
  try {
    v.playsInline = true; v.preload = "auto"; v.src = u;
    const abre = await new Promise(r => { v.onloadeddata = () => r(true); v.onerror = () => r(false); setTimeout(() => r(false), 12000); });
    const dur = v.duration;
    if (abre && isFinite(dur) && dur <= DV_SEG + .5 && f.size <= 3 * MB) return f;
    const tipo = window.MediaRecorder && HTMLCanvasElement.prototype.captureStream &&
      ["video/mp4;codecs=avc1.42E01E,mp4a.40.2", "video/mp4", "video/webm;codecs=vp8,opus", "video/webm"].find(t => MediaRecorder.isTypeSupported(t));
    if (!abre || !tipo) { if (liviano) return f; throw new Error("El video pesa mucho. Graba un clip de menos de 10 segundos."); }
    const k = Math.min(1, 640 / Math.max(v.videoWidth, v.videoHeight)), c = document.createElement("canvas");
    c.width = Math.max(2, Math.round(v.videoWidth * k / 2) * 2); c.height = Math.max(2, Math.round(v.videoHeight * k / 2) * 2);
    const x = c.getContext("2d"), st = c.captureStream(24);
    try { // El sonido va a la grabación, no al parlante.
      ac = new (window.AudioContext || window.webkitAudioContext)(); await ac.resume();
      const d = ac.createMediaStreamDestination(); ac.createMediaElementSource(v).connect(d); d.stream.getAudioTracks().forEach(t => st.addTrack(t));
    } catch (e) {}
    const rec = new MediaRecorder(st, { mimeType: tipo, videoBitsPerSecond: 1100000, audioBitsPerSecond: 64000 }), ps = [];
    rec.ondataavailable = e => e.data.size && ps.push(e.data);
    const fin = new Promise((ok, no) => { rec.onstop = ok; rec.onerror = () => no(new Error("No se pudo preparar el video. Intenta con otro.")); });
    v.currentTime = 0; x.drawImage(v, 0, 0, c.width, c.height);
    rec.start(500);
    try { await v.play(); } catch (e) { rec.stop(); if (liviano) return f; throw new Error("No se pudo preparar el video. Graba un clip más corto."); }
    const t0 = Date.now(), tot = Math.min(isFinite(dur) ? dur : DV_SEG, DV_SEG);
    const iv = setInterval(() => {
      x.drawImage(v, 0, 0, c.width, c.height);
      if (paso) paso(`Preparando el video… ${Math.min(99, Math.round(v.currentTime / tot * 100))} %`);
      if (v.ended || v.currentTime >= DV_SEG || Date.now() - t0 > (DV_SEG + 15) * 1000) { clearInterval(iv); v.pause(); if (rec.state !== "inactive") rec.stop(); }
    }, 42);
    await fin;
    const b = new Blob(ps, { type: tipo.split(";")[0] });
    if (b.size < 1000) { if (liviano) return f; throw new Error("No se pudo preparar el video. Graba un clip más corto."); }
    return b;
  } finally { if (ac) ac.close().catch(() => {}); v.removeAttribute("src"); v.load(); URL.revokeObjectURL(u); }
}
function dvBajar(url, nombre) { const a = document.createElement("a"); a.href = url; a.download = nombre; document.body.appendChild(a); a.click(); a.remove(); }
const dvMErr = t => { const e = document.getElementById("dvMErr"); if (e) e.textContent = t; };
async function dvBaja(id, mid) {
  const i = DV.items.find(x => x.id === id), n = i.media.findIndex(m => m.id === mid), m = i.media[n];
  try { dvMErr(""); dvBajar(await dvBlobUrl(id, m), `devolucion-${id}-${n + 1}.${m.ext}`); } catch (e) { dvMErr(e.message); }
}
async function dvZip(id) {
  try { dvMErr(""); const u = URL.createObjectURL(await (await dvHttp(id + "/zip")).blob()); dvBajar(u, `devolucion-${id}.zip`); setTimeout(() => URL.revokeObjectURL(u), 60000); } catch (e) { dvMErr(e.message); }
}
async function dvQuita(b, id, mid) {
  if (!b.dataset.ok) { b.dataset.ok = 1; b.textContent = "¿Borrar?"; setTimeout(() => { if (b.isConnected && !b.disabled) { delete b.dataset.ok; b.textContent = "Borrar"; } }, 4000); return; }
  b.disabled = true;
  try { const it = (await (await dvHttp(`${id}/media/${mid}`, { method: "DELETE" })).json()).item; if (DV_BLOB[mid]) { URL.revokeObjectURL(DV_BLOB[mid]); delete DV_BLOB[mid]; } dvPon(it); dvMedia(it); }
  catch (e) { dvMErr(e.message); b.disabled = false; }
}
