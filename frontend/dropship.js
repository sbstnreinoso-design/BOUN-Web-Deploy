// ── DROPSHIPPING ─────────────────────────────────────────────────────────────
// Inventario del proveedor (Derocha · catálogo Dropi), ventas y liquidación,
// ganadores para traer a la bodega Bogotá y configuración (token, tarifas).
// Usa los helpers globales de app.js: api, esc, cop, isAdmin, openModal, closeModal.

let DS = null;
let DS_TAB = localStorage.getItem("ds_tab") || "inventario";
let DS_VF = "todas";          // filtro de ventas
let DS_POLL = null;

const DS_EST = {
  "entregada":     ["Entregada", "g"],
  "en camino":     ["En camino", "b"],
  "por despachar": ["Por despachar", "a"],
  "cancelada":     ["Cancelada", "m"],
  "devuelta":      ["Devuelta", "r"],
  "no entregada":  ["No entregada", "r"],
};
const dsN = n => Math.round(n || 0).toLocaleString("es-CO");
const dsPct = n => (n == null ? "—" : (Math.round(n * 10) / 10).toLocaleString("es-CO") + " %");
const dsAgo = iso => {
  if (!iso) return "nunca";
  const t = new Date(iso.replace(/([+-]\d\d)(\d\d)$/, "$1:$2")).getTime();
  if (!t) return iso;
  const m = Math.round((Date.now() - t) / 60000);
  if (m < 1) return "hace segundos";
  if (m < 60) return "hace " + m + " min";
  const h = Math.round(m / 60);
  if (h < 48) return "hace " + h + " h";
  return "hace " + Math.round(h / 24) + " días";
};
const dsDay = s => {
  if (!s) return "—";
  const d = new Date(s.slice(0, 10) + "T12:00:00");
  return d.toLocaleDateString("es-CO", { day: "numeric", month: "short" }).replace(".", "") +
    (s.length > 10 ? " · " + s.slice(11, 16) : "");
};
const dsAcct = a => a === "kat" ? `<span class="ds-acct kat">KAT</span>` :
  a === "shop" ? `<span class="ds-acct shop">SHOP</span>` :
  a === "fala" ? `<span class="ds-acct" style="background:rgba(170,214,58,.16);color:#AAD63A">FALA</span>` : `<span class="ds-acct boun">BOUN</span>`;
// Enlace a la orden según el canal
const dsOrd = (acct, oid) => acct === "fala"
  ? `<a href="https://sellercenter.falabella.com/order" target="_blank" rel="noopener" title="Buscar la orden ${esc(oid)} en Seller Center">#${esc(String(oid).slice(-7))} ↗</a>`
  : `<a href="https://www.mercadolibre.com.co/ventas/${esc(oid)}/detalle" target="_blank" rel="noopener">#${esc(String(oid).slice(-6))} ↗</a>`;

async function refreshDropshipBadge() {
  try {
    const r = await api("/dropship/count");
    const b = document.getElementById("badge-dropship");
    if (b) { b.textContent = r.count > 0 ? r.count : ""; b.style.display = r.count > 0 ? "inline-block" : "none"; }
  } catch (e) {}
}

async function renderDropship(silent) {
  const v = document.getElementById("view");
  if (!silent || !document.getElementById("dsRoot")) {
    v.innerHTML = `<div id="dsRoot"><div class="loading"><span class="spinner"></span> Cargando el inventario del proveedor…</div></div>`;
  }
  try {
    DS = await api("/dropship");
    drawDropship();
    clearTimeout(DS_POLL);
    if (DS.syncing) DS_POLL = setTimeout(() => { if (document.getElementById("dsRoot")) renderDropship(true); }, 4000);
  } catch (e) {
    document.getElementById("dsRoot").innerHTML = `<div class="ds-alert red"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div>`;
  }
}

function dsTab(t) { DS_TAB = t; localStorage.setItem("ds_tab", t); drawDropship(); }

function drawDropship() {
  const r = DS; if (!r) return;
  const k = r.kpis || {}, cfg = r.cfg || {}, sync = r.sync || {};
  const ganadores = (r.productos || []).filter(p => p.ganador);
  const porDesp = (r.ventas || []).filter(x => x.estado === "por despachar").length;
  const tokenOk = r.has_token;
  const live = tokenOk && !sync.stock_error;

  const pubPct = k.stock_total ? Math.round(k.publicable_total / k.stock_total * 100) : 0;
  const pagadoPct = k.total_debe ? Math.min(100, Math.round(k.pagado / k.total_debe * 100)) : 0;
  const margen30 = k.bruto30 ? (k.util30 / k.bruto30 * 100) : null;

  const head = `
    <div class="ds-head">
      <div style="min-width:0">
        <div class="ds-eyebrow"><span class="live ${live ? "" : "off"}"></span>Bodega externa · ${esc(cfg.proveedor || "Proveedor")}</div>
        <div class="ds-title">Dropshipping</div>
        <div class="ds-sub">Productos que están en la bodega del proveedor y que él mismo entrega. Aquí ves su stock real, lo que se publica en MercadoLibre y Shopify (con un colchón del <b>${dsN(cfg.colchon_pct)} %</b>), lo que le debes por cada venta y cuáles conviene traer a la bodega Bogotá.</div>
      </div>
      <div class="ds-actions">
        <button class="ds-btn" id="dsSyncBtn" onclick="dsSync()" ${r.syncing ? "disabled" : ""}>${r.syncing ? '<span class="spinner"></span> Sincronizando…' : "↻ Sincronizar"}</button>
        ${isAdmin() ? `<button class="ds-btn" onclick="dsProductoModal()">＋ Producto</button>
        <button class="ds-btn pri" onclick="dsPagoModal()">＋ Registrar pago</button>
        <button class="ds-btn ghost" onclick="dsConfigModal()" title="Token de Dropi, colchón, tarifas y umbrales">⚙</button>` : ""}
      </div>
    </div>
    <div class="ds-flow">
      <div class="ds-step"><div class="n">01</div><div class="t">Se vende en ML / Shopify</div><div class="d">El motor baja el stock publicado y registra la venta.</div></div>
      <div class="ds-step"><div class="n">02</div><div class="t">Etiqueta al proveedor</div><div class="d">Se le envía la etiqueta de ML por WhatsApp.</div></div>
      <div class="ds-step"><div class="n">03</div><div class="t">Él despacha</div><div class="d">Flex: Derocha Express (tarifa por zona) · Agencia: $0.</div></div>
      <div class="ds-step"><div class="n">04</div><div class="t">Liquidación</div><div class="d">Costo del producto + envío Flex, menos los pagos.</div></div>
    </div>`;

  const kpis = `
    <div class="ds-kpis">
      <div class="ds-kpi hero">
        <div class="k">Saldo a pagar · ${esc(cfg.proveedor || "proveedor")}</div>
        <div class="v">${cop(k.saldo)}</div>
        <div class="s">${cop(k.total_debe)} causado · ${cop(k.pagado)} pagado</div>
        ${Object.keys(k.debe_por_proveedor || {}).length > 1 ? `<div class="s" style="margin-top:2px">Causado por proveedor: ${Object.entries(k.debe_por_proveedor).filter(([, v]) => v).map(([n, v]) => `${esc(n)} <b>${cop(v)}</b>`).join(" · ")}</div>` : ""}
        <div class="bar"><i style="width:${pagadoPct}%;background:var(--green)"></i><i style="width:${100 - pagadoPct}%;background:var(--amber)"></i></div>
      </div>
      <div class="ds-kpi">
        <div class="k">Stock del proveedor</div>
        <div class="v">${dsN(k.stock_total)} <span style="font-size:13px;color:var(--muted);font-weight:700">u.</span></div>
        <div class="s"><b style="color:var(--green)">${dsN(k.publicable_total)}</b> publicables · ${k.activos} producto(s) activo(s)${k.sin_stock ? ` · <span class="amber">${k.sin_stock} sin stock</span>` : ""}</div>
        <div class="bar"><i style="width:${pubPct}%;background:var(--green)"></i></div>
      </div>
      <div class="ds-kpi">
        <div class="k">Publicaciones</div>
        <div class="v">${dsN(k.publicaciones)}</div>
        <div class="s">Dropi <b>${dsN(k.pub_dropi)}</b> · De Rocha <b>${dsN(k.pub_derocha)}</b>${k.prod_ml ? ` <span class="ds-meta">(${dsN(k.pub_ml)} de su tienda ML)</span>` : ""}<br>${dsN(k.prod_dropi)} + ${dsN(k.prod_derocha)} producto(s)</div>
        ${k.publicaciones ? `<div class="bar"><i style="width:${Math.round((k.pub_dropi || 0) / k.publicaciones * 100)}%;background:var(--blue)"></i><i style="width:${Math.round((k.pub_derocha || 0) / k.publicaciones * 100)}%;background:var(--violet)"></i></div>` : ""}
      </div>
      <div class="ds-kpi">
        <div class="k">Ventas 30 días</div>
        <div class="v">${dsN(k.unid30)} <span style="font-size:13px;color:var(--muted);font-weight:700">u.</span></div>
        <div class="s">${k.ventas30} orden(es) · ${cop(k.bruto30)} vendidos${porDesp ? ` · <span class="amber">${porDesp} por despachar</span>` : ""}</div>
      </div>
      <div class="ds-kpi">
        <div class="k">Utilidad 30 días</div>
        <div class="v" style="color:${k.util30 >= 0 ? "var(--green)" : "#F0567A"}">${cop(k.util30)}</div>
        <div class="s">Margen neto ${dsPct(margen30)} · <b>${ganadores.length}</b> ganador(es)</div>
      </div>
    </div>`;

  let alerts = "";
  if (!tokenOk) alerts += `<div class="ds-alert blue"><span class="ic">🔑</span><div><b>Stock en modo manual.</b> Cuando conectes el token de Dropi (Mis Integraciones → Agregar), el stock del proveedor se va a leer solo cada ${dsN(cfg.sync_min)} min y se va a cargar al motor de stock.${isAdmin() ? ` <a href="#" onclick="dsConfigModal();return false" style="color:var(--blue)">Conectar Dropi →</a>` : ""}</div></div>`;
  else if (sync.stock_error) alerts += `<div class="ds-alert red"><span class="ic">⚠️</span><div><b>No se pudo leer Dropi:</b> ${esc(sync.stock_error)}. Se muestra el último stock guardado.</div></div>`;
  if (k.sin_tarifa) alerts += `<div class="ds-alert"><span class="ic">📍</span><div><b>${k.sin_tarifa} envío(s) Flex</b> van a una zona sin tarifa acordada con el proveedor. No suman al saldo hasta que les pongas el valor (pestaña Ventas → editar).</div></div>`;
  if (sync.ventas_error) alerts += `<div class="ds-alert red"><span class="ic">⚠️</span><div>Lectura de ventas incompleta: ${esc(sync.ventas_error)}.</div></div>`;

  const nVent = (r.ventas || []).filter(x => x.cuenta).length;
  const tabs = `
    <div class="ds-tabs">
      ${[["inventario", "Inventario", (r.productos || []).length],
         ["ventas", "Ventas y liquidación", nVent],
         ["tiquetes", "Tiquetes y facturas", (r.tiquetes || []).length + ((r.kpis || {}).tiq_por_aprobar ? " · " + r.kpis.tiq_por_aprobar + " ⚑" : "")],
         ["ganadores", "Ganadores", ganadores.length],
         ["tarifas", "Tarifas Flex", (r.tarifas || []).length]]
      .map(([id, t, c]) => `<button class="ds-tab ${DS_TAB === id ? "on" : ""}" onclick="dsTab('${id}')">${t}<span class="c">${c}</span></button>`).join("")}
    </div>`;

  let body = "";
  if (DS_TAB === "ventas") body = dsDrawVentas();
  else if (DS_TAB === "tiquetes") body = dsDrawTiquetes();
  else if (DS_TAB === "ganadores") body = dsDrawGanadores();
  else if (DS_TAB === "tarifas") body = dsDrawTarifas();
  else body = dsDrawInventario();

  const foot = `<div class="cap" style="font-size:10.5px;color:var(--dim);text-align:right;margin-top:12px">
      Stock: ${tokenOk ? "Dropi · " + dsAgo(sync.stock_ts) : "manual"} · Ventas ML: ${dsAgo(sync.ventas_ts)}${r.syncing ? ' · <span class="spinner" style="width:9px;height:9px;vertical-align:-1px"></span> actualizando' : ""}</div>`;

  document.getElementById("dsRoot").innerHTML = head + kpis + alerts + tabs + body + foot;
  // Etiquetas por celda para la vista móvil (tabla → tarjetas).
  document.querySelectorAll("#dsRoot table.stack").forEach(t => {
    const hs = [...t.querySelectorAll("thead th")].map(th => th.textContent.trim());
    t.querySelectorAll("tbody tr").forEach(tr => [...tr.children].forEach((td, i) => { if (hs[i]) td.setAttribute("data-label", hs[i]); }));
  });
}

// ── Inventario ───────────────────────────────────────────────────────────────
function dsDrawInventario() {
  const prods = (DS.productos || []).slice().sort((a, b) =>
    (a.estado === "migrado") - (b.estado === "migrado") || (b.ventas30 - a.ventas30) || a.sku.localeCompare(b.sku));
  if (!prods.length) return `<div class="ds-card"><div class="ds-empty">Aún no hay productos dropshipping.${isAdmin() ? ` <a href="#" onclick="dsProductoModal();return false" style="color:var(--blue)">Agregar el primero</a>` : ""}</div></div>`;
  const rows = prods.map(p => {
    const st = p.stock_proveedor, pub = p.publicable || 0;
    const tot = st == null ? 0 : st;
    const res = Math.max(0, tot - pub);
    const wPub = tot ? Math.round(pub / tot * 100) : 0;
    const estado = p.estado === "migrado" ? `<span class="ds-pill v">→ Bodega Bogotá</span>` :
      p.estado === "pausado" ? `<span class="ds-pill m">Pausado</span>` :
      p.sin_control ? `<span class="ds-pill m" title="De Rocha: sin stock cargado. El motor no toca sus publicaciones hasta que cargues uno con ✎ Stock.">Stock manual en ML</span>` :
      st == null ? `<span class="ds-pill r">Sin stock leído</span>` :
      pub <= 0 ? `<span class="ds-pill r">Agotado</span>` :
      pub <= 5 ? `<span class="ds-pill a">Stock bajo</span>` : `<span class="ds-pill g">Activo</span>`;
    const esDR = p.proveedor_tipo === "derocha", esMLP = esDR && !!p.link_ml && !p.link_derocha;
    const fuente = p.sin_control ? `<span class="ds-dim">De Rocha no muestra stock</span>` :
      st == null ? `<span class="amber">${esc(p.stock_error || "sin lectura")}</span>` :
      `${p.stock_fuente === "dropi" ? "Dropi" : "Manual"} · ${dsAgo(p.stock_ts)}${p.stock_error ? ` · <span class="amber" title="${esc(p.stock_error)}">⚠ error al releer</span>` : ""}`;
    const pubs = (p.ml_items || []).map(it => `<a href="https://articulo.mercadolibre.com.co/${esc(it.item_id.replace(/^MCO/, "MCO-"))}" target="_blank" rel="noopener" style="text-decoration:none">${dsAcct(it.acct)}</a>`).join(" ");
    const cubre = (p.dias_cobertura != null && p.stock_proveedor != null) ? `<div class="ds-meta">${p.dias_cobertura > 99 ? "+99" : p.dias_cobertura} días de cobertura</div>` : "";
    const precioDropi = p.precio_dropi && p.precio_dropi !== p.costo ? `<div class="ds-meta amber" title="Precio actual del proveedor en Dropi">Dropi: ${cop(p.precio_dropi)}</div>` : "";
    return `<tr style="${p.estado === "migrado" ? "opacity:.6" : ""}">
      <td style="min-width:230px">
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="ds-sku">${esc(p.sku)}</span>${p.ganador ? `<span class="ds-pill g" title="Cumple los 3 criterios">★ Ganador</span>` : ""}${(p.comparte_con || []).length ? `<span class="ds-pill v" style="padding:1px 7px" title="Mismo link del proveedor: comparten stock y colchón. Ventas, utilidad y publicaciones van por separado.">🔗 Stock compartido con ${esc(p.comparte_con.join(", "))}</span>` : ""}</div>
        <div class="ds-name" style="margin-top:4px">${esc(p.nombre)}</div>
        <div class="ds-meta">${esMLP
          ? `<span class="ds-pill v" style="padding:1px 7px">De Rocha</span> <span class="ds-meta">tienda ML${p.tienda_ml ? " " + esc(p.tienda_ml) : ""}</span> · <a href="${esc(p.link_ml)}" target="_blank" rel="noopener">Ver en ML ↗</a>`
          : esDR
          ? `<span class="ds-pill v" style="padding:1px 7px">De Rocha</span> ${p.link_derocha ? `<a href="${esc(p.link_derocha)}" target="_blank" rel="noopener">Ver en De Rocha ↗</a>` : '<span class="amber">sin link</span>'}`
          : `${p.proveedor_dropi ? esc(p.proveedor_dropi) + " · " : ""}${p.link_dropi ? `<a href="${esc(p.link_dropi)}" target="_blank" rel="noopener">Ver en Dropi ↗</a>` : '<span class="amber">sin link de Dropi</span>'}`}</div>
      </td>
      <td class="r"><div class="ds-num">${cop(p.costo)}</div>${precioDropi}</td>
      <td class="ds-stock">
        <div class="nums"><span class="big" style="color:${pub > 0 ? "var(--green)" : "#F0567A"}">${dsN(pub)}</span><span class="sm">de ${st == null ? "—" : dsN(st)} · colchón ${dsN(p.colchon_efectivo)} %</span></div>
        <div class="ds-sbar"><i class="pub" style="width:${wPub}%"></i><i class="res" style="width:${tot ? 100 - wPub : 0}%"></i></div>
        <div class="ds-meta">${fuente}</div>
      </td>
      <td class="c">${pubs || '<span class="ds-dim">—</span>'}</td>
      <td class="r"><div class="ds-num">${dsN(p.ventas30)}</div><div class="ds-meta">${dsN(p.ventas7)} en 7 d</div>${cubre}</td>
      <td class="r"><div class="ds-num" style="color:${(p.util30 || 0) >= 0 ? "var(--text)" : "#F0567A"}">${cop(p.util30)}</div><div class="ds-meta">margen ${dsPct(p.margen30)}</div></td>
      <td>${estado}</td>
      <td class="r" style="white-space:nowrap">
        <button class="ds-link" onclick="dsStockModal('${esc(p.sku)}')" title="Cargar stock a mano">✎ Stock</button>
        ${isAdmin() ? `<button class="ds-link" onclick="dsProductoModal('${esc(p.sku)}')" title="Editar producto">⋯</button>` : ""}
      </td></tr>`;
  }).join("");
  const tot = DS.kpis || {};
  return `<div class="ds-card">
    <div class="ds-card-h"><div><div class="t">Inventario del proveedor</div><div class="d">Publicable = stock del proveedor − colchón (mín. ${dsN(DS.cfg.colchon_min)} u.). Es lo que el motor reparte entre ML BOUN, ML KAT y Shopify.</div></div></div>
    <div class="ds-scroll"><table class="ds-table stack" style="min-width:980px">
      <thead><tr><th>Producto</th><th class="r">Costo</th><th>Publicable / stock</th><th class="c">Publicado en</th><th class="r">Ventas 30 d</th><th class="r">Utilidad 30 d</th><th>Estado</th><th></th></tr></thead>
      <tbody>${rows}</tbody>
      <tfoot><tr><td>${tot.activos} activo(s) · ${dsN(tot.publicaciones)} publicación(es)</td><td></td><td><span class="ds-num" style="color:var(--green)">${dsN(tot.publicable_total)}</span> <span class="ds-meta" style="display:inline">de ${dsN(tot.stock_total)} u.</span></td><td></td><td class="r">${dsN(tot.unid30)}</td><td class="r">${cop(tot.util30)}</td><td colspan="2"></td></tr></tfoot>
    </table></div></div>`;
}

// ── Ventas y liquidación ────────────────────────────────────────────────────
function dsVentaPasa(x) {
  if (DS_VF === "flex") return x.envio === "flex";
  if (DS_VF === "agencia") return x.envio === "agencia";
  if (DS_VF === "fala") return x.acct === "fala";
  if (DS_VF === "full") return x.envio === "full";
  if (DS_VF === "despachar") return x.estado === "por despachar";
  if (DS_VF === "revisar") return x.sin_tarifa || x.excluir || x.envio_override != null;
  return true;
}

function dsDrawVentas() {
  const all = DS.ventas || [];
  const lista = all.filter(dsVentaPasa);
  const n = f => all.filter(x => { const o = DS_VF; DS_VF = f; const r = dsVentaPasa(x); DS_VF = o; return r; }).length;
  const chips = [["todas", "Todas"], ["flex", "Flex"], ["agencia", "Agencia"], ["fala", "Falabella"], ["full", "Full (propio)"], ["despachar", "Por despachar"], ["revisar", "Ajustadas / sin tarifa"]]
    .map(([id, t]) => `<button class="ds-chip ${DS_VF === id ? "on" : ""}" onclick="DS_VF='${id}';drawDropship()">${t} · ${n(id)}</button>`).join("");
  const rows = lista.map(x => {
    const [el, ec] = DS_EST[x.estado] || [x.estado || "—", "m"];
    const tach = !x.cuenta;
    const envio = x.envio === "flex" ? `<span class="ds-pill b">Flex</span>` : x.envio === "full" ? `<span class="ds-pill v" title="Sale de inventario propio comprado a De Rocha: no se le debe al proveedor">Full · propio</span>` : x.envio === "falabella" ? `<span class="ds-pill g">Falabella</span>` : `<span class="ds-pill m">Agencia</span>`;
    return `<tr style="${tach ? "opacity:.5" : ""}">
      <td style="white-space:nowrap"><div style="font-weight:700">${dsDay(x.fecha)}</div><div class="ds-meta">${dsAcct(x.acct)} ${dsOrd(x.acct, x.order_id)}</div></td>
      <td style="min-width:190px"><span class="ds-sku">${esc(x.sku)}</span><div class="ds-meta" style="margin-top:3px">${esc(x.titulo)}</div>${x.nota ? `<div class="ds-meta amber">📝 ${esc(x.nota)}</div>` : ""}${x.tiquete ? `<div class="ds-meta"><span class="ds-pill g" style="padding:0 6px">🎫 ${esc(x.tiquete)}</span></div>` : ""}${x.devuelta_bodega ? `<div class="ds-meta"><span class="ds-pill m" style="padding:0 6px" title="La devolución llegó a nuestra bodega (sección Devoluciones): no se le debe al proveedor">↩ Devuelta a bodega ${esc(x.devuelta_bodega.slice(8,10) + "/" + x.devuelta_bodega.slice(5,7))}</span></div>` : ""}</td>
      <td class="c ds-num">${x.qty}</td>
      <td>${envio}<div class="ds-meta">${esc(x.envio === "flex" ? (x.zona || "") + (x.localidad && x.localidad !== x.zona ? " · " + x.localidad : "") : (x.zona || ""))}</div></td>
      <td><span class="ds-pill ${ec}">${esc(el)}</span></td>
      <td class="r"><div class="ds-num">${x.inventario_propio ? '<span class="muted">—</span>' : tach ? `<s>${cop(x.costo_producto + (x.envio_proveedor || 0))}</s>` : cop(x.debe)}</div><div class="ds-meta">${x.inventario_propio ? `inventario propio · costo ${cop(x.costo_producto)}` : x.tiquete ? "según tiquete" + (x.debe_app != null && x.debe_app !== x.debe ? ` · app ${cop(x.debe_app)}` : "") : `${x.qty} × ${cop(x.costo_u)}`}${!x.inventario_propio && !x.tiquete && x.envio === "flex" ? " + envío " + (x.sin_tarifa ? '<span class="ds-pill r" style="padding:0 6px">sin tarifa</span>' : cop(x.envio_proveedor) + (x.tarifa_no_cobra ? " (pack)" : "") + (x.envio_override != null ? " ✎" : "")) : ""}</div></td>
      <td class="r">${cop(x.neto_ml)}<div class="ds-meta">bruto ${cop(x.bruto)}</div></td>
      <td class="r ds-num" style="color:${x.utilidad >= 0 ? "var(--green)" : "#F0567A"}">${tach ? "—" : cop(x.utilidad)}</td>
      ${isAdmin() ? `<td class="r"><button class="ds-link" onclick="dsVentaModal('${encodeURIComponent(x.key)}')" title="Ajustar">⋯</button></td>` : ""}
    </tr>`;
  }).join("");
  const sum = (f) => lista.filter(x => x.cuenta).reduce((a, x) => a + (f(x) || 0), 0);
  const k = DS.kpis || {};
  const pagos = (DS.pagos || []).slice().sort((a, b) => (b.fecha || "").localeCompare(a.fecha || ""));
  const flexN = all.filter(x => x.cuenta && x.envio === "flex").length;
  const prodTot = all.filter(x => x.cuenta).reduce((a, x) => a + x.costo_producto, 0);
  const envTot = all.filter(x => x.cuenta).reduce((a, x) => a + (x.envio_proveedor || 0), 0);

  const tabla = `<div class="ds-card">
    <div class="ds-card-h"><div><div class="t">Ventas dropshipping ${isAdmin() ? `<button class="ds-btn sm ghost" style="margin-left:6px" onclick="dsFalaModal()">Productos Falabella${((DS.sync || {}).fala_sin || []).length ? ` · <span class="amber">${DS.sync.fala_sin.length} sin asociar</span>` : ""}</button>` : ""}</div><div class="d">Leídas de MercadoLibre (BOUN y KAT) y Falabella. Neto ML estimado = precio − comisión − envío cobrado por ML (antes de impuestos).</div></div><div class="ds-chips">${chips}</div></div>
    ${lista.length ? `<div class="ds-scroll"><table class="ds-table stack" style="min-width:860px">
      <thead><tr><th>Fecha</th><th>Producto</th><th class="c">Und</th><th>Envío</th><th>Estado</th><th class="r">Debes al proveedor</th><th class="r">Neto ML</th><th class="r">Utilidad</th>${isAdmin() ? "<th></th>" : ""}</tr></thead>
      <tbody>${rows}</tbody>
      <tfoot><tr><td colspan="2">${lista.length} venta(s)</td><td class="c">${sum(x => x.qty)}</td><td colspan="2"></td><td class="r">${cop(sum(x => x.debe))}</td><td class="r">${cop(sum(x => x.neto_ml))}</td><td class="r" style="color:var(--green)">${cop(sum(x => x.utilidad))}</td>${isAdmin() ? "<td></td>" : ""}</tr></tfoot>
    </table></div>` : `<div class="ds-empty">No hay ventas con este filtro.</div>`}
  </div>`;

  const pagosHtml = pagos.length ? pagos.map(p => `<div class="ds-ledger"><div class="ln"><span><b>${dsDay(p.fecha)}</b>${p.nota ? ` · <span class="muted">${esc(p.nota)}</span>` : ""}</span><span style="display:flex;gap:6px;align-items:center"><b class="green">−${cop(p.monto)}</b>${isAdmin() ? `<button class="ds-link" onclick="dsPagoBorrar('${esc(p.id)}')" title="Eliminar pago">✕</button>` : ""}</span></div></div>`).join("")
    : `<div class="ds-empty" style="padding:14px">Aún no hay pagos registrados.</div>`;
  const liq = `<div class="ds-card">
      <div class="ds-card-h"><div class="t">Liquidación · ${esc(DS.cfg.proveedor || "")}</div>${isAdmin() ? `<button class="ds-btn sm pri" onclick="dsPagoModal()">＋ Pago</button>` : ""}</div>
      <div class="ds-ledger">
        <div class="ln"><span>Productos (${all.filter(x => x.cuenta).reduce((a, x) => a + x.qty, 0)} u.)</span><b>${cop(prodTot)}</b></div>
        <div class="ln"><span>Envíos Flex (${flexN})</span><b>${cop(envTot)}</b></div>
        <div class="ln"><span>Envíos por agencia</span><b class="muted">$0</b></div>
        ${Math.abs((k.total_debe || 0) - prodTot - envTot) > 1 ? `<div class="ln"><span>Ajuste por tiquetes aprobados</span><b>${cop((k.total_debe || 0) - prodTot - envTot)}</b></div>` : ""}
        <div class="ln"><span>Pagos realizados</span><b class="green">${k.pagado ? "−" + cop(k.pagado) : "$0"}</b></div>
        <div class="ln tot"><span>Saldo a pagar</span><span>${cop(k.saldo)}</span></div>
      </div>
      <div style="font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;margin:16px 0 4px">Pagos</div>
      ${pagosHtml}
      <div class="ds-meta" style="margin-top:10px">Las ventas canceladas antes del despacho no se cobran. Si un envío Flex lleva varias órdenes (pack), el envío se paga una sola vez.</div>
    </div>`;
  return `<div class="ds-liq"><div style="min-width:0">${tabla}</div><div>${liq}</div></div>`;
}

// ── Ganadores ────────────────────────────────────────────────────────────────
function dsDrawGanadores() {
  const cfg = DS.cfg || {};
  const metaU = cfg.ganador_ventas30 || 15, metaM = cfg.ganador_margen_pct || 20;
  const prods = (DS.productos || []).slice().sort((a, b) =>
    (b.ganador - a.ganador) || (b.ventas30 - a.ventas30) || ((b.margen30 || -1) - (a.margen30 || -1)));
  const meter = (val, meta, ok) => {
    const w = Math.max(0, Math.min(100, meta ? val / meta * 100 : 0));
    return `<div class="ds-meter"><i style="width:${w}%;background:${ok ? "var(--green)" : w > 60 ? "var(--amber)" : "var(--dim)"}"></i></div>`;
  };
  const cards = prods.map(p => {
    const c = p.criterios || {};
    const migr = p.estado === "migrado";
    return `<div class="ds-win ${p.ganador ? "yes" : ""}" style="${migr ? "opacity:.65" : ""}">
      <div class="top">
        <div style="min-width:0"><span class="ds-sku">${esc(p.sku)}</span><div class="ds-name" style="margin-top:5px">${esc(p.nombre)}</div></div>
        ${migr ? `<span class="ds-pill v">En Bodega Bogotá</span>` : p.ganador ? `<span class="ds-pill g">★ Traer</span>` : `<span class="ds-pill m">En prueba</span>`}
      </div>
      <div class="ds-crit">
        <div class="row"><span>${c.ventas ? "✅" : "◻️"} Ventas 30 días</span><b>${dsN(p.ventas30)} / ${metaU}</b></div>
        ${meter(p.ventas30, metaU, c.ventas)}
        <div class="row"><span>${c.margen ? "✅" : "◻️"} Margen neto</span><b>${dsPct(p.margen30)} / ${metaM} %</b></div>
        ${meter(p.margen30 || 0, metaM, c.margen)}
        <div class="row"><span>${c.reclamos ? "✅" : "⚠️"} Reclamos por calidad</span><b style="color:${c.reclamos ? "var(--green)" : "#F0567A"}">${dsN(p.reclamos_calidad)}</b></div>
      </div>
      <div class="foot">
        <div class="ds-meta" style="margin:0">Utilidad 30 d <b style="color:var(--text)">${cop(p.util30)}</b> · total ${cop(p.util_total)}</div>
        ${isAdmin() ? (migr ? `<button class="ds-btn sm" onclick="dsReactivar('${esc(p.sku)}')">Volver a dropship</button>`
          : `<button class="ds-btn sm ${p.ganador ? "pri" : ""}" onclick="dsMigrarModal('${esc(p.sku)}')">→ Bodega Bogotá</button>`) : ""}
      </div>
    </div>`;
  }).join("");
  return `<div class="ds-card" style="margin-bottom:14px;padding:13px 16px">
      <div style="display:flex;gap:18px;flex-wrap:wrap;align-items:center;font-size:12px">
        <b>Un producto es ganador cuando cumple los 3:</b>
        <span>📈 ${metaU}+ unidades en 30 días</span><span>💰 margen neto ≥ ${metaM} %</span><span>🛡 0 reclamos por calidad</span>
        <span class="muted" style="margin-left:auto;font-size:11px">Margen neto = (neto ML − costo − envío Flex) ÷ precio de venta</span>
      </div></div>
    <div class="ds-wgrid">${cards || '<div class="ds-empty">Sin productos.</div>'}</div>`;
}

// ── Tarifas ──────────────────────────────────────────────────────────────────
function dsDrawTarifas() {
  const t = DS.tarifas || [];
  const rows = t.map(x => `<tr><td><b>${esc(x.zona)}</b></td><td class="r ds-num">${cop(x.tarifa)}</td><td class="ds-meta">${(x.claves || []).map(esc).join(" · ")}</td></tr>`).join("");
  return `<div class="ds-card">
    <div class="ds-card-h"><div><div class="t">Tarifas Flex · Derocha Express</div><div class="d">Se cobra solo en las ventas Flex, según la zona de entrega. Por agencia no se cobra nada y la recolección de $6.000 no aplica porque los productos ya están en la bodega del proveedor.</div></div>${isAdmin() ? `<button class="ds-btn sm" onclick="dsConfigModal('tarifas')">Editar tarifas</button>` : ""}</div>
    <div class="ds-scroll"><table class="ds-table" style="min-width:480px"><thead><tr><th>Zona</th><th class="r">Tarifa por envío</th><th>Se detecta por</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="ds-alert blue" style="margin-top:14px"><span class="ic">ℹ️</span><div>Condiciones del proveedor: paquetes de máximo 30×30×20 cm y 5 kg · entrega el mismo día hasta las 9:00 p. m. · dos intentos de entrega. Si un envío Flex cae en otra zona, la venta queda marcada <b>"Sin tarifa"</b> hasta que la ajustes.</div></div>
  </div>`;
}

// ── Acciones ─────────────────────────────────────────────────────────────────
async function dsSync() {
  try {
    const b = document.getElementById("dsSyncBtn");
    if (b) { b.disabled = true; b.innerHTML = '<span class="spinner"></span> Sincronizando…'; }
    await api("/dropship/sync", { method: "POST" });
    setTimeout(() => renderDropship(true), 2500);
  } catch (e) { alert(e.message); }
}

function dsStockModal(sku) {
  const p = (DS.productos || []).find(x => x.sku === sku); if (!p) return;
  openModal(`<h3>Stock del proveedor</h3>
    <div class="sub"><span class="ds-sku">${esc(p.sku)}</span> ${esc(p.nombre)}<br>Escribe las unidades que tiene el proveedor ahora (${p.proveedor_tipo === "derocha" ? "lo que te confirme De Rocha" : "lo que ves en Dropi"}).${p.sin_control ? " Al guardar, el motor empieza a manejar el stock de sus publicaciones." : ""} La app aplica el colchón del ${dsN(p.colchon_efectivo)} % y publica el resto.${(p.comparte_con || []).length ? `<br><b>🔗 Este stock es compartido:</b> también se actualiza en ${esc(p.comparte_con.join(", "))}.` : ""}</div>
    <div class="ds-form"><div class="full"><label>Unidades en la bodega del proveedor</label>
      <input id="dsStockIn" class="field" type="number" min="0" value="${p.stock_proveedor == null ? "" : p.stock_proveedor}" oninput="dsStockPrev(${Number(p.colchon_efectivo) || 0})"></div>
      <div class="full" id="dsStockPrev"></div></div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsStockSave('${esc(sku)}')">Guardar stock</button></div>`);
  dsStockPrev(Number(p.colchon_efectivo) || 0);
  setTimeout(() => { const i = document.getElementById("dsStockIn"); if (i) i.focus(); }, 50);
}
function dsStockPrev(pct) {
  const st = parseInt(document.getElementById("dsStockIn").value || "0", 10) || 0;
  const res = Math.max(Math.ceil(st * pct / 100), (DS.cfg.colchon_min || 0));
  const pub = Math.max(0, st - res);
  document.getElementById("dsStockPrev").innerHTML = `<div class="ds-alert blue" style="margin-top:2px"><span class="ic">🧮</span><div>Se van a publicar <b style="color:var(--green)">${dsN(pub)}</b> u. y quedan <b>${dsN(Math.min(st, res))}</b> u. de colchón.</div></div>`;
}
async function dsStockSave(sku) {
  const v = parseInt(document.getElementById("dsStockIn").value, 10);
  if (isNaN(v) || v < 0) return alert("Escribe un número válido.");
  try { await api("/dropship/productos/" + encodeURIComponent(sku) + "/stock", { method: "POST", body: JSON.stringify({ stock: v }) }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}

function dsItemsRows(items) {
  return (items && items.length ? items : [{ acct: "boun", item_id: "" }]).map(it => `
    <div class="ds-trow ds-itrow" style="grid-template-columns:118px 1fr 28px">
      <select class="field ds-it-acct"><option value="boun" ${it.acct !== "kat" ? "selected" : ""}>ML BOUN</option><option value="kat" ${it.acct === "kat" ? "selected" : ""}>ML KAT</option></select>
      <input class="field ds-it-id" placeholder="Pega el link de la publicación o el código MCO…" value="${esc(it.item_id || "")}"
        onpaste="setTimeout(()=>dsLeerML(this),30)" onchange="dsLeerML(this)">
      <button class="ds-link" onclick="this.parentNode.remove()" title="Quitar">✕</button>
      <div class="ds-it-info" style="grid-column:1/-1"></div>
    </div>`).join("");
}

function dsSkuSugerido(nombre, pref) {
  const stop = new Set(["DE", "PARA", "CON", "Y", "EL", "LA", "LOS", "LAS", "EN", "POR", "UN", "UNA", "DEL", "AL"]);
  const w = (nombre || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toUpperCase()
    .replace(/[^A-Z0-9 ]/g, " ").split(/\s+/).filter(x => x && !stop.has(x));
  return w.length ? "DS-" + (pref ? pref + "-" : "") + w.slice(0, 3).map((x, i) => i === 0 ? x.slice(0, 3) : x.slice(0, 7)).join("-") : "";
}

// SKU que no choque con uno existente: BASE, BASE-2, BASE-3… (excluye el propio al editar)
function dsSkuUnico(base, self) {
  if (!base) return "";
  const usados = new Set((DS.productos || []).map(x => (x.sku || "").toUpperCase()).filter(x => x !== (self || "").toUpperCase()));
  if (!usados.has(base.toUpperCase())) return base;
  let n = 2; while (usados.has((base + "-" + n).toUpperCase())) n++;
  return base + "-" + n;
}
// Limpia lo que se escriba en el SKU: solo letras, números y guiones. Nunca un link.
function dsSkuLimpio(v, esDR) {
  let t = (v || "").trim().toUpperCase();
  if (/HTTPS?:|WWW\.|\//.test(t)) return null;
  t = t.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[\s_.]+/g, "-").replace(/[^A-Z0-9-]/g, "").replace(/-{2,}/g, "-").replace(/^-+|-+$/g, "");
  if (!t) return "";
  if (!/^DS-/.test(t)) t = "DS-" + t;
  if (esDR && !/^DS-DR-/.test(t)) t = "DS-DR-" + t.slice(3);
  if (!esDR && /^DS-DR-/.test(t)) t = "DS-" + t.slice(6);
  return t;
}
// Aviso (no bloquea) cuando el link ya lo usa otro producto
function dsAvisoLink(r, prov) {
  const self = (document.getElementById("dsPDropi").dataset.self || "").toUpperCase();
  const otros = (r.usan_link || (r.ya_existe ? [{ sku: r.ya_existe, nombre: "" }] : [])).filter(x => (x.sku || "").toUpperCase() !== self);
  if (!otros.length) return "";
  const lista = otros.map(x => `<span class="ds-sku">${esc(x.sku)}</span>${x.nombre ? " " + esc(x.nombre) : ""}`).join(", ");
  return `<div class="ds-alert" style="margin-top:8px"><span class="ic">🔗</span><div>Este link de ${prov} ya está en ${lista}. <b>¿Crear otro con distinto enfoque?</b> Puedes seguir: tendrá su propio SKU, nombre, publicaciones y ventas, y <b>compartirá el stock del proveedor</b> (y su colchón) con ${otros.length > 1 ? "esos productos" : "ese producto"}.</div></div>`;
}

let DS_LINK_T = null;
function dsLinkDebounce(el) { clearTimeout(DS_LINK_T); DS_LINK_T = setTimeout(() => dsLeerLink(el), 350); }
const dsEsDerocha = v => /derocha\.(com\.co|ecometri\.shop)/i.test(v || "");
const dsEsMLProv = v => /mercadoli[bv]re\.com|(^|[^a-z])MCO-?\d{6,}/i.test(v || "");

// ① acepta link de Dropi, De Rocha (derocha.com.co) o de la tienda de De Rocha en MercadoLibre.
function dsLeerLink(el) {
  const v = (el.value || "").trim();
  const tipo = dsEsDerocha(v) ? "derocha" : dsEsMLProv(v) ? "ml" : "dropi";
  dsSetTipo(tipo);
  return tipo === "derocha" ? dsLeerDerocha(el) : tipo === "ml" ? dsLeerMLProv(el) : dsLeerDropi(el);
}

async function dsLeerMLProv(el) {
  const g = id => document.getElementById(id);
  const v = (el.value || "").trim(), box = g("dsPDropiInfo");
  if (!v) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="ds-meta" style="margin-top:6px"><span class="spinner" style="width:10px;height:10px"></span> Leyendo la publicación de De Rocha en MercadoLibre…</div>`;
  try {
    const r = await api("/dropship/leer-ml-proveedor", { method: "POST", body: JSON.stringify({ link: v }) });
    el.value = r.link;
    const aviso = dsAvisoLink(r, "De Rocha");
    if (r.nombre && !g("dsPNom").value.trim()) g("dsPNom").value = r.nombre;
    if (r.precio && !g("dsPCosto").value) g("dsPCosto").value = r.precio;
    g("dsPProv").value = "De Rocha";
    const sk = g("dsPSku");
    if (sk && (!sk.value.trim() || sk.dataset.auto === "1")) { sk.value = r.sku_sugerido || dsSkuUnico(dsSkuSugerido(r.nombre)); sk.dataset.auto = "1"; }
    box.innerHTML = aviso + `<div class="ds-alert blue" style="margin-top:8px"><span class="ic">✅</span>
      ${r.foto ? `<img src="${esc(r.foto)}" style="width:42px;height:42px;object-fit:cover;border-radius:8px;flex:none">` : ""}<div>
      <b>${esc(r.nombre)}</b><br>
      <span class="ds-meta">De Rocha · tienda ML <b>${esc(r.vendedor || "—")}</b> · ${esc(r.ref)} · Precio: <b>${r.precio ? cop(r.precio) : "—"}</b> · Stock en su publicación: <b>${r.stock_ml != null ? dsN(r.stock_ml) : "—"}</b>${r.estado && r.estado !== "active" ? ` · <span class="amber">${esc(r.estado)}</span>` : ""}${r.catalogo_ganador ? ` · <span class="amber">tomé la publicación ganadora del catálogo: revisa que sea de este vendedor</span>` : ""}</span>${r.parcial ? `<br><span class="amber">MercadoLibre no dejó leer todos los datos: revisa el nombre y escribe el costo. El producto se guarda igual.</span>` : ""}</div></div>`;
  } catch (e) { box.innerHTML = `<div class="ds-alert red" style="margin-top:8px"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div>`; }
}

function dsSetTipo(tipo) {
  const g = id => document.getElementById(id);
  if (!g("dsPTipo")) return;
  const prev = g("dsPTipo").value;
  g("dsPTipo").value = tipo;
  const dr = tipo === "derocha", mlp = tipo === "ml";
  if (g("dsPStockBox")) g("dsPStockBox").style.display = (dr || mlp) ? "" : "none";
  if (g("dsPStockHint")) g("dsPStockHint").innerHTML = "De Rocha no muestra inventario. Vacío: se registra igual y el motor <b>no toca</b> el stock de sus publicaciones en ML (lo manejas allá). Con un número, el motor lo maneja como en Dropi.";
  if (g("dsPCostoHint")) g("dsPCostoHint").textContent = dr ? "Se llena con el precio de De Rocha; cámbialo si te cobran otro." : mlp ? "Se llena con el precio de la publicación de De Rocha en ML; cámbialo si te cobran otro." : "Se llena con el precio de Dropi; cámbialo si el proveedor te cobra otro.";
  if (g("dsPProvLbl")) g("dsPProvLbl").textContent = (dr || mlp) ? "Proveedor" : "Proveedor / bodega en Dropi";
  if (dr || mlp) g("dsPDropi").value = "";
  if (dr || mlp) { if (!g("dsPProv").value.trim() || (prev !== "derocha" && prev !== "ml")) g("dsPProv").value = "De Rocha"; }
  else if ((prev === "derocha" || prev === "ml") && g("dsPProv").value === "De Rocha") g("dsPProv").value = "";
  const sk = g("dsPSku");   // ajusta la marca del SKU sugerido al cambiar de proveedor
  if (sk && sk.value) {
    if ((dr || mlp) && /^DS-(?!DR-)/i.test(sk.value)) sk.value = sk.value.replace(/^DS-/i, "DS-DR-");
    if (!(dr || mlp) && /^DS-DR-/i.test(sk.value)) sk.value = sk.value.replace(/^DS-DR-/i, "DS-");
  }
}

async function dsLeerDerocha(el) {
  const g = id => document.getElementById(id);
  const v = (el.value || "").trim(), box = g("dsPDropiInfo");
  if (!v) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="ds-meta" style="margin-top:6px"><span class="spinner" style="width:10px;height:10px"></span> Leyendo el producto en De Rocha…</div>`;
  try {
    const r = await api("/dropship/leer-derocha", { method: "POST", body: JSON.stringify({ link: v }) });
    el.value = r.link;
    const aviso = dsAvisoLink(r, "De Rocha");
    const sk = g("dsPSku");
    if (!r.leido) {
      box.innerHTML = aviso + `<div class="ds-alert" style="margin-top:8px"><span class="ic">ℹ️</span><div>Link de De Rocha reconocido (código <b>${esc(r.ref)}</b>), pero no se pudo leer la página (${esc(r.error || "")}). Escribe el nombre y el costo a mano: el SKU se arma con el nombre.</div></div>`;
      return;
    }
    if (r.nombre && !g("dsPNom").value.trim()) g("dsPNom").value = r.nombre;
    if (r.precio && !g("dsPCosto").value) g("dsPCosto").value = r.precio;
    if (sk && (!sk.value.trim() || sk.dataset.auto === "1")) { sk.value = r.sku_sugerido || dsSkuUnico(dsSkuSugerido(r.nombre, "DR")); sk.dataset.auto = "1"; }
    box.innerHTML = aviso + `<div class="ds-alert blue" style="margin-top:8px"><span class="ic">✅</span>
      ${r.foto ? `<img src="${esc(r.foto)}" style="width:42px;height:42px;object-fit:cover;border-radius:8px;flex:none">` : ""}<div>
      <b>${esc(r.nombre)}</b><br>
      <span class="ds-meta">De Rocha · código ${esc(r.ref)} · Precio: <b>${r.precio ? cop(r.precio) : "—"}</b> · Stock: <b>no lo muestra</b> (opcional)</span></div></div>`;
  } catch (e) { box.innerHTML = `<div class="ds-alert red" style="margin-top:8px"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div>`; }
}

// Si el nombre se escribe a mano (De Rocha sin lectura), sugiere el SKU.
function dsNomInput() {
  const g = id => document.getElementById(id), sk = g("dsPSku");
  if (!sk || !g("dsPTipo") || g("dsPTipo").value === "dropi") return;   // Dropi: sin cambios
  if (!sk.value.trim() || sk.dataset.auto === "1") {
    sk.value = dsSkuUnico(dsSkuSugerido(g("dsPNom").value, "DR"));
    sk.dataset.auto = "1";
  }
}

async function dsLeerDropi(el) {
  const g = id => document.getElementById(id);
  const v = (el.value || "").trim(), box = g("dsPDropiInfo");
  if (!v) { box.innerHTML = ""; return; }
  box.innerHTML = `<div class="ds-meta" style="margin-top:6px"><span class="spinner" style="width:10px;height:10px"></span> Leyendo el producto en Dropi…</div>`;
  try {
    const r = await api("/dropship/leer-dropi", { method: "POST", body: JSON.stringify({ link: v }) });
    g("dsPDropi").value = r.dropi_id;
    const aviso = dsAvisoLink(r, "Dropi");
    if (!r.leido) {
      box.innerHTML = aviso + `<div class="ds-alert" style="margin-top:8px"><span class="ic">ℹ️</span><div>ID <b>${esc(r.dropi_id)}</b> detectado, pero no se pudo leer de Dropi (${esc(r.error || "")}). Completa los datos a mano.</div></div>`;
      return;
    }
    if (r.nombre && !g("dsPNom").value.trim()) g("dsPNom").value = r.nombre;
    if (r.proveedor) g("dsPProv").value = r.proveedor;
    if (r.precio && !g("dsPCosto").value) g("dsPCosto").value = r.precio;
    const sk = g("dsPSku"); if (sk && (!sk.value.trim() || sk.dataset.auto === "1")) { sk.value = r.sku_sugerido || dsSkuUnico(dsSkuSugerido(r.nombre)); sk.dataset.auto = "1"; }
    box.innerHTML = aviso + `<div class="ds-alert blue" style="margin-top:8px"><span class="ic">✅</span><div>
      <b>${esc(r.nombre || "Producto " + r.dropi_id)}</b><br>
      <span class="ds-meta">ID ${esc(r.dropi_id)} · Proveedor: <b>${esc(r.proveedor || "—")}</b> · Stock: <b style="color:var(--green)">${dsN(r.stock)}</b> u. · Precio Dropi: <b>${r.precio ? cop(r.precio) : "—"}</b>${r.sugerido ? " · Sugerido " + cop(r.sugerido) : ""}</span></div></div>`;
  } catch (e) { box.innerHTML = `<div class="ds-alert red" style="margin-top:8px"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div>`; }
}

async function dsLeerML(el) {
  const row = el.closest(".ds-itrow"), info = row.querySelector(".ds-it-info"), v = (el.value || "").trim();
  if (!v) { info.innerHTML = ""; return; }
  info.innerHTML = `<div class="ds-meta" style="margin:2px 0 6px"><span class="spinner" style="width:10px;height:10px"></span> Leyendo la publicación…</div>`;
  try {
    const r = await api("/dropship/leer-ml", { method: "POST", body: JSON.stringify({ link: v, acct: row.querySelector(".ds-it-acct").value }) });
    el.value = r.item_id;
    if (!r.leido) { info.innerHTML = `<div class="ds-meta" style="margin:2px 0 6px;color:#E0A23C">${esc(r.error || "No se pudo leer")}</div>`; return; }
    if (r.acct) row.querySelector(".ds-it-acct").value = r.acct;
    const warn = r.ajena ? `<span style="color:#F0567A"> · ⚠️ No es de BOUN ni de KAT</span>` : "";
    const dup = r.ya_en ? `<span style="color:#E0A23C"> · ya está en ${esc(r.ya_en)}</span>` : "";
    const sku = r.seller_sku ? ` · SKU en ML: <b>${esc(r.seller_sku)}</b>` : ` · <span style="color:#E0A23C">sin SKU en ML</span>`;
    info.innerHTML = `<div style="display:flex;gap:10px;align-items:center;margin:2px 0 8px">
      ${r.foto ? `<img src="${esc(r.foto)}" style="width:38px;height:38px;object-fit:cover;border-radius:8px;flex:none">` : ""}
      <div class="ds-meta" style="line-height:1.35"><b style="color:var(--text,#F2ECE0)">${esc(r.titulo || r.item_id)}</b><br>
      ${r.acct ? (r.acct === "kat" ? "ML KAT" : "ML BOUN") : "Cuenta desconocida"} · ${r.precio ? cop(r.precio) : ""} · ${esc(r.estado || "")}${sku}${warn}${dup}</div></div>`;
    const nom = document.getElementById("dsPNom"); if (nom && !nom.value.trim() && r.titulo) nom.value = r.titulo;
    const sk = document.getElementById("dsPSku"); if (sk && r.seller_sku && /^DS-/i.test(r.seller_sku) && (!sk.value.trim() || sk.dataset.auto === "1")) { const ss = dsSkuLimpio(r.seller_sku); if (ss) { sk.value = dsSkuUnico(ss); sk.dataset.auto = "1"; } }
  } catch (e) { info.innerHTML = `<div class="ds-meta" style="margin:2px 0 6px;color:#F0567A">${esc(e.message)}</div>`; }
}

function dsProductoModal(sku) {
  const p = sku ? (DS.productos || []).find(x => x.sku === sku) : null;
  const isNew = !p;
  const dsTipo = p && (p.proveedor_tipo === "derocha" || p.proveedor_tipo === "ml") ? (p.link_ml && !p.link_derocha ? "ml" : "derocha") : "dropi";
  openModal(`<h3>${isNew ? "Nuevo producto dropshipping" : "Editar producto"}</h3>
    <div class="sub">${isNew ? "Pega el link del producto (Dropi, De Rocha o una publicación de la tienda de De Rocha en MercadoLibre) y el de nuestra publicación: el resto se llena solo." : `<span class="ds-sku">${esc(p.sku)}</span>${p.proveedor_tipo === "derocha" ? ' <span class="ds-pill v">De Rocha</span>' : ""}`}</div>
    <div class="ds-form">
      <div class="full"><label>① Link del producto <span class="ds-meta" style="font-weight:400">(Dropi · De Rocha · tienda de De Rocha en MercadoLibre)</span></label>
        <input id="dsPLink" class="field" placeholder="Dropi, derocha.com.co/shop/… ó articulo.mercadolibre.com.co/MCO-… (tienda De Rocha)" value="${esc(p ? (dsTipo === "derocha" ? (p.link_derocha || "") : dsTipo === "ml" ? (p.link_ml || "") : (p.link_dropi || "")) : "")}"
          onpaste="setTimeout(()=>dsLeerLink(this),30)" oninput="dsLinkDebounce(this)">
        <input id="dsPDropi" type="hidden" value="${esc(p && p.dropi_id ? p.dropi_id : "")}" data-self="${esc(p ? p.sku : "")}">
        <input id="dsPTipo" type="hidden" value="${dsTipo}">
        <div id="dsPDropiInfo"></div></div>
      <div class="full"><label>② Publicaciones donde se vende <span class="ds-meta" style="font-weight:400">(pega el link; la cuenta se detecta sola)</span></label><div id="dsPItems">${dsItemsRows(p ? p.ml_items : [])}</div>
        <button class="ds-btn sm ghost" style="margin-top:2px" onclick="document.getElementById('dsPItems').insertAdjacentHTML('beforeend',dsItemsRows([]))">＋ Otra publicación</button></div>
      <div><label>SKU</label><input id="dsPSku" class="field" placeholder="Se sugiere solo" style="text-transform:uppercase" value="${esc(p ? p.sku : "")}" oninput="this.dataset.auto=''"><div class="hint">${isNew ? "Se arma con el nombre. Empieza por DS- (De Rocha: DS-DR-); puedes escribir el tuyo. Ponlo igual en la publicación de ML." : "Puedes cambiarlo: se actualiza en sus ventas y en el inventario. Recuerda cambiarlo también en la publicación de ML."}</div></div>
      <div><label>Nombre</label><input id="dsPNom" class="field" value="${esc(p ? p.nombre : "")}" ${isNew ? 'oninput="dsNomInput()"' : ""}></div>
      <div><label>Costo por unidad <span class="ds-meta" style="font-weight:400">(lo que te cobra el proveedor)</span></label><input id="dsPCosto" class="field" type="number" min="0" value="${p ? p.costo : ""}"><div class="hint" id="dsPCostoHint">${dsTipo === "derocha" ? "Se llena con el precio de De Rocha; cámbialo si te cobran otro." : dsTipo === "ml" ? "Precio que te cobra De Rocha." : "Se llena con el precio de Dropi; cámbialo si el proveedor te cobra otro."}</div></div>
      ${isNew ? `<div id="dsPStockBox" style="display:none"><label>Stock inicial <span class="ds-meta" style="font-weight:400">(opcional)</span></label><input id="dsPStock" class="field" type="number" min="0" placeholder="Vacío = sin stock"><div class="hint" id="dsPStockHint">De Rocha no muestra inventario. Vacío: se registra igual y el motor <b>no toca</b> el stock de sus publicaciones en ML (lo manejas allá). Con un número, el motor lo maneja como en Dropi.</div></div>` : ""}
      <div><label id="dsPProvLbl">${dsTipo !== "dropi" ? "Proveedor" : "Proveedor / bodega en Dropi"}</label><input id="dsPProv" class="field" placeholder="Se llena con la bodega de Dropi (puedes corregirlo)" value="${esc(p ? p.proveedor_dropi || "" : "")}"></div>
      <div><label>Colchón propio (%)</label><input id="dsPCol" class="field" type="number" min="0" max="90" placeholder="${dsN(DS.cfg.colchon_pct)} (general)" value="${p && p.colchon_pct != null ? p.colchon_pct : ""}"><div class="hint">Vacío = usa el general.</div></div>
      ${!isNew ? `<div><label>Reclamos por calidad</label><input id="dsPRec" class="field" type="number" min="0" value="${p.reclamos_calidad || 0}"></div>
      <div><label>Estado</label><select id="dsPEst" class="field" ${p.estado === "migrado" ? "disabled" : ""}><option value="activo" ${p.estado === "activo" ? "selected" : ""}>Activo (se publica)</option><option value="pausado" ${p.estado === "pausado" ? "selected" : ""}>Pausado (publica 0)</option>${p.estado === "migrado" ? '<option selected>En Bodega Bogotá</option>' : ""}</select></div>` : ""}
      <div class="full"><label>Notas</label><textarea id="dsPNotas" class="field">${esc(p ? p.notas || "" : "")}</textarea></div>
    </div>
    <div class="ds-mrow">
      ${!isNew ? `<button class="ds-btn ghost" style="margin-right:auto;color:#F0567A" onclick="dsBorrar('${esc(p.sku)}')">Quitar de dropshipping</button>` : ""}
      <button class="ds-btn ghost" onclick="closeModal()">Cancelar</button>
      <button class="ds-btn pri" onclick="dsProductoSave(${isNew ? "null" : `'${esc(p.sku)}'`})">${isNew ? "Crear producto" : "Guardar"}</button></div>`, true);
  setTimeout(() => { const l = document.getElementById("dsPLink"); if (l && isNew) l.focus(); }, 60);
}

function dsMco(v) {
  const t = (v || "").trim().toUpperCase();
  const m = t.match(/(?:ITEM_ID(?:%3A|:|=)|WID=)MCO-?(\d{6,})/) || t.match(/MCO-?(\d{6,})/) || t.match(/^(\d{6,})$/);
  return m ? "MCO" + m[1] : "";
}

async function dsProductoSave(sku) {
  const g = id => document.getElementById(id);
  const items = [...document.querySelectorAll("#dsPItems .ds-trow")].map(r => ({
    acct: r.querySelector(".ds-it-acct").value,
    item_id: dsMco(r.querySelector(".ds-it-id").value)
  })).filter(x => x.item_id);
  const linkV = g("dsPLink").value.trim();
  const esDR = (g("dsPTipo") && g("dsPTipo").value === "derocha") || dsEsDerocha(linkV);
  const esMLP = !esDR && ((g("dsPTipo") && g("dsPTipo").value === "ml") || (!sku && dsEsMLProv(linkV)));
  const body = {
    nombre: g("dsPNom").value.trim(), costo: parseFloat(g("dsPCosto").value || "0") || 0,
    dropi_id: g("dsPDropi").value.trim() || null, proveedor_dropi: g("dsPProv").value.trim(),
    link_dropi: (linkV.startsWith("http") ? linkV : ""),
    ml_items: items, notas: g("dsPNotas").value,
  };
  if (esMLP) {
    if (!dsEsMLProv(linkV)) return alert("Pega el link de una publicación de la tienda de De Rocha en MercadoLibre.");
    delete body.dropi_id; delete body.link_dropi;
    const prevP = sku ? (DS.productos || []).find(x => x.sku === sku) : null;
    if (!prevP || (prevP.link_ml || "") !== linkV) body.link_ml = linkV;
    if (!sku) {
      body.proveedor_tipo = "derocha";
      const st = g("dsPStock") ? g("dsPStock").value.trim() : "";
      if (st !== "") body.stock_inicial = Math.max(0, parseInt(st, 10) || 0);
    }
  }
  if (esDR) {
    if (!dsEsDerocha(linkV)) return alert("Pega el link del producto de De Rocha (derocha.com.co).");
    delete body.dropi_id; delete body.link_dropi;
    body.link_derocha = linkV;
    if (!sku) {
      body.proveedor_tipo = "derocha";
      const st = g("dsPStock") ? g("dsPStock").value.trim() : "";
      if (st !== "") body.stock_inicial = Math.max(0, parseInt(st, 10) || 0);
    }
  }
  const col = g("dsPCol").value.trim();
  if (!body.nombre) return alert("El nombre es obligatorio.");
  try {
    const skuRaw = g("dsPSku").value.trim();
    // al editar, si no se tocó el SKU no se valida (los viejos con "/" se arreglan solos)
    const esDRall = esDR || esMLP;   // la tienda de De Rocha en ML también es De Rocha (DS-DR-)
    const skuIn = (sku && skuRaw.toUpperCase() === sku.toUpperCase()) ? sku.toUpperCase() : dsSkuLimpio(skuRaw, esDRall);
    if (skuIn === null) return alert("El SKU no puede ser un link. Usa algo como " + (dsSkuSugerido(body.nombre, esDRall ? "DR" : "") || "DS-NOMBRE-PRODUCTO") + ".");
    if (!sku) {
      body.sku = skuIn || dsSkuUnico(dsSkuSugerido(body.nombre, esDRall ? "DR" : ""));
      if (!body.sku) return alert("El SKU es obligatorio.");
      if ((DS.productos || []).some(x => (x.sku || "").toUpperCase() === body.sku.toUpperCase()))
        return alert("El SKU " + body.sku + " ya existe. Prueba con " + dsSkuUnico(body.sku) + ".");
      if (col !== "") body.colchon_pct = parseFloat(col);
      await api("/dropship/productos", { method: "POST", body: JSON.stringify(body) });
    } else {
      if (col === "") body.quitar_colchon_propio = true; else body.colchon_pct = parseFloat(col);
      if (g("dsPRec")) body.reclamos_calidad = parseInt(g("dsPRec").value || "0", 10);
      if (g("dsPEst") && !g("dsPEst").disabled) body.estado = g("dsPEst").value;
      if (skuIn && skuIn !== sku.toUpperCase()) {
        if ((DS.productos || []).some(x => x.sku !== sku && (x.sku || "").toUpperCase() === skuIn))
          return alert("El SKU " + skuIn + " ya existe. Prueba con " + dsSkuUnico(skuIn, sku) + ".");
        if (!confirm("¿Cambiar el SKU de " + sku + " a " + skuIn + "?\n\nSe actualiza en sus ventas y en el inventario. Cámbialo también en la publicación de ML.")) return;
        body.sku = skuIn;
      }
      await api("/dropship/productos/" + encodeURIComponent(sku), { method: "PATCH", body: JSON.stringify(body) });
    }
    closeModal(); renderDropship(true);
  } catch (e) { alert(e.message); }
}

async function dsBorrar(sku) {
  if (!confirm("¿Quitar " + sku + " de dropshipping? Se conserva su historial de ventas, pero deja de leerse su stock.")) return;
  try { await api("/dropship/productos/" + encodeURIComponent(sku), { method: "DELETE" }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}

function dsMigrarModal(sku) {
  const p = (DS.productos || []).find(x => x.sku === sku); if (!p) return;
  openModal(`<h3>Pasar a Bodega Bogotá</h3>
    <div class="sub"><span class="ds-sku">${esc(p.sku)}</span> ${esc(p.nombre)}</div>
    <div class="ds-ledger" style="margin-bottom:6px">
      <div class="ln"><span>Ventas 30 días</span><b>${dsN(p.ventas30)} u.</b></div>
      <div class="ln"><span>Margen neto</span><b>${dsPct(p.margen30)}</b></div>
      <div class="ln"><span>Reclamos por calidad</span><b>${dsN(p.reclamos_calidad)}</b></div>
    </div>
    <div class="ds-alert blue"><span class="ic">📦</span><div>El producto <b>conserva su SKU y su historial</b>. Desde ahora el motor de stock deja de leer al proveedor y publica lo que haya en tus bodegas: registra el ingreso de la mercancía en <b>Inventario</b>. Mientras no llegue, se publica 0.</div></div>
    ${p.ganador ? "" : `<div class="ds-alert"><span class="ic">⚠️</span><div>Este producto todavía no cumple los 3 criterios de ganador.</div></div>`}
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsMigrar('${esc(sku)}')">Confirmar paso a Bodega Bogotá</button></div>`);
}
async function dsMigrar(sku) {
  try { await api("/dropship/productos/" + encodeURIComponent(sku) + "/migrar", { method: "POST" }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsReactivar(sku) {
  if (!confirm("¿Volver a manejar " + sku + " por dropshipping? El motor vuelve a publicar el stock del proveedor.")) return;
  try { await api("/dropship/productos/" + encodeURIComponent(sku) + "/reactivar", { method: "POST" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}

function dsVentaModal(keyEnc) {
  const key = decodeURIComponent(keyEnc);
  const x = (DS.ventas || []).find(v => v.key === key); if (!x) return;
  openModal(`<h3>Ajustar venta</h3>
    <div class="sub">${dsAcct(x.acct)} #${esc(x.order_id)} · <span class="ds-sku">${esc(x.sku)}</span> · ${x.qty} u. · ${esc(x.envio === "flex" ? "Flex " + (x.zona || "") : "Agencia")}</div>
    <div class="ds-form">
      <div class="full"><label><input type="checkbox" id="dsVEx" ${x.excluir ? "checked" : ""}> No liquidar esta venta (no se le debe al proveedor)</label></div>
      <div class="full"><label>Valor del envío que cobra el proveedor</label><input id="dsVEnv" class="field" type="number" min="0" placeholder="Automático: ${x.envio === "flex" ? (x.tarifa_flex == null ? "sin tarifa" : x.tarifa_flex) : 0}" value="${x.envio_override != null ? x.envio_override : ""}"><div class="hint">Vacío = tarifa automática por zona.</div></div>
      <div class="full"><label>Nota</label><input id="dsVNota" class="field" value="${esc(x.nota || "")}" placeholder="Ej. compra de prueba"></div>
    </div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsVentaSave('${keyEnc}')">Guardar</button></div>`);
}
async function dsVentaSave(keyEnc) {
  const env = document.getElementById("dsVEnv").value.trim();
  const body = { excluir: document.getElementById("dsVEx").checked, nota: document.getElementById("dsVNota").value };
  if (env === "") body.quitar_override = true; else body.envio_override = parseFloat(env);
  try { await api("/dropship/ventas/" + keyEnc, { method: "PATCH", body: JSON.stringify(body) }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}

function dsPagoModal() {
  const k = (DS && DS.kpis) || {};
  const hoy = new Date(Date.now() - 5 * 3600e3).toISOString().slice(0, 10);
  openModal(`<h3>Registrar pago al proveedor</h3>
    <div class="sub">Saldo actual con ${esc((DS.cfg || {}).proveedor || "el proveedor")}: <b>${cop(k.saldo)}</b></div>
    <div class="ds-form">
      <div><label>Monto pagado</label><input id="dsPgM" class="field" type="number" min="1" value="${k.saldo > 0 ? k.saldo : ""}"></div>
      <div><label>Fecha</label><input id="dsPgF" class="field" type="date" value="${hoy}"></div>
      <div class="full"><label>Nota</label><input id="dsPgN" class="field" placeholder="Ej. transferencia Bancolombia · ventas hasta 7-nov"></div>
    </div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsPagoSave()">Registrar pago</button></div>`);
}
async function dsPagoSave() {
  const monto = parseFloat(document.getElementById("dsPgM").value || "0");
  if (!(monto > 0)) return alert("Escribe el monto.");
  try {
    await api("/dropship/pagos", { method: "POST", body: JSON.stringify({ monto, fecha: document.getElementById("dsPgF").value, nota: document.getElementById("dsPgN").value }) });
    closeModal(); renderDropship(true);
  } catch (e) { alert(e.message); }
}
async function dsPagoBorrar(id) {
  if (!confirm("¿Eliminar este pago?")) return;
  try { await api("/dropship/pagos/" + encodeURIComponent(id), { method: "DELETE" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}

function dsTarRow(t) {
  return `<div class="ds-trow">
    <input class="field ds-t-z" placeholder="Zona" value="${esc(t.zona || "")}">
    <input class="field ds-t-v" type="number" min="0" placeholder="Tarifa" value="${t.tarifa != null ? t.tarifa : ""}">
    <input class="field ds-t-k" placeholder="claves: usme, soacha…" value="${esc((t.claves || []).join(", "))}">
    <button class="ds-link" onclick="this.parentNode.remove()">✕</button></div>`;
}

function dsConfigModal(foco) {
  const c = DS.cfg || {};
  openModal(`<h3>Configuración de dropshipping</h3>
    <div class="sub">Conexión con Dropi, colchón de seguridad, criterios de ganador y tarifas del proveedor.</div>
    <div class="ds-form">
      <div class="full" style="font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.3px">Conexión con Dropi</div>
      <div class="full"><label>Token de integración ${DS.has_token ? '<span class="ds-pill g" style="margin-left:6px">guardado ✓</span>' : ""}</label>
        <textarea id="dsCTok" class="field" rows="3" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" name="ds-dropi-int-key" data-lpignore="true" data-1p-ignore style="font-family:ui-monospace,Menlo,monospace;font-size:11px;resize:vertical;-webkit-text-security:disc" placeholder="${DS.has_token ? "Ya hay un token guardado · pega uno nuevo para reemplazarlo" : "Pega aquí el token de Dropi → Mis Integraciones → Copiar"}" oninput="document.getElementById('dsCTokN').textContent=this.value.trim()?this.value.trim().length+' caracteres':''"></textarea><div id="dsCTokN" class="ds-meta" style="margin-top:2px"></div>
        <div class="hint">Se guarda en el servidor y nunca se vuelve a mostrar. ${DS.has_token ? '<a href="#" onclick="dsBorrarToken();return false" style="color:#F0567A">Borrar token</a>' : ""}</div>
        <div id="dsCTest"></div></div>
      <div><label>Leer Dropi cada (min)</label><input id="dsCSync" class="field" type="number" min="5" value="${c.sync_min || 15}"></div>
      <div><label>Ventas desde</label><input id="dsCDesde" class="field" type="date" value="${esc((c.desde || "").slice(0, 10))}"></div>
      <div class="full" style="font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;margin-top:6px">Stock publicable</div>
      <div><label>Colchón (% del stock que NO se publica)</label><input id="dsCCol" class="field" type="number" min="0" max="90" value="${c.colchon_pct}"></div>
      <div><label>Mínimo reservado (unidades)</label><input id="dsCMin" class="field" type="number" min="0" value="${c.colchon_min}"></div>
      <div class="full" style="font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;margin-top:6px">Ganadores</div>
      <div><label>Unidades en 30 días</label><input id="dsCGu" class="field" type="number" min="1" value="${c.ganador_ventas30}"></div>
      <div><label>Margen neto mínimo (%)</label><input id="dsCGm" class="field" type="number" min="0" value="${c.ganador_margen_pct}"></div>
      <div class="full"><label>Nombre del proveedor</label><input id="dsCProv" class="field" value="${esc(c.proveedor || "")}"></div>
      <div class="full" id="dsCTar" style="font-size:11px;font-weight:800;color:var(--muted);text-transform:uppercase;letter-spacing:.3px;margin-top:6px">Tarifas Flex por zona</div>
      <div class="full"><div class="ds-trow" style="font-size:10.5px;color:var(--muted);font-weight:700"><span>Zona</span><span>Tarifa</span><span>Palabras que la identifican</span><span></span></div>
        <div id="dsCTarRows">${(DS.tarifas || []).map(dsTarRow).join("")}</div>
        <button class="ds-btn sm ghost" onclick="document.getElementById('dsCTarRows').insertAdjacentHTML('beforeend',dsTarRow({}))">＋ Zona</button>
        <div class="hint">Las zonas específicas se revisan antes que Bogotá (p. ej. Usme tiene tarifa propia aunque es de Bogotá).</div></div>
    </div>
    <div class="ds-mrow">
      ${DS.has_token ? `<button class="ds-btn ghost" style="margin-right:auto" onclick="dsProbarDropi()">Probar conexión</button>` : ""}
      <button class="ds-btn ghost" onclick="closeModal()">Cancelar</button>
      <button class="ds-btn pri" onclick="dsConfigSave()">Guardar</button></div>`, true);
  if (foco === "tarifas") setTimeout(() => { const e = document.getElementById("dsCTar"); if (e) e.scrollIntoView({ block: "start" }); }, 60);
}
async function dsConfigSave() {
  const g = id => document.getElementById(id);
  const tarifas = [...document.querySelectorAll("#dsCTarRows .ds-trow")].map(r => ({
    zona: r.querySelector(".ds-t-z").value.trim(), tarifa: parseFloat(r.querySelector(".ds-t-v").value || "0") || 0,
    claves: r.querySelector(".ds-t-k").value.split(",").map(s => s.trim()).filter(Boolean)
  })).filter(t => t.zona && t.claves.length);
  const body = {
    proveedor: g("dsCProv").value.trim() || undefined,
    colchon_pct: parseFloat(g("dsCCol").value), colchon_min: parseInt(g("dsCMin").value || "0", 10),
    ganador_ventas30: parseInt(g("dsCGu").value || "15", 10), ganador_margen_pct: parseFloat(g("dsCGm").value || "20"),
    sync_min: parseInt(g("dsCSync").value || "15", 10), desde: g("dsCDesde").value || undefined, tarifas,
  };
  const tok = g("dsCTok").value.trim(); if (tok) body.dropi_token = tok;
  try {
    await api("/dropship/config", { method: "POST", body: JSON.stringify(body) });
    closeModal();
    if (tok) await api("/dropship/sync", { method: "POST" });
    renderDropship(true);
  } catch (e) { alert(e.message); }
}
async function dsBorrarToken() {
  if (!confirm("¿Borrar el token de Dropi? El stock queda en modo manual.")) return;
  try { await api("/dropship/config", { method: "POST", body: JSON.stringify({ borrar_token: true }) }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsProbarDropi() {
  const box = document.getElementById("dsCTest");
  box.innerHTML = `<div class="ds-meta" style="margin-top:6px"><span class="spinner" style="width:10px;height:10px"></span> Probando con Dropi…</div>`;
  try {
    const r = await api("/dropship/probar-dropi", { method: "POST" });
    box.innerHTML = r.ok
      ? `<div class="ds-alert blue" style="margin-top:8px"><span class="ic">✅</span><div>Conectado. <span class="ds-sku">${esc(r.sku)}</span> tiene <b>${dsN(r.stock)}</b> u. en Dropi${r.precio ? " · precio " + cop(r.precio) : ""}.</div></div>`
      : `<div class="ds-alert red" style="margin-top:8px"><span class="ic">⚠️</span><div>${esc(r.error || "No se pudo conectar")}${r.token_info ? `<div class="ds-meta" style="margin-top:4px">Token guardado: ${esc(String(r.token_info.largo))} caracteres · ${r.token_info.aud ? "tipo " + esc(r.token_info.aud) : esc(r.token_info.jwt || "")}</div>` : ""}${(r.intentos||[]).length ? `<details style="margin-top:6px"><summary style="cursor:pointer;opacity:.8">Ver intentos (${r.intentos.length})</summary><pre style="white-space:pre-wrap;font-size:11px;opacity:.85;margin:6px 0 0">${esc(r.intentos.join("\n"))}</pre></details>` : ""}</div></div>`;
  } catch (e) { box.innerHTML = `<div class="ds-alert red"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div>`; }
}

// ── Tiquetes y facturas electrónicas (De Rocha) ─────────────────────────────
// Derocha hace un tiquete POS con lo despachado → se sube aquí, se cruza con
// las ventas de ML (cantidades y costos), se aprueba y se registra el pago →
// luego llega la factura electrónica de uno o varios tiquetes y se adjunta.
const DS_TQ_EST = { pendiente: ["Por aprobar", "a"], aprobado: ["Aprobado · por pagar", "b"], pagado: ["Pagado", "g"] };
const DS_TQ_CR = {
  ok: ["Cuadra", "g"], precio: ["Precio distinto", "a"], faltan_ventas: ["Cobra más de lo vendido", "r"],
  sobran_ventas: ["Vendido sin cobrar", "a"], sin_sku: ["Sin producto", "r"], historico: ["Histórico", "m"],
};
let DS_TQ_OPEN = {};
const dsDian = c => c ? `https://catalogo-vpfe.dian.gov.co/document/searchqr?documentkey=${encodeURIComponent(c)}` : "";

function dsDrawTiquetes() {
  const tq = (DS.tiquetes || []).slice().sort((a, b) => (b.fecha || "").localeCompare(a.fecha || ""));
  const fx = DS.facturas || [];
  const sin = DS.ventas_sin_tiquete || [];
  const k = DS.kpis || {};
  const adm = isAdmin();
  const mini = (t, v, s, c) => `<div class="ds-kpi"><div class="k">${t}</div><div class="v" style="font-size:20px${c ? ";color:" + c : ""}">${v}</div><div class="s">${s}</div></div>`;
  const kp = `<div class="ds-kpis" style="grid-template-columns:repeat(4,1fr)">
    ${mini("Tiquetes por aprobar", dsN(k.tiq_por_aprobar), "revisa el cruce con las ventas", k.tiq_por_aprobar ? "var(--amber)" : "")}
    ${mini("Aprobados por pagar", cop(k.tiq_por_pagar), "listos para transferir", k.tiq_por_pagar ? "var(--blue)" : "")}
    ${mini("Pagados sin factura", cop(k.tiq_sin_factura), `${dsN(k.tiq_sin_factura_n)} tiquete(s) esperando factura electrónica`, k.tiq_sin_factura_n ? "var(--amber)" : "")}
    ${mini("Ventas sin tiquete", dsN(k.ventas_sin_tiquete), `${cop(k.ventas_sin_tiquete_valor)} estimado · desde el corte ${dsDay(DS.corte_conciliado)}`, "")}
  </div>`;
  const flow = `<div class="ds-flow" style="grid-template-columns:repeat(5,1fr)">
    <div class="ds-step"><div class="n">01</div><div class="t">Tiquete de De Rocha</div><div class="d">Sube el PDF del POS con lo despachado.</div></div>
    <div class="ds-step"><div class="n">02</div><div class="t">Cruce con ventas</div><div class="d">Cada producto contra las ventas de ML: cantidad y costo.</div></div>
    <div class="ds-step"><div class="n">03</div><div class="t">Aprobar pago</div><div class="d">Queda congelado el cruce; el saldo pasa a ser el del tiquete.</div></div>
    <div class="ds-step"><div class="n">04</div><div class="t">Registrar pago</div><div class="d">Entra a la liquidación como pago al proveedor.</div></div>
    <div class="ds-step"><div class="n">05</div><div class="t">Factura electrónica</div><div class="d">Se adjunta a uno o varios tiquetes y se verifica.</div></div>
  </div>`;
  const acts = adm ? `<div style="display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 4px">
      <label class="ds-btn pri" style="cursor:pointer">＋ Subir tiquete (PDF)<input type="file" accept="application/pdf,.pdf" multiple style="display:none" onchange="dsTqSubir(this)"></label>
      <label class="ds-btn" style="cursor:pointer">＋ Factura electrónica (PDF / XML)<input type="file" accept="application/pdf,.pdf,.xml,text/xml" multiple style="display:none" onchange="dsFxSubir(this)"></label>
      <span id="dsTqMsg" class="ds-meta" style="align-self:center"></span>
    </div>` : "";
  const cards = tq.length ? tq.map(dsTqCard).join("") : `<div class="ds-card"><div class="ds-empty">Aún no hay tiquetes. Sube el PDF del tiquete que envía De Rocha.</div></div>`;
  const sinHtml = `<div class="ds-card">
    <div class="ds-card-h"><div><div class="t">Ventas sin tiquete</div><div class="d">Ventas después del corte conciliado que ningún tiquete cubre todavía. Las marcadas ⚠️ son anteriores al último tiquete: De Rocha no las cobró (¿pendientes o no despachadas?).</div></div></div>
    ${sin.length ? `<div class="ds-scroll"><table class="ds-table stack" style="min-width:640px"><thead><tr><th>Fecha</th><th>Producto</th><th class="c">Und</th><th>Estado</th><th class="r">Estimado app</th></tr></thead><tbody>
      ${sin.map(x => { const [el, ec] = DS_EST[x.estado] || [x.estado || "—", "m"]; return `<tr>
        <td style="white-space:nowrap">${x.antes_ultimo ? "⚠️ " : ""}<b>${dsDay(x.fecha)}</b><div class="ds-meta">${dsAcct(x.acct)} ${dsOrd(x.acct, x.order_id)}</div></td>
        <td><span class="ds-sku">${esc(x.sku)}</span><div class="ds-meta">${esc(x.titulo || "")}</div></td>
        <td class="c ds-num">${x.qty}</td><td><span class="ds-pill ${ec}">${esc(el)}</span></td><td class="r ds-num">${cop(x.debe)}</td></tr>`; }).join("")}
      </tbody></table></div>` : `<div class="ds-empty">Todas las ventas posteriores al corte están en algún tiquete.</div>`}
  </div>`;
  const fxHtml = `<div class="ds-card">
    <div class="ds-card-h"><div><div class="t">Facturas electrónicas</div><div class="d">Cada factura debe cubrir exactamente sus tiquetes (valor y unidades). Verifícala en la DIAN con el CUFE.</div></div></div>
    ${fx.length ? fx.map(dsFxRow).join("") : `<div class="ds-empty">Aún no hay facturas electrónicas adjuntas.</div>`}
  </div>`;
  return kp + flow + acts + cards + sinHtml + fxHtml;
}

function dsTqCard(t) {
  const adm = isAdmin();
  const [el, ec] = t.historico ? ["Histórico · conciliado por corte", "m"] : (DS_TQ_EST[t.estado] || [t.estado, "m"]);
  const open = DS_TQ_OPEN[t.id] ?? (t.estado === "pendiente");
  const editable = adm && t.estado === "pendiente" && !t.historico;
  const prods = (DS.productos || []).filter(p => p.estado !== "migrado").sort((a, b) => a.sku.localeCompare(b.sku));
  const opts = sel => `<option value="">— elegir producto —</option>` + prods.map(p => `<option value="${esc(p.sku)}" ${p.sku === sel ? "selected" : ""}>${esc(p.sku)} · ${esc((p.nombre || "").slice(0, 40))}</option>`).join("");
  const rows = (t.lineas || []).map((l, i) => {
    const [cl, cc] = DS_TQ_CR[l.estado_cruce] || [l.estado_cruce, "m"];
    const sku = l.sku || l.sku_efectivo || "";
    const skuCell = editable
      ? `<select class="field" style="height:30px;font-size:11.5px;max-width:250px" onchange="dsTqSku('${t.id}',${i},this.value)">${opts(sku)}</select>${!l.sku && l.sku_sugerido ? `<div class="ds-meta">sugerido automáticamente</div>` : ""}`
      : (sku ? `<span class="ds-sku">${esc(sku)}</span>` : `<span class="muted">—</span>`);
    const vlist = (l.ventas_det || []).map(v => `${dsAcct(v.acct)} ${dsOrd(v.acct, v.order_id)} ${dsDay(v.fecha)} · ${v.qty} u. · ${esc(v.estado || "")}`).join("<br>");
    return `<tr>
      <td style="min-width:180px"><b style="font-size:12px">${esc(l.nombre)}</b>${l.producto && sku ? `<div class="ds-meta">${esc(l.producto.slice(0, 60))}</div>` : ""}</td>
      <td>${skuCell}</td>
      <td class="c ds-num">${l.qty}</td>
      <td class="c ds-num" style="color:${l.qty_ventas === l.qty ? "var(--green)" : "var(--amber)"}">${t.historico ? "—" : l.qty_ventas}</td>
      <td class="r"><div class="ds-num">${cop(l.total)}</div><div class="ds-meta">${cop(l.unit)} c/u${l.costo_app != null && Math.abs(l.costo_app - l.unit) > 1 ? ` · app ${cop(l.costo_app)}` : ""}</div></td>
      <td class="r"><div class="ds-num">${t.historico ? "—" : cop(l.debe_app)}</div>${!t.historico && l.dif_valor ? `<div class="ds-meta" style="color:${l.dif_valor > 0 ? "#F0567A" : "var(--green)"}">${l.dif_valor > 0 ? "+" : ""}${cop(l.dif_valor)}</div>` : ""}</td>
      <td><span class="ds-pill ${cc}">${esc(cl)}</span>${vlist ? `<div class="ds-meta" style="margin-top:4px;line-height:1.5">${vlist}</div>` : ""}</td>
    </tr>`;
  }).join("");
  const facts = (t.facturas || []).map(f => `<span class="ds-pill g">🧾 ${esc(f.numero)}</span>`).join(" ");
  const btns = [];
  if (t.doc_id) btns.push(`<button class="ds-btn sm" onclick="dsDocVer('${t.doc_id}')">Ver PDF</button>`);
  if (adm && !t.historico) {
    if (t.estado === "pendiente") btns.push(`<button class="ds-btn sm pri" onclick="dsTqAprobar('${t.id}')">✓ Aprobar pago</button>`);
    if (t.estado === "aprobado") btns.push(`<button class="ds-btn sm pri" onclick="dsTqPagoModal('${t.id}')">＄ Registrar pago</button>`, `<button class="ds-btn sm ghost" onclick="dsTqReabrir('${t.id}')">Reabrir</button>`);
  }
  if (adm && (t.estado !== "pagado" || t.historico)) btns.push(`<button class="ds-link" onclick="dsTqBorrar('${t.id}')" title="Eliminar tiquete">✕</button>`);
  const dif = t.historico ? "" : `<span class="ds-meta">App estimaba ${cop(t.debe_app)} · ${t.dif_valor ? `<b style="color:${t.dif_valor > 0 ? "#F0567A" : "var(--green)"}">${t.dif_valor > 0 ? "+" : ""}${cop(t.dif_valor)}</b>` : "<b class='green'>sin diferencia</b>"}</span>`;
  return `<div class="ds-card">
    <div class="ds-card-h" style="cursor:pointer" onclick="DS_TQ_OPEN['${t.id}']=!${open};drawDropship()">
      <div style="min-width:0">
        <div class="t">Tiquete ${esc(t.numero || "")} <span class="ds-pill ${ec}" style="margin-left:6px">${esc(el)}</span> ${facts || (t.estado === "pagado" ? `<span class="ds-pill a">sin factura</span>` : "")}</div>
        <div class="d">${dsDay(t.fecha)} · ${t.qty_total} u. ${t.historico ? "" : `· ${t.qty_ventas} cruzadas con ventas`} · ${t.n_alertas ? `<span class="amber">${t.n_alertas} producto(s) con diferencia</span>` : (t.historico ? "" : "<span class='green'>todo cuadra</span>")}${t.aprobado_por ? ` · aprobado por ${esc(t.aprobado_por)}` : ""}</div>
      </div>
      <div style="text-align:right"><div style="font-size:18px;font-weight:800">${cop(t.total)}</div>${dif}</div>
    </div>
    ${open ? `<div class="ds-scroll"><table class="ds-table stack" style="min-width:900px">
      <thead><tr><th>Producto en el tiquete</th><th>SKU BOUN</th><th class="c">Cobra</th><th class="c">Vendidas</th><th class="r">Tiquete</th><th class="r">App estimaba</th><th>Cruce / ventas</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
      ${t.sin_venta_valor ? `<div class="ds-alert" style="margin-top:10px"><span class="ic">⚠️</span><div>Este tiquete cobra <b>${cop(t.sin_venta_valor)}</b> que no corresponde a ventas registradas (se suma al saldo igual, por estar aprobado).</div></div>` : ""}
      <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:10px;flex-wrap:wrap">${btns.join("")}</div>` : ""}
  </div>`;
}

function dsFxRow(f) {
  const adm = isAdmin();
  const ok = f.estado_cruce === "ok";
  const tqs = (f.tiquetes_det || []).map(t => `${esc(t.numero)} (${cop(t.total)})`).join(" + ") || "<span class='amber'>sin tiquetes vinculados</span>";
  return `<div class="ds-ledger" style="border-bottom:1px solid var(--border);padding:10px 0">
    <div class="ln" style="border:none;align-items:flex-start;gap:10px;flex-wrap:wrap">
      <div style="min-width:0">
        <b>🧾 ${esc(f.numero)}</b> · ${dsDay(f.fecha)} · <b>${cop(f.total)}</b>
        ${f.estado_cruce === "inventario" ? `<span class="ds-pill v" style="margin-left:6px">Compra de inventario (Full)</span>` : `<span class="ds-pill ${ok ? "g" : f.estado_cruce === "sin_tiquetes" ? "a" : "r"}" style="margin-left:6px">${ok ? "Cuadra con sus tiquetes" : f.estado_cruce === "sin_tiquetes" ? "Sin tiquetes" : "Diferencia " + cop(f.dif)}</span>`}
        ${f.verificada_dian ? `<span class="ds-pill g">✓ DIAN</span>` : `<span class="ds-pill m">DIAN sin verificar</span>`}
        <div class="ds-meta" style="margin-top:3px">${f.estado_cruce === "inventario" ? "Mercancía comprada para inventario propio: no entra al saldo de dropshipping" : "Tiquetes: " + tqs}${f.qty_factura ? ` · ${f.qty_factura} u. factura / ${f.qty_tiquetes} u. tiquetes` : ""}${f.iva ? ` · IVA ${cop(f.iva)}` : ""}</div>
        ${f.cufe ? `<div class="ds-meta" style="word-break:break-all">CUFE ${esc(f.cufe.slice(0, 24))}… <a href="${dsDian(f.cufe)}" target="_blank" rel="noopener">verificar en la DIAN ↗</a></div>` : ""}
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        ${f.doc_id ? `<button class="ds-btn sm" onclick="dsDocVer('${f.doc_id}')">PDF</button>` : ""}
        ${f.xml_doc_id ? `<button class="ds-btn sm" onclick="dsDocVer('${f.xml_doc_id}')">XML</button>` : ""}
        ${adm ? `<button class="ds-btn sm" onclick="dsFxModal('${f.id}')">Tiquetes</button>
        ${f.verificada_dian ? "" : `<button class="ds-btn sm ghost" onclick="dsFxDian('${f.id}')" title="Marcar como verificada en el catálogo de la DIAN">✓ DIAN</button>`}
        <button class="ds-link" onclick="dsFxBorrar('${f.id}')" title="Eliminar factura">✕</button>` : ""}
      </div>
    </div>
  </div>`;
}

// — Lectura de PDF en el navegador (pdf.js) —
let DS_PDFJS = null;
function dsPdfJs() {
  if (DS_PDFJS) return DS_PDFJS;
  DS_PDFJS = new Promise((ok, ko) => {
    const s = document.createElement("script");
    s.src = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js";
    s.onload = () => { window.pdfjsLib.GlobalWorkerOptions.workerSrc = "https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js"; ok(window.pdfjsLib); };
    s.onerror = () => { DS_PDFJS = null; ko(new Error("No se pudo cargar el lector de PDF")); };
    document.head.appendChild(s);
  });
  return DS_PDFJS;
}
async function dsPdfTexto(file) {
  const lib = await dsPdfJs();
  const pdf = await lib.getDocument({ data: await file.arrayBuffer() }).promise;
  const out = [];
  for (let n = 1; n <= pdf.numPages; n++) {
    const pg = await pdf.getPage(n);
    const tc = await pg.getTextContent();
    const rows = [];
    tc.items.forEach(it => {
      if (!it.str || !it.str.trim()) return;
      const y = it.transform[5], x = it.transform[4];
      let r = rows.find(r => Math.abs(r.y - y) <= 2.5);
      if (!r) { r = { y, items: [] }; rows.push(r); }
      r.items.push({ x, s: it.str });
    });
    rows.sort((a, b) => b.y - a.y).forEach(r => out.push(r.items.sort((a, b) => a.x - b.x).map(i => i.s).join(" ")));
  }
  return out.join("\n");
}
const dsB64 = file => new Promise((ok, ko) => { const fr = new FileReader(); fr.onload = () => ok(String(fr.result)); fr.onerror = ko; fr.readAsDataURL(file); });

async function dsTqSubir(inp) {
  const files = [...inp.files]; inp.value = "";
  const msg = document.getElementById("dsTqMsg");
  let ok = 0; const errs = [];
  for (const f of files) {
    try {
      if (msg) msg.innerHTML = `<span class="spinner"></span> Leyendo ${esc(f.name)}…`;
      const texto = await dsPdfTexto(f);
      await api("/dropship/tiquetes", { method: "POST", body: JSON.stringify({ texto, archivo_b64: await dsB64(f), nombre_archivo: f.name }) });
      ok++;
    } catch (e) { errs.push(f.name + ": " + e.message); }
  }
  if (msg) msg.textContent = "";
  if (errs.length) alert(errs.join("\n"));
  if (ok) { DS_TAB = "tiquetes"; renderDropship(true); }
}

async function dsTqSku(tid, idx, sku) {
  try { await api("/dropship/tiquetes/" + tid, { method: "PATCH", body: JSON.stringify({ lineas: [{ idx, sku }] }) }); renderDropship(true); }
  catch (e) { alert(e.message); renderDropship(true); }
}
async function dsTqAprobar(tid) {
  const t = (DS.tiquetes || []).find(x => x.id === tid); if (!t) return;
  const aviso = t.n_alertas ? `\n\n⚠️ ${t.n_alertas} producto(s) no cuadran con las ventas. Si apruebas, se le debe a De Rocha lo que dice el tiquete.` : "";
  if (!confirm(`¿Aprobar el pago del tiquete ${t.numero} por ${cop(t.total)}?${aviso}`)) return;
  try { await api(`/dropship/tiquetes/${tid}/aprobar`, { method: "POST" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsTqReabrir(tid) {
  if (!confirm("¿Reabrir el tiquete? Se vuelve a calcular el cruce con las ventas.")) return;
  try { await api(`/dropship/tiquetes/${tid}/reabrir`, { method: "POST" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsTqBorrar(tid) {
  if (!confirm("¿Eliminar este tiquete y su PDF?")) return;
  try { await api(`/dropship/tiquetes/${tid}`, { method: "DELETE" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}
function dsTqPagoModal(tid) {
  const t = (DS.tiquetes || []).find(x => x.id === tid); if (!t) return;
  const hoy = new Date(Date.now() - 5 * 3600e3).toISOString().slice(0, 10);
  openModal(`<h3>Registrar pago del tiquete ${esc(t.numero)}</h3>
    <div class="sub">Aprobado por ${esc(t.aprobado_por || "—")} · total del tiquete <b>${cop(t.total)}</b></div>
    <div class="ds-form">
      <div><label>Monto pagado</label><input id="dsTqM" class="field" type="number" min="1" value="${t.total}"></div>
      <div><label>Fecha del pago</label><input id="dsTqF" class="field" type="date" value="${hoy}"></div>
      <div class="full"><label>Nota</label><input id="dsTqN" class="field" placeholder="Ej. transferencia Bancolombia"></div>
    </div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsTqPagoSave('${tid}')">Registrar pago</button></div>`);
}
async function dsTqPagoSave(tid) {
  const monto = parseFloat(document.getElementById("dsTqM").value || "0");
  if (!(monto > 0)) return alert("Escribe el monto.");
  try {
    await api(`/dropship/tiquetes/${tid}/pago`, { method: "POST", body: JSON.stringify({ monto, fecha: document.getElementById("dsTqF").value, nota: document.getElementById("dsTqN").value }) });
    closeModal(); renderDropship(true);
  } catch (e) { alert(e.message); }
}

async function dsDocVer(did) {
  try {
    const d = await api("/dropship/docs/" + did);
    const bin = atob(d.b64); const u8 = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
    const url = URL.createObjectURL(new Blob([u8], { type: d.mime || "application/pdf" }));
    window.open(url, "_blank");
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (e) { alert(e.message); }
}

// — Facturas —
let DS_FX_TMP = null;
async function dsFxSubir(inp) {
  const files = [...inp.files]; inp.value = "";
  if (!files.length) return;
  const pdf = files.find(f => /pdf$/i.test(f.name) || f.type === "application/pdf");
  const xml = files.find(f => /xml$/i.test(f.name) || /xml/.test(f.type));
  const msg = document.getElementById("dsTqMsg");
  try {
    if (msg) msg.innerHTML = `<span class="spinner"></span> Leyendo la factura…`;
    const body = { tiquetes: [] };
    let info = {};
    if (pdf) {
      body.texto = await dsPdfTexto(pdf); body.archivo_b64 = await dsB64(pdf); body.nombre_archivo = pdf.name; body.mime = "application/pdf";
      info = await api("/dropship/facturas/leer", { method: "POST", body: JSON.stringify({ texto: body.texto }) });
    }
    if (xml) {
      body.xml_b64 = await dsB64(xml); body.xml_nombre = xml.name;
      const tx = await xml.text();
      const g = rx => (tx.match(rx) || [])[1] || "";
      info.numero = info.numero || g(/<cbc:ID[^>]*>([A-Z]{1,6}\d+)<\/cbc:ID>/);
      info.cufe = info.cufe || g(/<cbc:UUID[^>]*>([0-9a-fA-F]{60,})<\/cbc:UUID>/).toLowerCase();
      info.fecha = info.fecha || g(/<cbc:IssueDate>(\d{4}-\d{2}-\d{2})<\/cbc:IssueDate>/);
      const tt = g(/<cbc:PayableAmount[^>]*>([\d.]+)<\/cbc:PayableAmount>/); if (!info.total && tt) info.total = Math.round(parseFloat(tt));
    }
    DS_FX_TMP = { body, info };
    dsFxNuevaModal();
  } catch (e) { alert(e.message); }
  if (msg) msg.textContent = "";
}
function dsFxTqChecks(sel) {
  const tq = (DS.tiquetes || []).slice().sort((a, b) => (a.fecha || "").localeCompare(b.fecha || ""));
  return tq.map(t => `<label style="display:flex;gap:8px;align-items:center;padding:5px 0;border-bottom:1px dashed var(--border);font-size:12.5px">
    <input type="checkbox" class="dsFxT" value="${t.id}" data-total="${t.total}" ${sel.includes(t.id) ? "checked" : ""} onchange="dsFxSuma()">
    <span style="flex:1">Tiquete <b>${esc(t.numero)}</b> · ${dsDay(t.fecha)} ${t.historico ? "· histórico" : ""} · ${esc((DS_TQ_EST[t.estado] || [t.estado])[0])}${(t.facturas || []).length ? ` · ya en ${t.facturas.map(f => esc(f.numero)).join(", ")}` : ""}</span><b>${cop(t.total)}</b></label>`).join("") || `<div class="ds-empty">No hay tiquetes cargados.</div>`;
}
function dsFxSuma() {
  const el = document.getElementById("dsFxSum"); if (!el) return;
  const s = [...document.querySelectorAll(".dsFxT:checked")].reduce((a, c) => a + parseFloat(c.dataset.total || 0), 0);
  const tot = parseFloat((document.getElementById("dsFxTot") || {}).value || 0);
  el.innerHTML = `Suma de tiquetes: <b>${cop(s)}</b> · factura <b>${cop(tot)}</b> · ${Math.abs(s - tot) <= 2 ? "<span class='green'>cuadra ✓</span>" : `<span style="color:#F0567A">diferencia ${cop(tot - s)}</span>`}`;
}
function dsFxNuevaModal() {
  const { info } = DS_FX_TMP;
  // preselecciona tiquetes sin factura cuya suma da el total de la factura
  const libres = (DS.tiquetes || []).filter(t => !(t.facturas || []).length).sort((a, b) => (a.fecha || "").localeCompare(b.fecha || ""));
  let sel = [];
  const exacto = libres.find(t => Math.abs(t.total - (info.total || 0)) <= 2);
  if (exacto) sel = [exacto.id];
  else if (Math.abs(libres.reduce((a, t) => a + t.total, 0) - (info.total || 0)) <= 2) sel = libres.map(t => t.id);
  openModal(`<h3>Adjuntar factura electrónica</h3>
    <div class="sub">Revisa lo que se leyó del documento y elige los tiquetes que cubre.</div>
    <div class="ds-form">
      <div><label>Número</label><input id="dsFxNum" class="field" value="${esc(info.numero || "")}"></div>
      <div><label>Fecha</label><input id="dsFxFec" class="field" type="date" value="${esc(info.fecha || "")}"></div>
      <div><label>Total</label><input id="dsFxTot" class="field" type="number" value="${info.total || ""}" oninput="dsFxSuma()"></div>
      <div><label>IVA</label><input class="field" disabled value="${info.iva ? cop(info.iva) : "—"}"></div>
      <div class="full"><label>CUFE</label><input id="dsFxCufe" class="field" value="${esc(info.cufe || "")}"><div class="hint">${info.emisor_nit ? "Emisor NIT " + esc(info.emisor_nit) + (info.emisor_nit !== "901504457" ? " ⚠️ no es De Rocha" : " · De Rocha ✓") : ""}${info.receptor_nit ? " · Receptor NIT " + esc(info.receptor_nit) + (info.receptor_nit !== "900858686" ? " ⚠️ no es INOUT" : " · INOUT ✓") : ""}</div></div>
      <div class="full"><label style="display:flex;gap:8px;align-items:center;text-transform:none"><input type="checkbox" id="dsFxInv" onchange="document.getElementById('dsFxTqBox').style.display=this.checked?'none':''"> Es una <b>compra de inventario</b> (mercancía propia, p. ej. para enviar a Full) — no corresponde a tiquetes de dropshipping</label></div>
      <div class="full" id="dsFxTqBox"><label>Tiquetes que cubre</label><div style="max-height:220px;overflow:auto">${dsFxTqChecks(sel)}</div><div id="dsFxSum" class="ds-meta" style="margin-top:6px"></div></div>
    </div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsFxGuardar()">Guardar factura</button></div>`, true);
  dsFxSuma();
}
async function dsFxGuardar() {
  const b = Object.assign({}, DS_FX_TMP.body, {
    numero: document.getElementById("dsFxNum").value.trim(), fecha: document.getElementById("dsFxFec").value,
    total: parseFloat(document.getElementById("dsFxTot").value || "0") || null, cufe: document.getElementById("dsFxCufe").value.trim(),
    tiquetes: [...document.querySelectorAll(".dsFxT:checked")].map(c => c.value),
    tipo: (document.getElementById("dsFxInv") || {}).checked ? "inventario" : "dropshipping",
  });
  try { await api("/dropship/facturas", { method: "POST", body: JSON.stringify(b) }); closeModal(); DS_FX_TMP = null; DS_TAB = "tiquetes"; renderDropship(true); }
  catch (e) { alert(e.message); }
}
function dsFxModal(fid) {
  const f = (DS.facturas || []).find(x => x.id === fid); if (!f) return;
  openModal(`<h3>Tiquetes de la factura ${esc(f.numero)}</h3>
    <div class="sub">Total factura <b>${cop(f.total)}</b></div>
    <input type="hidden" id="dsFxTot" value="${f.total}">
    <div style="max-height:300px;overflow:auto">${dsFxTqChecks(f.tiquetes || [])}</div><div id="dsFxSum" class="ds-meta" style="margin-top:6px"></div>
    <div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cancelar</button><button class="ds-btn pri" onclick="dsFxTqSave('${fid}')">Guardar</button></div>`, true);
  dsFxSuma();
}
async function dsFxTqSave(fid) {
  const tiquetes = [...document.querySelectorAll(".dsFxT:checked")].map(c => c.value);
  try { await api("/dropship/facturas/" + fid, { method: "PATCH", body: JSON.stringify({ tiquetes }) }); closeModal(); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsFxDian(fid) {
  const f = (DS.facturas || []).find(x => x.id === fid); if (!f) return;
  if (f.cufe) window.open(dsDian(f.cufe), "_blank");
  if (!confirm("¿La factura aparece en el catálogo de la DIAN con emisor De Rocha, receptor INOUT y el mismo total? Márcala como verificada.")) return;
  try { await api("/dropship/facturas/" + fid, { method: "PATCH", body: JSON.stringify({ verificada_dian: true }) }); renderDropship(true); }
  catch (e) { alert(e.message); }
}
async function dsFxBorrar(fid) {
  if (!confirm("¿Eliminar esta factura y sus archivos?")) return;
  try { await api("/dropship/facturas/" + fid, { method: "DELETE" }); renderDropship(true); }
  catch (e) { alert(e.message); }
}

// ── Falabella: qué artículos vendidos son dropshipping ──────────────────────
async function dsFalaModal() {
  openModal(`<h3>Productos vendidos en Falabella</h3><div class="sub">Leyendo Seller Center (últimos 60 días)…</div><div class="loading"><span class="spinner"></span></div>`, true);
  let r;
  try { r = await api("/dropship/falabella/productos?dias=60"); }
  catch (e) { openModal(`<h3>Productos Falabella</h3><div class="ds-alert red"><span class="ic">⚠️</span><div>${esc(e.message)}</div></div><div class="ds-mrow"><button class="ds-btn ghost" onclick="closeModal()">Cerrar</button></div>`); return; }
  const prods = (DS.productos || []).filter(p => p.estado !== "migrado").sort((a, b) => a.sku.localeCompare(b.sku));
  const VIA = { manual: "asociado a mano", sku: "mismo SKU", mapeo: "mapeo Falabella", nombre: "por nombre", propio: "producto propio BOUN", "": "sin asociar" };
  const rows = (r.items || []).map(it => {
    const opts = `<option value="">— no es dropshipping —</option>` + prods.map(p => `<option value="${esc(p.sku)}" ${p.sku === it.sku_ds ? "selected" : ""}>${esc(p.sku)} · ${esc((p.nombre || "").slice(0, 36))}</option>`).join("");
    const pill = it.sku_ds ? "g" : it.via === "propio" ? "m" : "a";
    return `<tr><td><b style="font-size:12px">${esc(it.nombre)}</b><div class="ds-meta">${esc(it.sku_falabella)} · ${it.unidades} u. · última ${dsDay(it.ultima)}</div></td>
      <td><span class="ds-pill ${pill}">${esc(VIA[it.via] || it.via)}</span></td>
      <td><select class="field" style="height:30px;font-size:11.5px;max-width:260px" onchange="dsFalaMap('${esc(it.sku_falabella)}', this.value)">${opts}</select></td></tr>`;
  }).join("");
  openModal(`<h3>Productos vendidos en Falabella</h3>
    <div class="sub">Los asociados a un SKU DS- entran a las ventas de dropshipping (los despacha De Rocha) y al cruce con los tiquetes. Corrige los que estén mal.</div>
    ${rows ? `<div class="ds-scroll" style="max-height:420px"><table class="ds-table"><thead><tr><th>Artículo en Falabella</th><th>Cómo se reconoció</th><th>Producto dropshipping</th></tr></thead><tbody>${rows}</tbody></table></div>` : `<div class="ds-empty">No hay ventas en Falabella en los últimos 60 días.</div>`}
    <div class="ds-mrow"><button class="ds-btn pri" onclick="closeModal();dsSync()">Listo · releer ventas</button></div>`, true);
}
async function dsFalaMap(fsku, sku) {
  try { await api("/dropship/falabella/map", { method: "POST", body: JSON.stringify({ sku_falabella: fsku, sku_ds: sku }) }); }
  catch (e) { alert(e.message); }
}
