"""
Tiquetes y facturas electrónicas del proveedor dropshipping (De Rocha).

Flujo acordado con Derocha (dic-2026):
  1. Derocha despacha las ventas y hace un TIQUETE (POS DR360) con lo despachado.
  2. Se sube el PDF del tiquete aquí: se lee, cada línea se cruza con las ventas
     reales de MercadoLibre (cantidades y costos) y se muestran las diferencias.
  3. Se APRUEBA el pago del tiquete (queda congelado el cruce) y luego se
     REGISTRA el pago (entra a la liquidación como pago al proveedor).
  4. Derocha emite la FACTURA ELECTRÓNICA de uno o varios tiquetes: se adjunta
     aquí y se verifica que cubra exactamente esos tiquetes.

Mientras un tiquete no está aprobado, las ventas siguen sumando a la deuda con
el costo estimado de la app. Al aprobarlo, lo que se le debe al proveedor por
esas ventas pasa a ser exactamente lo que dice el tiquete (más cualquier cobro
del tiquete que no tenga venta), para que el saldo cuadre con lo facturado.

Los tiquetes con fecha hasta el corte ya conciliado (cfg.corte_conciliado) se
guardan como "histórico": se documentan y se les puede adjuntar factura, pero
no tocan el saldo (esa cuenta ya se cerró con un ajuste).

Los textos de los PDF los extrae el navegador (pdf.js) y llegan como texto; el
archivo se guarda aparte (ds_doc::<id>) para poder verlo después.
"""
import base64
import re
import secrets

from fastapi import Depends, HTTPException
from pydantic import BaseModel
from typing import List, Optional

import database as db
import dropship as ds

K_TIQ, K_FACT, K_ALIAS = "ds_tiquetes", "ds_facturas", "ds_tiq_alias"
DOC_PREFIX = "ds_doc::"
CORTE_DEF = "2026-12-01 13:42"
MAX_DOC = 6 * 1024 * 1024          # 6 MB por archivo (base64 ~8 MB)

_STOP = {"de", "del", "la", "el", "los", "las", "para", "con", "por", "y", "en",
         "tipo", "unidades", "und", "x", "the", "and", "kit", "pcs"}


# ── Utilidades ───────────────────────────────────────────────────────────────

def _money(s):
    """'$ 1.126.950,00' → 1126950.0"""
    s = re.sub(r"[^\d,.\-]", "", str(s or ""))
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    else:
        parts = s.split(".")
        if len(parts) > 1 and len(parts[-1]) == 3:
            s = s.replace(".", "")
    try:
        return float(s)
    except Exception:
        return None


_AMT = re.compile(r"\$\s*(-?[\d.]+,\d{2})")


def _toks(s):
    return {w for w in re.findall(r"[a-z0-9]+", ds._norm(s))
            if len(w) >= 3 and w not in _STOP}


def corte() -> str:
    return (ds.get_cfg().get("corte_conciliado") or CORTE_DEF)[:16]


def get_tiquetes() -> list:
    return ds._get(K_TIQ, []) or []


def get_facturas() -> list:
    return ds._get(K_FACT, []) or []


def _save_doc(nombre, b64, mime):
    if not b64:
        return ""
    if "," in b64[:100] and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    try:
        raw = base64.b64decode(b64, validate=False)
    except Exception:
        raise HTTPException(400, "El archivo no se pudo leer")
    if len(raw) > MAX_DOC:
        raise HTTPException(400, "El archivo pesa más de 6 MB")
    did = secrets.token_hex(8)
    db.set_setting(DOC_PREFIX + did, ds.json.dumps(
        {"nombre": (nombre or "documento")[:120], "mime": mime or "application/pdf",
         "b64": base64.b64encode(raw).decode()}))
    return did


def _del_doc(did):
    if did:
        try:
            db.set_setting(DOC_PREFIX + did, "")
        except Exception:
            pass


# ── Lectura del tiquete POS (DR360) ──────────────────────────────────────────

_NOISE = [
    re.compile(r"^\d{1,2}/\d{1,2}/\d{2},\s*\d"),          # 3/12/26, 5:29 p.m.
    re.compile(r"^DR360 POS$", re.I),
    re.compile(r"^https?://", re.I),
    re.compile(r"^\d+/\d+$"),                              # 1/2
]


def _is_noise(line):
    return any(rx.search(line) for rx in _NOISE)


def parse_tiquete(texto: str) -> dict:
    lines = [re.sub(r"\s+", " ", l).strip() for l in (texto or "").splitlines()]
    lines = [l for l in lines if l]
    full = "\n".join(lines)
    out = {"numero": "", "fecha": "", "lineas": [], "total": None,
           "subtotal": None, "iva": None, "url": "", "codigo": ""}
    m = re.search(r"Ticket\s+([\w-]+)", full, re.I)
    if m:
        out["numero"] = m.group(1)
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4}),?\s*(\d{1,2}):(\d{2})\s*([ap])\.?\s*m", full, re.I)
    if m:
        d, mo, y, h, mi, ap = m.groups()
        h = int(h) % 12 + (12 if ap.lower() == "p" else 0)
        out["fecha"] = "%s-%02d-%02d %02d:%s" % (y, int(mo), int(d), h, mi)
    m = re.search(r"https?://\S*derocha\S*/receipt/[\w-]+", full)
    if m:
        out["url"] = m.group(0)
    m = re.search(r"C[oó]digo:\s*(\w+)", full)
    if m:
        out["codigo"] = m.group(1)

    # Arranca después del encabezado (línea "Colombia" tras el cliente) o del Ticket.
    start = 0
    for i, l in enumerate(lines):
        if re.match(r"^Ticket\s", l, re.I):
            start = i + 1
        if start and l.lower() == "colombia":
            start = i + 1
            break
    # Cada producto termina en la línea "$ X / Unidades". Antes de ella vienen
    # el nombre (varias líneas), la cantidad (sola o al inicio de una línea del
    # nombre, según cómo se extraiga el PDF) y el valor total de la línea.
    items, block, fin = [], [], len(lines)
    for i in range(start, len(lines)):
        l = lines[i]
        if re.match(r"^Subtotal", l, re.I):
            fin = i
            break
        if _is_noise(l):
            continue
        if re.search(r"/\s*Unidad", l, re.I):
            unit = _money((_AMT.findall(l) or [None])[0])
            qty, total, nombre = None, None, []
            # cantidad: primero una línea que sea solo un número
            for j, b in enumerate(block):
                if re.fullmatch(r"\d{1,4}", b):
                    qty = int(b)
                    block = block[:j] + block[j + 1:]
                    break
            if qty is None:
                for j, b in enumerate(block):
                    mq = re.match(r"^(\d{1,4})\s+(.*)$", b)
                    if mq:
                        qty = int(mq.group(1))
                        block[j] = mq.group(2)
                        break
            for b in block:
                amts = [_money(a) for a in _AMT.findall(b)]
                if amts and total is None:
                    total = amts[0]
                txt = re.sub(r"\s+", " ", _AMT.sub(" ", b)).strip(" -/")
                if txt:
                    nombre.append(txt)
            items.append({"qty": qty or 1, "nombre": " ".join(nombre),
                          "total": total, "unit": unit})
            block = []
            continue
        block.append(l)
    tail = " ".join(lines[fin:])
    amts = [_money(a) for a in _AMT.findall(tail)]
    amts = [a for a in amts if a is not None]
    if amts:
        out["total"] = max(amts)
    m = re.search(r"Subtotal\s*\$\s*([\d.]+,\d{2})", tail, re.I)
    if m:
        out["subtotal"] = _money(m.group(1))
    lineas = []
    for it in items:
        qty = it["qty"] or 1
        total = it["total"]
        if total is None and it["unit"] is not None:
            total = it["unit"] * qty
        lineas.append({
            "nombre": it["nombre"][:160], "qty": qty,
            "total": round(total or 0),
            "unit": round((total or 0) / qty, 2),
            "unit_sin_iva": it["unit"],
        })
    out["lineas"] = lineas
    suma = sum(x["total"] for x in lineas)
    if out["total"] is None:
        out["total"] = suma
    out["total"] = round(out["total"] or 0)
    out["cuadra_lineas"] = abs(suma - out["total"]) <= 2
    return out


# ── Lectura de la factura electrónica ────────────────────────────────────────

def parse_factura(texto: str) -> dict:
    t = texto or ""
    lines = [re.sub(r"\s+", " ", l).strip() for l in t.splitlines() if l.strip()]
    full = "\n".join(lines)
    out = {"numero": "", "cufe": "", "fecha": "", "total": None, "subtotal": None,
           "iva": None, "emisor_nit": "", "receptor_nit": "", "lineas": []}
    m = re.search(r"Factura\s+Electr[oó]nica\s+de\s+Venta\s+([A-Z]{1,6}-?\d+)", full, re.I) \
        or re.search(r"\b(DER\d{2,})\b", full)
    if m:
        out["numero"] = m.group(1)
    m = re.search(r"CUFE[:\s]*([0-9a-fA-F]{60,})", full)
    if not m:
        m = re.search(r"CUFE[:\s]*([0-9a-fA-F\s]{90,})", full)
    if m:
        out["cufe"] = re.sub(r"\s+", "", m.group(1)).lower()[:96]
    m = re.search(r"Fecha de emisi[oó]n:\s*(\d{4}-\d{2}-\d{2})", full, re.I)
    if m:
        out["fecha"] = m.group(1)
    else:
        m = re.search(r"(\d{2})/(\d{2})/(\d{4})", full)
        if m:
            out["fecha"] = "%s-%s-%s" % (m.group(3), m.group(2), m.group(1))
    for l in lines:
        mt = re.match(r"^Total\s*\$?\s*([\d.]+,\d{2})\s*$", l, re.I)
        if mt:
            out["total"] = round(_money(mt.group(1)))
        ms = re.search(r"Subtotal\s*\$?\s*([\d.]+,\d{2})", l, re.I)
        if ms:
            out["subtotal"] = _money(ms.group(1))
        mi = re.search(r"IVA\s*19\s*%\s*\$\s*([\d.]+,\d{2})", l, re.I)
        if mi:
            out["iva"] = _money(mi.group(1))
    if out["total"] is None:
        mt = re.search(r"Total[^\n$]*\$\s*([\d.]+,\d{2})", full, re.I)
        if mt:
            out["total"] = round(_money(mt.group(1)))
    nits = re.findall(r"NIT[:\s]*([\d.]{6,}-?\d?)", full)
    if nits:
        out["emisor_nit"] = re.sub(r"\D", "", nits[0])[:9]
        if len(nits) > 1:
            out["receptor_nit"] = re.sub(r"\D", "", nits[1])[:9]
    rx = re.compile(r"\[([^\]]+)\]\s*(.+?)\s+(\d+(?:[.,]\d+)?)\s+([\d.]+,\d{2})\s+(\d+)\s*%")
    for l in lines:
        mm = rx.search(l)
        if mm:
            qty = _money(mm.group(3).replace(".", ",")) if "," not in mm.group(3) else _money(mm.group(3))
            out["lineas"].append({"ref": mm.group(1), "nombre": mm.group(2)[:160],
                                  "qty": qty or 0, "unit": _money(mm.group(4)),
                                  "iva_pct": int(mm.group(5))})
    return out


# ── Asociación de productos del tiquete con SKUs ─────────────────────────────

def sugerir_sku(nombre: str, prods: list, alias: dict, unit=None):
    key = " ".join(sorted(_toks(nombre)))
    if key and alias.get(key):
        return alias[key], 1.0
    a = _toks(nombre)
    if not a:
        return "", 0.0
    best, bs = "", 0.0
    for p in prods:
        if p.get("estado") == "migrado":
            continue
        b = _toks(p.get("nombre")) | _toks((p.get("sku") or "").replace("-", " "))
        if not b:
            continue
        inter = len(a & b)
        s = inter / len(a) * 0.7 + inter / len(b) * 0.3
        # mismo precio que el costo cargado en la app = pista fuerte
        c = ds._int(p.get("costo"), 0)
        if unit and c and abs(c - unit) <= max(50, unit * 0.01):
            s += 0.5 if inter else 0.3
        if ds.es_derocha(p):
            s += 0.02
        if s > bs:
            best, bs = p["sku"], s
    return (best, round(bs, 2)) if bs >= 0.45 else ("", round(bs, 2))


def _alias_key(nombre):
    return " ".join(sorted(_toks(nombre)))


# ── Cruce tiquetes ↔ ventas ──────────────────────────────────────────────────

def _grupo(prods, sku):
    p = ds._find(prods, sku)
    if not p:
        return {sku.upper()} if sku else set()
    return {p["sku"].upper()} | {h["sku"].upper() for h in ds.hermanos(prods, p, True)}


def conciliar(ventas_calc=None):
    """Cruza todos los tiquetes con las ventas. Devuelve (tiquetes enriquecidos,
    mapa venta_key → info de tiquete, ventas sin tiquete)."""
    prods = ds.get_productos()
    alias = ds._get(K_ALIAS, {}) or {}
    if ventas_calc is None:
        ventas_calc = [ds.calc_venta(v) for v in (ds._get(ds.K_VENTAS, {}) or {}).values()]
    # Las ventas de productos de vendedores de ML (otro proveedor) no son de
    # De Rocha: no entran al cruce con sus tiquetes.
    otros = {(p.get("sku") or "").upper() for p in prods if ds.es_mlprov(p)}
    if otros:
        ventas_calc = [v for v in ventas_calc if (v.get("sku") or "").upper() not in otros]
    vmap = {v["key"]: v for v in ventas_calc}
    cut = corte()
    tiqs = sorted(get_tiquetes(), key=lambda t: (t.get("fecha") or "", t.get("numero") or ""))
    facts = get_facturas()
    fact_by_tiq = {}
    for f in facts:
        for tid in f.get("tiquetes") or []:
            fact_by_tiq.setdefault(tid, []).append(f)

    usadas = set()
    # primero las asignaciones congeladas (aprobados / pagados)
    for t in tiqs:
        if t.get("estado") in ("aprobado", "pagado") and not t.get("historico"):
            for ln in t.get("lineas") or []:
                usadas.update(ln.get("ventas") or [])

    venta_tiq = {}
    out = []
    for t in tiqs:
        t = dict(t)
        congelado = t.get("estado") in ("aprobado", "pagado")
        lineas = []
        for idx, ln in enumerate(t.get("lineas") or []):
            ln = dict(ln)
            sku = (ln.get("sku") or "").upper()
            if not sku and not ln.get("sin_sku"):
                sug, sc = sugerir_sku(ln.get("nombre"), prods, alias, ln.get("unit"))
                ln["sku_sugerido"], ln["score"] = sug, sc
                sku = sug
            ln["sku_efectivo"] = sku
            p = ds._find(prods, sku) if sku else None
            ln["producto"] = (p or {}).get("nombre", "")
            ln["costo_app"] = ds._int((p or {}).get("costo"), 0) if p else None
            keys = []
            if t.get("historico"):
                keys = []
            elif congelado:
                keys = [k for k in (ln.get("ventas") or []) if k in vmap]
            elif sku:
                grupo = _grupo(prods, sku)
                cand = [v for v in ventas_calc
                        if (v.get("sku") or "").upper() in grupo
                        and v["key"] not in usadas
                        and not v.get("excluir")
                        and v.get("envio") != "full"
                        and v.get("estado") != "cancelada"
                        and (v.get("fecha") or "") > cut
                        and (not t.get("fecha") or (v.get("fecha") or "") <= t["fecha"])]
                cand.sort(key=lambda v: v.get("fecha") or "")
                acum = 0
                for v in cand:
                    if acum >= ln["qty"]:
                        break
                    keys.append(v["key"])
                    acum += ds._int(v.get("qty"), 1)
                usadas.update(keys)
            vs = [vmap[k] for k in keys]
            qv = sum(ds._int(v.get("qty"), 1) for v in vs)
            est_app = sum(ds._int(v.get("debe")) for v in vs)
            ln["ventas"] = keys
            ln["ventas_det"] = [{"key": v["key"], "acct": v.get("acct"), "order_id": v.get("order_id"),
                                 "fecha": v.get("fecha"), "qty": v.get("qty"), "sku": v.get("sku"),
                                 "estado": v.get("estado"), "envio": v.get("envio"),
                                 "debe_app": v.get("debe")} for v in vs]
            ln["qty_ventas"] = qv
            ln["debe_app"] = est_app
            ln["dif_qty"] = ln["qty"] - qv
            ln["dif_valor"] = ln["total"] - est_app
            if t.get("historico"):
                ln["estado_cruce"] = "historico"
            elif not sku:
                ln["estado_cruce"] = "sin_sku"
            elif qv == ln["qty"]:
                ln["estado_cruce"] = "ok" if abs(ln["dif_valor"]) <= 1 else "precio"
            elif qv < ln["qty"]:
                ln["estado_cruce"] = "faltan_ventas"
            else:
                ln["estado_cruce"] = "sobran_ventas"
            # reparto del tiquete entre sus ventas (para el saldo)
            if congelado and not t.get("historico"):
                restante = ln["total"]
                for v in vs:
                    monto = round(ln["unit"] * ds._int(v.get("qty"), 1))
                    monto = min(monto, restante) if restante > 0 else monto
                    restante -= monto
                    venta_tiq[v["key"]] = {"tiq_id": t["id"], "numero": t.get("numero"),
                                           "debe_tiq": monto}
                ln["sin_venta_valor"] = max(0, restante)
            else:
                ln["sin_venta_valor"] = 0
            lineas.append(ln)
        t["lineas"] = lineas
        t["qty_total"] = sum(l["qty"] for l in lineas)
        t["qty_ventas"] = sum(l["qty_ventas"] for l in lineas)
        t["debe_app"] = sum(l["debe_app"] for l in lineas)
        t["dif_valor"] = t.get("total", 0) - t["debe_app"]
        t["n_ok"] = sum(1 for l in lineas if l["estado_cruce"] == "ok")
        t["n_alertas"] = sum(1 for l in lineas if l["estado_cruce"] not in ("ok", "historico"))
        t["sin_venta_valor"] = sum(l["sin_venta_valor"] for l in lineas)
        fs = fact_by_tiq.get(t["id"], [])
        t["facturas"] = [{"id": f["id"], "numero": f.get("numero")} for f in fs]
        t["facturado"] = bool(fs)
        out.append(t)

    # Ventas despachadas después del corte que ningún tiquete cubre.
    ultimo = max([t.get("fecha") or "" for t in tiqs if not t.get("historico")] or [""])
    sin = []
    for v in ventas_calc:
        if v["key"] in usadas or v.get("excluir") or v.get("estado") in ("cancelada",) \
                or v.get("envio") == "full":
            continue
        if (v.get("fecha") or "") <= cut:
            continue
        sin.append({"key": v["key"], "acct": v.get("acct"), "order_id": v.get("order_id"),
                    "fecha": v.get("fecha"), "sku": v.get("sku"), "titulo": v.get("titulo"),
                    "qty": v.get("qty"), "estado": v.get("estado"), "debe": v.get("debe"),
                    "antes_ultimo": bool(ultimo) and (v.get("fecha") or "") <= ultimo})
    sin.sort(key=lambda x: x.get("fecha") or "")
    return out, venta_tiq, sin


def estado_facturas(tiqs_enr):
    tmap = {t["id"]: t for t in tiqs_enr}
    out = []
    for f in get_facturas():
        f = dict(f)
        ts = [tmap[i] for i in (f.get("tiquetes") or []) if i in tmap]
        suma = sum(ds._int(t.get("total")) for t in ts)
        f["tiquetes_det"] = [{"id": t["id"], "numero": t.get("numero"), "total": t.get("total"),
                              "fecha": t.get("fecha")} for t in ts]
        f["suma_tiquetes"] = suma
        f["dif"] = ds._int(f.get("total")) - suma
        qf = sum(l.get("qty") or 0 for l in (f.get("lineas") or []))
        qt = sum(t.get("qty_total") or 0 for t in ts)
        f["qty_factura"], f["qty_tiquetes"] = qf, qt
        if f.get("tipo") == "inventario":
            f["estado_cruce"] = "inventario"
        elif not ts:
            f["estado_cruce"] = "sin_tiquetes"
        elif abs(f["dif"]) <= 2 and (not qf or abs(qf - qt) < 0.01):
            f["estado_cruce"] = "ok"
        else:
            f["estado_cruce"] = "diferencia"
        f.pop("texto", None)
        out.append(f)
    out.sort(key=lambda f: f.get("fecha") or "", reverse=True)
    return out


def aplicar_a_resumen(res: dict) -> dict:
    """Ajusta el resumen de dropship con los tiquetes aprobados: las ventas
    cubiertas deben exactamente lo del tiquete y se suman los cobros sin venta."""
    try:
        tiqs, venta_tiq, sin = conciliar(res.get("ventas"))
    except Exception as e:      # nunca romper la sección por esto
        res["tiq_error"] = str(e)
        return res
    total_debe = 0
    for v in res.get("ventas") or []:
        info = venta_tiq.get(v["key"])
        if info:
            v["debe_app"] = v.get("debe")
            v["debe"] = info["debe_tiq"]
            v["tiquete"] = info["numero"]
            v["tiq_id"] = info["tiq_id"]
        total_debe += ds._int(v.get("debe"))
    extra = sum(t["sin_venta_valor"] for t in tiqs
                if t.get("estado") in ("aprobado", "pagado") and not t.get("historico"))
    total_debe += extra
    k = res.setdefault("kpis", {})
    k["total_debe"] = total_debe
    k["saldo"] = total_debe - ds._int(k.get("pagado"))
    k["tiq_extra"] = extra
    pend = [t for t in tiqs if not t.get("historico")]
    k["tiq_por_aprobar"] = sum(1 for t in pend if t.get("estado") == "pendiente")
    k["tiq_por_pagar"] = sum(ds._int(t.get("total")) for t in pend if t.get("estado") == "aprobado")
    k["tiq_sin_factura"] = sum(ds._int(t.get("total")) for t in tiqs
                               if t.get("estado") == "pagado" and not t.get("facturado"))
    k["tiq_sin_factura_n"] = sum(1 for t in tiqs if t.get("estado") == "pagado" and not t.get("facturado"))
    k["ventas_sin_tiquete"] = len(sin)
    k["ventas_sin_tiquete_valor"] = sum(ds._int(x.get("debe")) for x in sin)
    res["tiquetes"] = tiqs
    res["facturas"] = estado_facturas(tiqs)
    res["ventas_sin_tiquete"] = sin
    res["corte_conciliado"] = corte()
    return res


# ── API ──────────────────────────────────────────────────────────────────────

class TiqIn(BaseModel):
    texto: str
    archivo_b64: Optional[str] = ""
    nombre_archivo: Optional[str] = ""
    historico: Optional[bool] = None


class TiqLineaPatch(BaseModel):
    idx: int
    sku: Optional[str] = None
    sin_sku: Optional[bool] = None
    nota: Optional[str] = None


class TiqPatch(BaseModel):
    lineas: Optional[List[TiqLineaPatch]] = None
    nota: Optional[str] = None
    historico: Optional[bool] = None
    pago_id: Optional[str] = None


class TiqPagoIn(BaseModel):
    fecha: Optional[str] = ""
    monto: Optional[float] = None
    nota: Optional[str] = ""


class FactIn(BaseModel):
    texto: Optional[str] = ""
    archivo_b64: Optional[str] = ""
    nombre_archivo: Optional[str] = ""
    mime: Optional[str] = ""
    xml_b64: Optional[str] = ""
    xml_nombre: Optional[str] = ""
    tiquetes: List[str] = []
    tipo: Optional[str] = "dropshipping"     # "inventario" = compra de mercancía propia (p. ej. para Full)
    numero: Optional[str] = None
    total: Optional[float] = None
    fecha: Optional[str] = None
    cufe: Optional[str] = None


class FactPatch(BaseModel):
    tiquetes: Optional[List[str]] = None
    tipo: Optional[str] = None
    verificada_dian: Optional[bool] = None
    nota: Optional[str] = None
    numero: Optional[str] = None
    total: Optional[float] = None
    cufe: Optional[str] = None


def _find_tiq(tiqs, tid):
    for t in tiqs:
        if t.get("id") == tid:
            return t
    raise HTTPException(404, "Tiquete no encontrado")


def _xml_factura(xml_text: str) -> dict:
    """Datos básicos del XML UBL de la factura (si lo adjuntan)."""
    out = {}
    def g(rx):
        m = re.search(rx, xml_text, re.S)
        return m.group(1).strip() if m else ""
    out["numero"] = g(r"<cbc:ID[^>]*>([A-Z]{1,6}\d+)</cbc:ID>")
    out["cufe"] = g(r"<cbc:UUID[^>]*>([0-9a-fA-F]{60,})</cbc:UUID>").lower()
    out["fecha"] = g(r"<cbc:IssueDate>(\d{4}-\d{2}-\d{2})</cbc:IssueDate>")
    tot = g(r"<cbc:PayableAmount[^>]*>([\d.]+)</cbc:PayableAmount>")
    out["total"] = round(float(tot)) if tot else None
    return {k: v for k, v in out.items() if v}


def register(r, current_user, admin):

    @r.post("/api/dropship/tiquetes")
    def tiq_crear(data: TiqIn, user: dict = Depends(admin)):
        info = parse_tiquete(data.texto)
        if not info["lineas"]:
            raise HTTPException(400, "No encontré productos en el tiquete. ¿Es un tiquete POS de De Rocha?")
        with ds._LOCK:
            tiqs = get_tiquetes()
            if info["numero"] and any(t.get("numero") == info["numero"] for t in tiqs):
                raise HTTPException(409, "El tiquete %s ya está cargado" % info["numero"])
            hist = data.historico
            if hist is None:
                hist = bool(info["fecha"]) and info["fecha"] <= corte()
            did = _save_doc(data.nombre_archivo or ("tiquete-%s.pdf" % info["numero"]),
                            data.archivo_b64, "application/pdf")
            t = dict(info)
            t.update({"id": secrets.token_hex(6), "doc_id": did,
                      "nombre_archivo": (data.nombre_archivo or "")[:120],
                      "estado": "pendiente", "historico": hist,
                      "creado": ds._iso(), "creado_por": user.get("username", ""),
                      "nota": ""})
            for ln in t["lineas"]:
                ln["sku"] = ""
                ln["ventas"] = []
            # Si es histórico y ya hay un pago por el mismo valor, se enlaza.
            if hist:
                for p in ds._get(ds.K_PAGOS, []) or []:
                    if ds._int(p.get("monto")) == t["total"] or (t["numero"] and t["numero"] in (p.get("nota") or "")):
                        t["pago_id"] = p.get("id")
                        t["estado"] = "pagado"
                        break
            tiqs.append(t)
            ds._put(K_TIQ, tiqs)
        return {"ok": True, "id": t["id"], "tiquete": t}

    @r.patch("/api/dropship/tiquetes/{tid}")
    def tiq_editar(tid: str, data: TiqPatch, user: dict = Depends(admin)):
        with ds._LOCK:
            tiqs = get_tiquetes()
            t = _find_tiq(tiqs, tid)
            alias = ds._get(K_ALIAS, {}) or {}
            if data.lineas:
                if t.get("estado") in ("aprobado", "pagado") and not t.get("historico"):
                    raise HTTPException(400, "El tiquete ya está aprobado: reábrelo para cambiar los productos")
                prods = ds.get_productos()
                for lp in data.lineas:
                    if lp.idx < 0 or lp.idx >= len(t["lineas"]):
                        continue
                    ln = t["lineas"][lp.idx]
                    if lp.sku is not None:
                        sku = lp.sku.strip().upper()
                        if sku and not ds._find(prods, sku):
                            raise HTTPException(400, "No existe el SKU %s" % sku)
                        ln["sku"] = sku
                        ln["sin_sku"] = False
                        k = _alias_key(ln.get("nombre"))
                        if k and sku:
                            alias[k] = sku
                    if lp.sin_sku is not None:
                        ln["sin_sku"] = bool(lp.sin_sku)
                        if lp.sin_sku:
                            ln["sku"] = ""
                    if lp.nota is not None:
                        ln["nota"] = lp.nota[:200]
                ds._put(K_ALIAS, alias)
            if data.nota is not None:
                t["nota"] = data.nota[:300]
            if data.historico is not None:
                if t.get("estado") == "aprobado":
                    raise HTTPException(400, "Reabre el tiquete antes de cambiarlo")
                t["historico"] = bool(data.historico)
            if data.pago_id is not None:
                t["pago_id"] = data.pago_id or ""
                t["estado"] = "pagado" if data.pago_id else ("pendiente" if t.get("historico") else t.get("estado"))
            ds._put(K_TIQ, tiqs)
        return {"ok": True}

    @r.post("/api/dropship/tiquetes/{tid}/aprobar")
    def tiq_aprobar(tid: str, user: dict = Depends(admin)):
        enr, _, _ = conciliar()
        e = next((x for x in enr if x["id"] == tid), None)
        if not e:
            raise HTTPException(404, "Tiquete no encontrado")
        if e.get("historico"):
            raise HTTPException(400, "Es un tiquete histórico (ya conciliado por el corte)")
        if any(l["estado_cruce"] == "sin_sku" and not l.get("sin_sku") for l in e["lineas"]):
            raise HTTPException(400, "Hay productos del tiquete sin asociar a un SKU")
        with ds._LOCK:
            tiqs = get_tiquetes()
            t = _find_tiq(tiqs, tid)
            if t.get("estado") != "pendiente":
                raise HTTPException(400, "El tiquete ya está %s" % t.get("estado"))
            for ln, le in zip(t["lineas"], e["lineas"]):
                ln["ventas"] = le["ventas"]
                if not ln.get("sku") and le.get("sku_efectivo"):
                    ln["sku"] = le["sku_efectivo"]
            t["estado"] = "aprobado"
            t["aprobado_por"] = user.get("username", "")
            t["aprobado_ts"] = ds._iso()
            t["aprobado_resumen"] = {"total": e["total"], "debe_app": e["debe_app"],
                                     "qty": e["qty_total"], "qty_ventas": e["qty_ventas"],
                                     "alertas": e["n_alertas"]}
            ds._put(K_TIQ, tiqs)
        return {"ok": True}

    @r.post("/api/dropship/tiquetes/{tid}/reabrir")
    def tiq_reabrir(tid: str, user: dict = Depends(admin)):
        with ds._LOCK:
            tiqs = get_tiquetes()
            t = _find_tiq(tiqs, tid)
            if t.get("estado") == "pagado":
                raise HTTPException(400, "El tiquete ya tiene pago: elimina primero el pago")
            t["estado"] = "pendiente"
            for ln in t["lineas"]:
                ln["ventas"] = []
            t.pop("aprobado_por", None)
            t.pop("aprobado_ts", None)
            ds._put(K_TIQ, tiqs)
        return {"ok": True}

    @r.post("/api/dropship/tiquetes/{tid}/pago")
    def tiq_pago(tid: str, data: TiqPagoIn, user: dict = Depends(admin)):
        with ds._LOCK:
            tiqs = get_tiquetes()
            t = _find_tiq(tiqs, tid)
            if t.get("estado") != "aprobado":
                raise HTTPException(400, "Primero aprueba el pago del tiquete")
            monto = ds._int(data.monto) if data.monto else ds._int(t.get("total"))
            if monto <= 0:
                raise HTTPException(400, "Monto inválido")
            pid = secrets.token_hex(6)
            pagos = ds._get(ds.K_PAGOS, []) or []
            pagos.append({"id": pid, "monto": monto,
                          "fecha": (data.fecha or ds._now().strftime("%Y-%m-%d"))[:10],
                          "nota": ((data.nota or "") + " · tiquete %s" % t.get("numero")).strip(" ·")[:200],
                          "tiq_id": tid,
                          "created_by": user.get("username", ""), "created_at": ds._iso()})
            ds._put(ds.K_PAGOS, pagos)
            t["estado"] = "pagado"
            t["pago_id"] = pid
            t["pagado_ts"] = ds._iso()
            ds._put(K_TIQ, tiqs)
        return {"ok": True, "pago_id": pid}

    @r.delete("/api/dropship/tiquetes/{tid}")
    def tiq_borrar(tid: str, user: dict = Depends(admin)):
        with ds._LOCK:
            tiqs = get_tiquetes()
            t = _find_tiq(tiqs, tid)
            if t.get("estado") == "pagado" and not t.get("historico"):
                raise HTTPException(400, "El tiquete tiene un pago registrado: elimina primero el pago")
            tiqs = [x for x in tiqs if x.get("id") != tid]
            ds._put(K_TIQ, tiqs)
            facts = get_facturas()
            for f in facts:
                f["tiquetes"] = [i for i in (f.get("tiquetes") or []) if i != tid]
            ds._put(K_FACT, facts)
        _del_doc(t.get("doc_id"))
        return {"ok": True}

    @r.post("/api/dropship/facturas")
    def fact_crear(data: FactIn, user: dict = Depends(admin)):
        info = parse_factura(data.texto or "")
        if data.xml_b64:
            try:
                raw = data.xml_b64.split(",", 1)[1] if data.xml_b64.startswith("data:") else data.xml_b64
                xinfo = _xml_factura(base64.b64decode(raw).decode("utf-8", "ignore"))
                for k2, v2 in xinfo.items():
                    if not info.get(k2):
                        info[k2] = v2
            except Exception:
                pass
        for k2 in ("numero", "fecha", "cufe"):
            v2 = getattr(data, k2)
            if v2:
                info[k2] = v2.strip()
        if data.total:
            info["total"] = ds._int(data.total)
        if not info.get("numero") or not info.get("total"):
            raise HTTPException(400, "No pude leer el número o el total de la factura. Escríbelos a mano.")
        with ds._LOCK:
            facts = get_facturas()
            if any(f.get("numero") == info["numero"] for f in facts):
                raise HTTPException(409, "La factura %s ya está cargada" % info["numero"])
            tids = {t["id"] for t in get_tiquetes()}
            did = _save_doc(data.nombre_archivo or ("%s.pdf" % info["numero"]), data.archivo_b64,
                            data.mime or "application/pdf")
            xid = _save_doc(data.xml_nombre or ("%s.xml" % info["numero"]), data.xml_b64,
                            "application/xml") if data.xml_b64 else ""
            f = dict(info)
            f.update({"id": secrets.token_hex(6), "doc_id": did, "xml_doc_id": xid,
                      "nombre_archivo": (data.nombre_archivo or "")[:120],
                      "tiquetes": [] if data.tipo == "inventario" else [i for i in data.tiquetes if i in tids],
                      "tipo": "inventario" if data.tipo == "inventario" else "dropshipping",
                      "verificada_dian": False, "creado": ds._iso(),
                      "creado_por": user.get("username", ""), "nota": ""})
            facts.append(f)
            ds._put(K_FACT, facts)
        return {"ok": True, "id": f["id"], "factura": f}

    @r.patch("/api/dropship/facturas/{fid}")
    def fact_editar(fid: str, data: FactPatch, user: dict = Depends(admin)):
        with ds._LOCK:
            facts = get_facturas()
            f = next((x for x in facts if x.get("id") == fid), None)
            if not f:
                raise HTTPException(404, "Factura no encontrada")
            if data.tiquetes is not None:
                tids = {t["id"] for t in get_tiquetes()}
                f["tiquetes"] = [i for i in data.tiquetes if i in tids]
            if data.tipo is not None:
                f["tipo"] = "inventario" if data.tipo == "inventario" else "dropshipping"
                if f["tipo"] == "inventario":
                    f["tiquetes"] = []
            if data.verificada_dian is not None:
                f["verificada_dian"] = bool(data.verificada_dian)
                f["verificada_por"] = user.get("username", "")
                f["verificada_ts"] = ds._iso()
            for k2 in ("nota", "numero", "cufe"):
                v2 = getattr(data, k2)
                if v2 is not None:
                    f[k2] = v2.strip()[:300]
            if data.total is not None:
                f["total"] = ds._int(data.total)
            ds._put(K_FACT, facts)
        return {"ok": True}

    @r.delete("/api/dropship/facturas/{fid}")
    def fact_borrar(fid: str, user: dict = Depends(admin)):
        with ds._LOCK:
            facts = get_facturas()
            f = next((x for x in facts if x.get("id") == fid), None)
            if not f:
                raise HTTPException(404, "Factura no encontrada")
            ds._put(K_FACT, [x for x in facts if x.get("id") != fid])
        _del_doc(f.get("doc_id"))
        _del_doc(f.get("xml_doc_id"))
        return {"ok": True}

    @r.get("/api/dropship/docs/{did}")
    def doc_get(did: str, user: dict = Depends(current_user)):
        if not re.fullmatch(r"[0-9a-f]{16}", did or ""):
            raise HTTPException(404, "Documento no encontrado")
        raw = db.get_setting(DOC_PREFIX + did, "")
        if not raw:
            raise HTTPException(404, "Documento no encontrado")
        return ds.json.loads(raw)

    @r.post("/api/dropship/tiquetes/leer")
    def tiq_leer(data: TiqIn, user: dict = Depends(admin)):
        """Solo lee el texto (vista previa / pruebas), no guarda nada."""
        return parse_tiquete(data.texto)

    @r.post("/api/dropship/facturas/leer")
    def fact_leer(data: FactIn, user: dict = Depends(admin)):
        return parse_factura(data.texto or "")
