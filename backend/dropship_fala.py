"""
Ventas de Falabella de productos dropshipping (De Rocha también despacha las
órdenes de Falabella). Se leen con la API de Seller Center (GetOrders +
GetMultipleOrderItems) y entran a ds_ventas con acct="fala", igual que las de
MercadoLibre, para que la liquidación y el cruce con los tiquetes las incluyan.

Cómo se reconoce que un artículo de Falabella es dropshipping (en orden):
  1. Asociación manual guardada (ds_fala_map: SKU Falabella → SKU DS, o "" = no es DS).
  2. El SellerSku de Falabella ES un SKU DS- de la app.
  3. El mapeo general de Falabella (sync.FAL_SKU_TO_BOUN) apunta a un SKU DS-.
  4. El nombre se parece mucho al de un producto DS- (solo si el SKU no está
     mapeado a un producto propio de BOUN).
"""
import re
from datetime import datetime, timedelta

import dropship as ds

K_FMAP = "ds_fala_map"
K_FTRANS = "ds_fala_transporte"   # {SKU DS: "servicio de transporte" que cobra Falabella por unidad}

# Leído de las liquidaciones de Seller Center (dic-2026): Falabella cobra
# comisión por venta (15 % hogar/mascotas, 14 % tapones) + "servicio de
# transporte" según tamaño del producto.
DEF_TRANS = {"DS-DR-ALM-CERVICA-ORTOPED": 25200}

# Estado del artículo en Falabella → estado de la venta en la app
_EST = {
    "pending": "por despachar", "ready_to_ship": "por despachar",
    "packed": "por despachar", "handled_by_marketplace": "por despachar",
    "shipped": "en camino", "delivered": "entregada",
    "canceled": "cancelada", "cancelled": "cancelada",
    "returned": "devuelta", "return_shipped_by_customer": "devuelta",
    "failed": "no entregada", "failed_delivery": "no entregada",
}
_FIN = ("entregada", "cancelada", "devuelta")


def _fb():
    import falabella as fb
    return fb


def _own_map():
    try:
        import sync as _sync
        return getattr(_sync, "FAL_SKU_TO_BOUN", {}) or {}
    except Exception:
        return {}


def get_map() -> dict:
    return ds._get(K_FMAP, {}) or {}


def resolver(fsku: str, nombre: str, prods: list, fmap: dict, own: dict):
    """→ (sku_ds | None, via)"""
    key = (fsku or "").strip().upper()
    if key in fmap:
        v = (fmap.get(key) or "").upper()
        return (v or None), "manual"
    p = ds._find(prods, key)
    if p and key.startswith("DS-"):
        return p["sku"], "sku"
    # mismo SKU escrito distinto (p. ej. DS-DR-ALM-CERVICAORTOPED vs …-CERVICA-ORTOPED)
    nk = re.sub(r"[^A-Z0-9]", "", key)
    if nk.startswith("DS"):
        for p in prods:
            if re.sub(r"[^A-Z0-9]", "", (p.get("sku") or "").upper()) == nk:
                return p["sku"], "sku"
    code = (own.get(fsku) or own.get(key) or "")
    if code:
        p = ds._find(prods, code)
        if p and p["sku"].upper().startswith("DS-"):
            return p["sku"], "mapeo"
        return None, "propio"            # es un producto de BOUN, no DS
    try:
        import dropship_tiq as tiq
        cand = [p for p in prods if (p.get("sku") or "").upper().startswith("DS-")]
        sug, sc = tiq.sugerir_sku(nombre, cand, {})
        if sug and sc >= 0.6:
            return sug, "nombre"
    except Exception:
        pass
    return None, ""


def _items(order_ids):
    fb = _fb()
    out = {}
    for i in range(0, len(order_ids), 25):
        chunk = order_ids[i:i + 25]
        d = fb._get("GetMultipleOrderItems", {"OrderIdList": "[" + ",".join(chunk) + "]"})
        body = (d.get("SuccessResponse") or {}).get("Body") or {}
        for o in fb._as_list((body.get("Orders") or {}).get("Order")):
            out[str(o.get("OrderId"))] = fb._as_list((o.get("OrderItems") or {}).get("OrderItem"))
    return out


def _fecha(s):
    s = str(s or "").replace("T", " ")
    return s[:16]


def _venta(o, its, sku, prods, ventas_prev):
    oid = str(o.get("OrderId"))
    num = str(o.get("OrderNumber") or oid)
    key = "fala|%s|%s" % (oid, sku)
    prev = ventas_prev.get(key) or {}
    qty = len(its)
    precios = []
    for it in its:
        try:
            precios.append(float(it.get("PaidPrice") or it.get("ItemPrice") or 0))
        except Exception:
            precios.append(0.0)
    bruto = sum(precios)
    ests = [_EST.get((it.get("Status") or "").lower(), (it.get("Status") or "").lower() or "por despachar")
            for it in its]
    # si hay unidades activas, manda el estado de esas; si todas canceladas → cancelada
    activos = [e for e in ests if e != "cancelada"]
    estado = (activos[0] if activos else "cancelada") if ests else "por despachar"
    if activos and len(activos) < len(ests):
        qty = len(activos)
        bruto = sum(p for p, e in zip(precios, ests) if e != "cancelada")
    p = ds._find(prods, sku) or {}
    costo_u = prev.get("costo_u")
    if costo_u is None:
        costo_u = ds._int(p.get("costo"), 0)
    pct = float(ds.get_cfg().get("fala_comision_pct") or 0)
    comision = round(bruto * pct / 100.0)
    trans = dict(DEF_TRANS)
    trans.update(ds._get(K_FTRANS, {}) or {})
    transporte = ds._int(trans.get(sku), 0) * qty
    nombre = (its[0].get("Name") or "") if its else ""
    fsku = (its[0].get("SellerSku") or its[0].get("Sku") or "") if its else ""
    return {
        "key": key, "acct": "fala", "order_id": num, "fala_order_id": oid,
        "pack": "", "ship": "", "item_id": str(fsku), "sku": sku,
        "titulo": nombre[:90], "fecha": _fecha(o.get("CreatedAt")),
        "qty": qty, "precio_u": (bruto / qty) if qty else 0, "bruto": bruto,
        "comision": comision, "envio_ml": transporte,
        "neto_ml": round(bruto - comision - transporte),
        "envio": "falabella", "logistic": "falabella", "zona": "", "barrio": "",
        "localidad": "", "ciudad": "", "depto": "", "tarifa_flex": 0,
        "estado": estado, "envio_status": ",".join(sorted(set(
            (it.get("Status") or "") for it in its))),
        "comprador": "", "costo_u": costo_u,
        "excluir": prev.get("excluir", False),
        "envio_override": prev.get("envio_override"),
        "nota": prev.get("nota", ""), "leido": ds._iso(),
    }


def leer(desde: datetime, prods: list, ventas: dict):
    """Lee las órdenes de Falabella desde `desde` y agrega/actualiza en `ventas`
    las de productos DS. Devuelve (nuevas, error|None, no_asociados)."""
    fb = _fb()
    if not fb.is_connected():
        return 0, None, []
    fmap, own = get_map(), _own_map()
    nuevas, sin = 0, {}
    try:
        orders = fb.get_orders(desde.isoformat())
        # además, las ventas DS de Falabella que aún no terminan (fuera de la ventana)
        vistos = {str(o.get("OrderId")) for o in orders}
        pend_ids = sorted({v.get("fala_order_id") for v in ventas.values()
                           if v.get("acct") == "fala" and v.get("estado") not in _FIN
                           and v.get("fala_order_id") and v.get("fala_order_id") not in vistos})
        omap = {str(o.get("OrderId")): o for o in orders}
        ids = list(omap.keys()) + pend_ids
        items = _items(ids) if ids else {}
        for oid, its in items.items():
            o = omap.get(oid)
            if o is None:   # orden vieja pendiente: reusar datos guardados
                old = next((v for v in ventas.values() if v.get("fala_order_id") == oid), {})
                o = {"OrderId": oid, "OrderNumber": old.get("order_id"),
                     "CreatedAt": old.get("fecha")}
            grupos = {}
            for it in its:
                fsku = str(it.get("SellerSku") or it.get("Sku") or "")
                sku, via = resolver(fsku, it.get("Name") or "", prods, fmap, own)
                if not sku:
                    if via not in ("propio", "manual"):
                        s = sin.setdefault(fsku.upper(), {"sku_falabella": fsku,
                                                          "nombre": (it.get("Name") or "")[:90],
                                                          "unidades": 0, "ultima": ""})
                        s["unidades"] += 1
                        s["ultima"] = max(s["ultima"], _fecha(o.get("CreatedAt")))
                    continue
                grupos.setdefault(sku, []).append(it)
            for sku, g in grupos.items():
                v = _venta(o, g, sku, prods, ventas)
                if v["key"] not in ventas:
                    nuevas += 1
                ventas[v["key"]] = v
    except Exception as e:
        return nuevas, "Falabella: %s" % str(e)[:120], list(sin.values())
    return nuevas, None, list(sin.values())


def productos_falabella(dias: int = 60) -> list:
    """Artículos vendidos en Falabella en `dias` días con su asociación DS
    (para revisar y corregir a mano)."""
    fb = _fb()
    if not fb.is_connected():
        return []
    prods = ds.get_productos()
    fmap, own = get_map(), _own_map()
    since = (ds._now() - timedelta(days=int(dias))).isoformat()
    orders = fb.get_orders(since)
    omap = {str(o.get("OrderId")): o for o in orders}
    items = _items(list(omap.keys())) if omap else {}
    agg = {}
    for oid, its in items.items():
        for it in its:
            fsku = str(it.get("SellerSku") or it.get("Sku") or "")
            r = agg.get(fsku.upper())
            if not r:
                sku, via = resolver(fsku, it.get("Name") or "", prods, fmap, own)
                r = agg[fsku.upper()] = {"sku_falabella": fsku, "nombre": (it.get("Name") or "")[:90],
                                         "sku_ds": sku or "", "via": via, "unidades": 0, "ultima": ""}
            r["unidades"] += 1
            r["ultima"] = max(r["ultima"], _fecha(omap[oid].get("CreatedAt")))
    return sorted(agg.values(), key=lambda r: (r["sku_ds"] == "" and r["via"] != "propio", r["ultima"]),
                  reverse=True)


def register(r, current_user, admin):
    from fastapi import Depends, HTTPException
    from pydantic import BaseModel
    from typing import Optional

    class MapIn(BaseModel):
        sku_falabella: str
        sku_ds: Optional[str] = ""      # "" = no es dropshipping

    @r.get("/api/dropship/falabella/productos")
    def fala_productos(dias: int = 60, user: dict = Depends(admin)):
        try:
            return {"ok": True, "items": productos_falabella(dias)}
        except Exception as e:
            raise HTTPException(502, "No pude leer Falabella: %s" % str(e)[:150])

    class TransIn(BaseModel):
        sku: str
        transporte: float

    @r.post("/api/dropship/falabella/transporte")
    def fala_trans(data: TransIn, user: dict = Depends(admin)):
        sku = data.sku.strip().upper()
        if not ds._find(ds.get_productos(), sku):
            raise HTTPException(400, "No existe el SKU %s" % sku)
        with ds._LOCK:
            t = ds._get(K_FTRANS, {}) or {}
            t[sku] = ds._int(data.transporte)
            ds._put(K_FTRANS, t)
            ventas = ds._get(ds.K_VENTAS, {}) or {}
            for v in ventas.values():
                if v.get("acct") == "fala" and v.get("sku") == sku:
                    v["envio_ml"] = t[sku] * ds._int(v.get("qty"), 1)
                    v["neto_ml"] = round(float(v.get("bruto") or 0) - ds._int(v.get("comision")) - v["envio_ml"])
            ds._put(ds.K_VENTAS, ventas)
        return {"ok": True}

    @r.post("/api/dropship/falabella/map")
    def fala_map(data: MapIn, user: dict = Depends(admin)):
        k = data.sku_falabella.strip().upper()
        if not k:
            raise HTTPException(400, "Falta el SKU de Falabella")
        v = (data.sku_ds or "").strip().upper()
        if v and not ds._find(ds.get_productos(), v):
            raise HTTPException(400, "No existe el SKU %s" % v)
        with ds._LOCK:
            m = get_map()
            m[k] = v
            ds._put(K_FMAP, m)
            # quita ventas ya guardadas con una asociación distinta
            ventas = ds._get(ds.K_VENTAS, {}) or {}
            borrar = [kk for kk, vv in ventas.items()
                      if vv.get("acct") == "fala" and (vv.get("item_id") or "").upper() == k
                      and vv.get("sku", "").upper() != v]
            for kk in borrar:
                ventas.pop(kk, None)
            if borrar:
                ds._put(ds.K_VENTAS, ventas)
            # la próxima lectura vuelve a recorrer todo el histórico
            est = ds._get(ds.K_SYNC, {}) or {}
            est.pop("ventas_hasta", None)
            est.pop("fala_hasta", None)
            ds._put(ds.K_SYNC, est)
        return {"ok": True, "quitadas": len(borrar)}
