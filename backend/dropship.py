"""
BOUN Web — Sección DROPSHIPPING.

Productos que NO están en las bodegas de BOUN: los tiene un proveedor externo
(hoy Derocha Store, que los consigue en el catálogo de Dropi) y él mismo los
entrega — por Mercado Envíos Flex (mensajería Derocha Express, tarifa por zona)
o llevándolos a una agencia de MercadoLibre (sin costo para BOUN).

Qué resuelve este módulo
  • Inventario del proveedor: stock leído de Dropi (token de integración) o
    cargado a mano, con un colchón de seguridad (10 % por defecto, mínimo 1 u.)
    porque el proveedor también le vende a otros. Lo PUBLICABLE es lo que el
    motor de stock reparte entre las publicaciones (ML BOUN, ML KAT, Shopify).
  • Ventas y liquidación: lee las órdenes de MercadoLibre (BOUN y KAT) de las
    publicaciones dropshipping, decide si el envío fue Flex (suma la tarifa de
    Derocha Express según la zona de entrega) o agencia ($0), y lleva el saldo
    que se le debe al proveedor menos los pagos registrados.
  • Ganadores: unidades 30 días, margen neto y reclamos por calidad → marca los
    productos que conviene traer y vender desde la bodega Bogotá; "migrar" saca
    el producto del dropshipping y el motor vuelve a usar las bodegas propias.

Persistencia sin migraciones SQL (igual que Envíos Flex): JSON en app_settings
    ds_productos   lista de productos dropshipping
    ds_ventas      {clave: venta}   clave = "acct|order_id|item_id"
    ds_pagos       lista de pagos al proveedor
    ds_cfg         configuración (proveedor, colchón, umbrales, base Dropi…)
    ds_tarifas     tarifas Flex por zona del proveedor
    ds_sync        estado de la última sincronización
    dropi_token    token de integración de Dropi (NUNCA se devuelve al cliente)

Cada producto dropshipping existe también en inventory_products con su código
(DS-…) para que el Mapeo y el motor de stock funcionen igual que con el resto;
el motor consulta `disp_for(codigo)` para saber cuánto publicar.
"""
import json
import math
import re
import secrets
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import requests
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import database as db

TZ = timezone(timedelta(hours=-5))

K_PROD, K_VENTAS, K_PAGOS = "ds_productos", "ds_ventas", "ds_pagos"
K_CFG, K_TAR, K_SYNC, K_TOKEN = "ds_cfg", "ds_tarifas", "ds_sync", "dropi_token"

DEF_CFG = {
    "proveedor": "Derocha Store",
    "colchon_pct": 10,          # % del stock del proveedor que NO se publica
    "colchon_min": 1,           # mínimo de unidades reservadas
    "desde": "2026-10-15",      # inicio del dropshipping (lectura de ventas)
    "ganador_ventas30": 15,     # unidades en 30 días para ser ganador
    "ganador_margen_pct": 20,   # margen neto mínimo (%) para ser ganador
    "dropi_base": "https://api.dropi.co",
    "sync_min": 15,             # cada cuánto se relee Dropi (min) si hay token
    # Hasta esta fecha/hora la cuenta con el proveedor quedó conciliada (pago del
    # tiquete 2628-14-000388 + ajuste). Los tiquetes posteriores se cruzan con
    # las ventas; los anteriores quedan como histórico.
    "corte_conciliado": "2026-12-01 13:42",
    "fala_comision_pct": 15,    # % comisión Falabella (liquidaciones dic-2026: 15 % hogar, 14 % tapones)
}

# Tarifas Derocha Express (Flex). Las zonas específicas se evalúan ANTES que
# Bogotá (Usme es una localidad de Bogotá con tarifa propia).
DEF_TARIFAS = [
    {"zona": "Usme", "tarifa": 11000, "claves": ["usme"]},
    {"zona": "Soacha", "tarifa": 12000, "claves": ["soacha"]},
    {"zona": "Chía · Cajicá · Cota · Funza · Mosquera", "tarifa": 16000,
     "claves": ["chia", "cajica", "cota", "funza", "mosquera"]},
    {"zona": "Madrid", "tarifa": 18000, "claves": ["madrid"]},
    {"zona": "Bogotá", "tarifa": 8900, "claves": ["bogota"]},
]

# Catálogo inicial (hoja "PRODUCTOS DEROCHA DROPSHIPPING" + lectura de Dropi
# del 7-nov-2026). Solo se usa la primera vez que se abre la sección.
_SEED_TS = "2026-11-07T16:00:00-05:00"
SEED_PRODUCTS = [
    ("DS-SECADOR-MASCOTA", "Secador de pelo para mascotas 2 en 1", 32000,
     330523, "Tecnología Y Más", 775, "MCO4618989724"),
    ("DS-ALM-PIERNAS", "Almohada ortopédica piernas y rodillas", 26900,
     1866621, "Wopi Bodega", 100, "MCO2325507701"),
    ("DS-COJIN-GEL", "Cojín ortopédico de silicona gel para silla", 30000,
     None, "", None, "MCO4598046416"),
    ("DS-COJIN-COLUMNA", "Cojín almohada ortopédica dolor de columna", 34000,
     1220664, "Wopi Bodega", 203, "MCO4585574930"),
    ("DS-FUENTE-FLOR-2L", "Bebedero fuente de agua flor 2 L", 34600,
     2119780, "Wopi Bodega", 93, "MCO4582434408"),
    ("DS-FUENTE-25L", "Bebedero fuente de agua 2,5 L · 2 filtros", 47000,
     2104711, "Wopi Bodega", 100, "MCO4582425654"),
    ("DS-ALM-ESTIRAMIENTO", "Almohada estiramiento de espalda", 30000,
     1324337, "Wopi Bodega", 147, "MCO4587988670"),
    ("DS-ALM-CERVICAL-GEO", "Almohada cervical geométrica", 22000,
     1975653, "Wopi Bodega", 1305, "MCO4598061774"),
    ("DS-ALM-VISCO", "Almohada ortopédica viscoelástica", 45000,
     1710097, "Wopi Bodega", 105, "MCO2339174565"),
]

_LOCK = threading.RLock()
_SYNC_LOCK = threading.Lock()
_DISP_CACHE = {"ts": 0.0, "map": {}}
_SINCTRL_CACHE = {"ts": 0.0, "set": set()}
_ITEMS_CACHE = {"ts": 0.0, "set": set()}
_UID = {}           # acct → seller id de ML
_HOOKS = {"ml_request": None, "propagate": None}


# ── Utilidades ───────────────────────────────────────────────────────────────

def _now():
    return datetime.now(TZ)


def _iso(dt=None):
    return (dt or _now()).strftime("%Y-%m-%dT%H:%M:%S%z")


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore")
    return s.decode().lower().strip()


def _get(key, default):
    raw = db.get_setting(key, "")
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _put(key, value):
    db.set_setting(key, json.dumps(value, ensure_ascii=False))


def _int(x, d=0):
    try:
        return int(round(float(x)))
    except Exception:
        return d


def get_cfg() -> dict:
    c = dict(DEF_CFG)
    c.update(_get(K_CFG, {}) or {})
    return c


def get_tarifas() -> list:
    t = _get(K_TAR, None)
    return t if isinstance(t, list) and t else [dict(x) for x in DEF_TARIFAS]


def get_productos() -> list:
    with _LOCK:
        prods = _get(K_PROD, None)
        if prods is None:
            prods = [{
                "sku": sku, "nombre": nom, "costo": costo,
                "dropi_id": did, "proveedor_dropi": prov,
                "link_dropi": ("https://app.dropi.co/dashboard/product-details/%s/x"
                               % did) if did else "",
                "stock_proveedor": st, "stock_ts": _SEED_TS if st is not None else "",
                "stock_fuente": "manual" if st is not None else "",
                "stock_error": "" if did else "Falta el link del producto en Dropi",
                "colchon_pct": None, "estado": "activo",
                "ml_items": [{"acct": "boun", "item_id": mco}],
                "reclamos_calidad": 0, "notas": "",
                "creado": _SEED_TS, "costos_hist": [],
            } for sku, nom, costo, did, prov, st, mco in SEED_PRODUCTS]
            _put(K_PROD, prods)
        return prods


def _save_productos(prods):
    with _LOCK:
        _put(K_PROD, prods)
    _DISP_CACHE["ts"] = 0.0
    _ITEMS_CACHE["ts"] = 0.0


def _find(prods, sku):
    sku = (sku or "").strip().upper()
    for p in prods:
        if (p.get("sku") or "").upper() == sku:
            return p
    return None


# ── Productos que comparten link del proveedor ──────────────────────────────
# Un mismo producto de Dropi/De Rocha puede venderse como varios productos de
# la app (p. ej. un masajeador "para mascotas" y otro "para personas"): cada uno
# con su SKU, nombre, publicaciones, ventas y utilidad, pero el STOCK es uno solo
# (la misma bodega del proveedor). Los campos de abajo se mantienen iguales en
# todo el grupo.
_CAMPOS_STOCK = ("stock_proveedor", "stock_ts", "stock_fuente", "stock_error",
                 "stock_por", "precio_dropi")


def fuente_key(p: dict) -> str:
    """Identificador del producto en el proveedor ('' si no tiene link)."""
    p = p or {}
    if es_derocha(p):
        ref = (p.get("derocha_ref") or "").strip().lower()
        if ref:
            return "dr:" + ref
        ref = (p.get("ml_ref") or "").strip().upper()
        return ("ml:" + ref) if ref else ""
    did = str(p.get("dropi_id") or "").strip()
    return ("dp:" + did) if did else ""


def hermanos(prods, p, incluir_migrados=False):
    """Otros productos de la app que usan el mismo link del proveedor."""
    k = fuente_key(p)
    if not k:
        return []
    return [q for q in prods if q is not p and fuente_key(q) == k
            and (incluir_migrados or q.get("estado") != "migrado")]


def _copiar_stock(origen: dict, destinos) -> None:
    for q in destinos:
        for c in _CAMPOS_STOCK:
            if c in origen:
                q[c] = origen[c]


_SKU_OK = re.compile(r"^DS-[A-Z0-9]+(?:-[A-Z0-9]+)*$")


def limpiar_sku(raw: str, derocha: bool = False) -> str:
    """SKU válido: DS-… (De Rocha DS-DR-…), solo letras, números y guiones.
    Nunca un link (con '/' en el SKU fallaban las peticiones para editarlo)."""
    s = (raw or "").strip().upper()
    if re.search(r"HTTPS?:|WWW\.|/|\.(?:COM|CO|SHOP)\b", s):
        raise HTTPException(400, "El SKU no puede ser un link. Usa algo como DS-DR-SILLA-BANO-BEBE.")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[\s_./]+", "-", s)
    s = re.sub(r"[^A-Z0-9-]", "", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    if not s.startswith("DS-") and s != "DS":
        s = "DS-" + s
    if derocha and not s.startswith("DS-DR-"):
        s = "DS-DR-" + s[3:]
    if not derocha and s.startswith("DS-DR-"):
        s = "DS-" + s[6:]
    s = s[:40].rstrip("-")
    if not _SKU_OK.match(s) or s in ("DS", "DS-DR"):
        raise HTTPException(400, "SKU inválido. Debe verse como DS-ALM-CERVICAL (De Rocha: DS-DR-…).")
    return s


def sku_desde_nombre(nombre: str, derocha: bool = False) -> str:
    """Igual que la sugerencia del formulario: DS-[DR-]PAL-PALABRA-PALABRA."""
    stop = {"DE", "PARA", "CON", "Y", "EL", "LA", "LOS", "LAS", "EN", "POR", "UN",
            "UNA", "DEL", "AL"}
    t = unicodedata.normalize("NFD", (nombre or "").upper())
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Mn")
    if re.search(r"HTTPS?:|/", t):
        t = ""
    w = [x for x in re.sub(r"[^A-Z0-9 ]", " ", t).split() if x and x not in stop]
    if not w:
        return ""
    partes = [w[0][:3]] + [x[:7] for x in w[1:3]]
    return "DS-" + ("DR-" if derocha else "") + "-".join(partes)


def sku_libre(base: str, prods, excluir=None) -> str:
    """base si está libre; si no base-2, base-3…"""
    usados = {(q.get("sku") or "").upper() for q in prods if q is not excluir}
    if base.upper() not in usados:
        return base
    n = 2
    while ("%s-%d" % (base, n)).upper() in usados:
        n += 1
    return "%s-%d" % (base, n)


def publicable(p: dict, cfg: dict = None) -> int:
    """Unidades que se pueden publicar: stock del proveedor menos el colchón
    (pct con mínimo de unidades). 0 si el producto no está activo o no hay
    lectura de stock."""
    cfg = cfg or get_cfg()
    if p.get("estado") != "activo":
        return 0
    st = p.get("stock_proveedor")
    if st is None:
        return 0
    st = max(0, _int(st))
    pct = p.get("colchon_pct")
    pct = float(cfg.get("colchon_pct", 10) if pct in (None, "") else pct)
    reserva = max(int(math.ceil(st * pct / 100.0)), _int(cfg.get("colchon_min", 1)))
    return max(0, st - reserva)


def disp_for(codigo: str):
    """Para el motor de stock: disponible de un código dropshipping, o None si
    el código no es dropshipping (o ya migró a bodega propia)."""
    now = time.time()
    if now - _DISP_CACHE["ts"] > 30:
        try:
            cfg = get_cfg()
            m = {}
            for p in get_productos():
                if es_externo(p) and p.get("stock_proveedor") is None:
                    continue   # De Rocha / ML sin stock: el motor no toca sus publicaciones
                if p.get("estado") in ("activo", "pausado"):
                    m[(p.get("sku") or "").upper()] = publicable(p, cfg)
            _DISP_CACHE.update({"ts": now, "map": m})
        except Exception:
            pass
    return _DISP_CACHE["map"].get((codigo or "").strip().upper())


def is_ds_item(item_id: str = "", seller_sku: str = "") -> bool:
    """¿La publicación/SKU de una orden es dropshipping? (para excluirla de la
    cuenta de Unilogix: esos envíos Flex los entrega el proveedor)."""
    if (seller_sku or "").strip().upper().startswith("DS-"):
        return True
    iid = (item_id or "").strip().upper()
    if not iid:
        return False
    now = time.time()
    if now - _ITEMS_CACHE["ts"] > 60:
        try:
            _ITEMS_CACHE.update({"ts": now, "set": set(_item_map(get_productos()))})
        except Exception:
            pass
    return iid in _ITEMS_CACHE["set"]


def sin_control(codigo: str) -> bool:
    """¿Es un código dropshipping cuyas publicaciones el motor NO debe tocar?
    (De Rocha sin lectura de stock: el stock de sus publicaciones lo maneja
    Sebastián a mano / ML Full). Con esto se pueden VINCULAR sus publicaciones
    en el inventario central (para que Mapeo cuadre) sin que el motor les
    escriba el stock de las bodegas BOUN (que para ellos es 0 o es mercancía
    que va a Full)."""
    cod = (codigo or "").strip().upper()
    if not cod.startswith("DS-"):
        return False
    now = time.time()
    if now - _SINCTRL_CACHE["ts"] > 30:
        try:
            st = set()
            for p in get_productos():
                if es_externo(p) and p.get("stock_proveedor") is None:
                    st.add((p.get("sku") or "").strip().upper())
            _SINCTRL_CACHE.update({"ts": now, "set": st})
        except Exception:
            pass
    return cod in _SINCTRL_CACHE["set"]


def on_sale(codigo: str, cantidad: int):
    """El motor registró una venta de un código dropshipping: baja el espejo
    local del stock del proveedor hasta la siguiente lectura de Dropi (así no
    se sobrevende en el intervalo). Devuelve el nuevo disponible."""
    with _LOCK:
        prods = get_productos()
        p = _find(prods, codigo)
        if not p:
            return None
        grupo = hermanos(prods, p)
        if p.get("stock_proveedor") is not None:
            p["stock_proveedor"] = max(0, _int(p["stock_proveedor"]) - int(cantidad))
            _copiar_stock(p, grupo)   # mismo stock del proveedor para todo el grupo
        _save_productos(prods)
        disp = publicable(p)
        otros = [q["sku"] for q in grupo]
    # El motor propaga `codigo`; los productos que comparten el link también
    # bajan su disponible en sus propias publicaciones.
    if otros:
        _propagar_cambios(otros)
    return disp


# ── Zonas / tarifas Flex del proveedor ───────────────────────────────────────

def zona_flex(state: str, city: str, muni: str, tarifas: list = None):
    """(zona, tarifa) de un envío Flex según la dirección de entrega, o
    (texto, None) si cae fuera de las zonas acordadas."""
    tarifas = tarifas or get_tarifas()
    st = _norm(state)
    blob = " %s | %s " % (_norm(muni), _norm(city))
    full = blob + " | " + st
    if "cundinamarca" not in full and "bogota" not in full:
        return (city or muni or state or "Sin dirección"), None
    # primero las zonas específicas, Bogotá al final
    orden = sorted(tarifas, key=lambda t: "bogota" in [_norm(c) for c in t.get("claves") or []])
    for t in orden:
        for k in t.get("claves") or []:
            k = _norm(k)
            if not k:
                continue
            hay = full if k == "bogota" else blob
            if re.search(r"\b%s\b" % re.escape(k), hay):
                return t.get("zona") or k.title(), _int(t.get("tarifa"))
    return (muni or city or state), None


# ── Dropi ────────────────────────────────────────────────────────────────────

def _find_key(obj, keys, depth=0):
    if depth > 4:
        return None
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, ""):
                return obj[k]
        for v in obj.values():
            r = _find_key(v, keys, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj[:5]:
            r = _find_key(v, keys, depth + 1)
            if r is not None:
                return r
    return None


def _parse_dropi_product(data):
    """Saca stock total, precio proveedor y nombre de la respuesta de Dropi
    (tolerante a las distintas versiones de su API)."""
    obj = data
    if isinstance(data, dict):
        for k in ("objects", "data", "product", "result"):
            if isinstance(data.get(k), (dict, list)):
                obj = data[k]
                break
    if isinstance(obj, list):
        obj = obj[0] if obj else {}
    if not isinstance(obj, dict):
        return None
    stock = None
    wh = obj.get("warehouse_product") or obj.get("warehouses") or obj.get("warehouse_products")
    if isinstance(wh, list) and wh:
        vals = [_int(w.get("stock"), None) for w in wh if isinstance(w, dict)]
        vals = [v for v in vals if v is not None]
        if vals:
            stock = sum(vals)
    if stock is None:
        for k in ("stock", "total_stock", "stock_total", "quantity"):
            if k in obj:
                v = _int(obj.get(k), None)
                if v is not None:
                    stock = v
                    break
    if stock is None:
        v = _find_key(obj, ["stock", "total_stock"])
        stock = _int(v, None) if v is not None else None
    if stock is None:
        return None
    precio = _find_key(obj, ["sale_price", "suggested_supplier_price", "price"])
    return {"stock": stock, "precio": _int(precio, 0) or None,
            "nombre": (obj.get("name") or "")[:120],
            "proveedor": _dropi_proveedor(obj),
            "pistas": _dropi_pistas(obj),
            "sugerido": _int(obj.get("suggested_price"), 0) or None,
            "sku_dropi": str(obj.get("sku") or "")[:60]}


def _dropi_proveedor(obj: dict) -> str:
    """Nombre comercial del proveedor en Dropi (el que se ve en el catálogo).
    Prioridad: store_name / business_name en cualquier nivel de user/supplier/
    store → nombre de la tienda → nombre de la persona. No usa la bodega."""
    hallados = {}
    def walk(o, path, depth):
        if depth > 4:
            return
        if isinstance(o, dict):
            low = path.lower()
            if any(t in low for t in ("user", "supplier", "provider", "owner", "store", "shop")):
                for kk in ("store_name", "business_name", "commercial_name", "shop_name", "name", "full_name"):
                    v = o.get(kk)
                    if isinstance(v, str) and v.strip():
                        key = kk if kk != "name" else ("store.name" if ("store" in low or "shop" in low) else "name")
                        if key == "name" and isinstance(o.get("surname"), str) and o["surname"].strip():
                            v = v.strip() + " " + o["surname"].strip()
                        hallados.setdefault(key, v.strip()[:80])
            for k in ("store_name", "supplier_name", "provider_name"):
                v = o.get(k)
                if isinstance(v, str) and v.strip() and path:
                    hallados.setdefault(k, v.strip()[:80])
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v, path + "." + str(k), depth + 1)
        elif isinstance(o, list):
            for v in o[:5]:
                walk(v, path, depth + 1)
    walk(obj, "", 0)
    for k in ("store_name", "business_name", "commercial_name", "shop_name", "store.name",
              "supplier_name", "provider_name", "name", "full_name"):
        if hallados.get(k):
            return hallados[k]
    # La API de integraciones solo trae la bodega (warehouses[].name): es lo
    # más cercano al proveedor que expone; se puede corregir a mano.
    for k in ("warehouses", "warehouse_product"):
        for w in (obj.get(k) or [])[:3] if isinstance(obj.get(k), list) else []:
            if not isinstance(w, dict):
                continue
            nm = w.get("name") or ((w.get("warehouse") or {}).get("name") if isinstance(w.get("warehouse"), dict) else "")
            if isinstance(nm, str) and nm.strip():
                return nm.strip()[:80]
    return ""


def _dropi_pistas(obj, path="", depth=0, out=None):
    """Rutas de llaves con 'name' (diagnóstico para ubicar el proveedor)."""
    out = out if out is not None else []
    if depth > 3 or len(out) > 25:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = (path + "." + str(k)).strip(".")
            if isinstance(v, (dict, list)):
                _dropi_pistas(v, p, depth + 1, out)
            elif "name" in str(k).lower() and isinstance(v, str):
                out.append("%s=%s" % (p, v[:40]))
    elif isinstance(obj, list) and obj:
        _dropi_pistas(obj[0], path + "[0]", depth + 1, out)
    return out


def dropi_id_from(texto: str) -> str:
    """Saca el ID del producto de un link de Dropi (…/product-details/1866621/…)
    o acepta el número suelto."""
    t = (texto or "").strip()
    m = re.search(r"product-details/(\d+)", t) or re.search(r"[?&](?:id|product_id)=(\d+)", t) \
        or re.search(r"/products?/(\d+)", t) or re.fullmatch(r"\s*(\d{3,})\s*", t)
    return m.group(1) if m else ""


def ml_item_from(texto: str) -> str:
    """Saca el ID de publicación (MCO…) de un link de MercadoLibre."""
    t = (texto or "").strip().upper()
    # Link de catálogo (/p/MCO…): la publicación real viene en item_id / wid.
    m = re.search(r"(?:ITEM_ID(?:%3A|:|=)|WID=)MCO-?(\d{6,})", t)
    if m:
        return "MCO" + m.group(1)
    m = re.search(r"MCO-?(\d{6,})", t)
    if m:
        return "MCO" + m.group(1)
    m = re.fullmatch(r"\s*(\d{6,})\s*", t)
    return ("MCO" + m.group(1)) if m else ""


# ── De Rocha (derocha.com.co) · segundo proveedor ────────────────────────────
# Su catálogo no expone stock: el producto se registra igual y su inventario es
# opcional. Mientras no tenga stock cargado, el motor NO toca sus publicaciones.

_DR_RE = re.compile(r"(?:https?://)?(?:www\.)?derocha\.(com\.co|ecometri\.shop)"
                    r"/(\d+)/([a-z0-9][a-z0-9-]*?)-([0-9a-f]{6})/?(?:[?#].*)?$", re.I)
_DR_RE2 = re.compile(r"(?:https?://)?(?:www\.)?derocha\.(com\.co|ecometri\.shop)"
                     r"/(?:\d+/)?shop/([a-z0-9][a-z0-9-]*?)-(\d+)/?(?:[?#].*)?$", re.I)


def es_derocha(p: dict) -> bool:
    # "ml" = registros viejos de la tienda de De Rocha en MercadoLibre
    return (p or {}).get("proveedor_tipo") in ("derocha", "ml")


def es_mlprov(p: dict) -> bool:
    """Producto de De Rocha tomado de su tienda en MercadoLibre (p. ej.
    davidfgiraldo) en vez de derocha.com.co. Cuenta igual que De Rocha."""
    p = p or {}
    return es_derocha(p) and bool(p.get("ml_ref")) and not p.get("derocha_ref")


def es_externo(p: dict) -> bool:
    """Proveedores sin API de stock (De Rocha, también su tienda en ML): el stock
    es opcional y, mientras no se cargue, el motor no toca sus publicaciones."""
    return es_derocha(p)


def tipo_prov(p: dict) -> str:
    return "derocha" if es_derocha(p) else "dropi"


def nombre_prov(p: dict, cfg: dict = None) -> str:
    if es_derocha(p):
        return "De Rocha"
    return (cfg or get_cfg())["proveedor"]


def derocha_ref_from(texto: str):
    """Link de producto de De Rocha → (ref, link normalizado). ref = código
    corto del final del link (…-b3fc31/). ("", "") si no es un link válido."""
    t = (texto or "").strip()
    m = _DR_RE.search(t)
    if m:
        dom, tienda, slug, ref = m.group(1).lower(), m.group(2), m.group(3).lower(), m.group(4).lower()
        return ref, "https://derocha.%s/%s/%s-%s/" % (dom, tienda, slug, ref)
    # Tienda nueva (dic-2026, Odoo): https://derocha.com.co/shop/<slug>-<id>
    m = _DR_RE2.search(t)
    if m:
        dom, slug, pid = m.group(1).lower(), m.group(2).lower(), m.group(3)
        return pid, "https://derocha.%s/shop/%s-%s" % (dom, slug, pid)
    return "", ""


def es_link_derocha(texto: str) -> bool:
    return bool(re.search(r"derocha\.(?:com\.co|ecometri\.shop)", texto or "", re.I))


def derocha_fetch(link: str) -> dict:
    """Lee nombre, precio y foto de la página del producto (meta og:title =
    "NOMBRE - COP 150.000"). Nunca lanza: devuelve ok=False con el error."""
    import html as _html
    try:
        r = requests.get(link, timeout=12, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
            "Accept-Language": "es-CO,es;q=0.9"})
    except Exception as e:
        return {"ok": False, "error": "no se pudo abrir De Rocha (%s)" % type(e).__name__}
    if r.status_code != 200:
        return {"ok": False, "error": "De Rocha respondió %s" % r.status_code}
    h = r.text or ""

    def meta(prop):
        m = re.search(r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*content=["\']([^"\']*)' % re.escape(prop), h, re.I) \
            or re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']%s["\']' % re.escape(prop), h, re.I)
        return _html.unescape(m.group(1)).strip() if m else ""

    titulo = meta("og:title")
    if not titulo:
        m = re.search(r"<title[^>]*>(.*?)</title>", h, re.I | re.S)
        titulo = _html.unescape(m.group(1)).strip() if m else ""
    nombre, precio = titulo, None
    m = re.match(r"^(.*?)\s*[-–|]\s*COP\s*\$?\s*([\d.,]+)\s*$", titulo, re.I)
    if m:
        nombre = m.group(1).strip()
        precio = _int(re.sub(r"[.,]", "", m.group(2)), 0) or None
    if not precio:
        m = re.search(r"COP\s*\$?\s*([\d]{1,3}(?:[.,]\d{3})+)", h)
        if m:
            precio = _int(re.sub(r"[.,]", "", m.group(1)), 0) or None
    if not precio:
        # Tienda nueva (Odoo): itemprop price o "oe_currency_value">40.000,00
        m = (re.search(r'itemprop=["\']price["\'][^>]*content=["\']([\d.]+)', h, re.I)
             or re.search(r'content=["\']([\d.]+)["\'][^>]*itemprop=["\']price', h, re.I))
        if m:
            try:
                precio = int(float(m.group(1))) or None
            except Exception:
                precio = None
    if not precio:
        m = re.search(r'oe_currency_value["\']?>\s*([\d]{1,3}(?:\.\d{3})+)(?:,\d{2})?', h)
        if m:
            precio = _int(m.group(1).replace(".", ""), 0) or None
    if not nombre:
        return {"ok": False, "error": "la página no trae el nombre del producto"}
    return {"ok": True, "nombre": nombre[:120], "precio": precio,
            "foto": meta("og:image")}


# ── Vendedores de MercadoLibre como proveedor (tercer tipo) ─────────────────
# P. ej. la tienda davidfgiraldo: el producto se registra con el link de SU
# publicación en ML. Igual que De Rocha, el stock es opcional (sin cargarlo el
# motor no toca nuestras publicaciones).

def es_link_ml(texto: str) -> bool:
    return bool(re.search(r"mercadoli[bv]re\.com|MCO-?\d{6,}", texto or "", re.I))


def _ml_try(path, accts=("boun", "kat"), log=None):
    """GET a la API de ML probando las cuentas; anota el resultado en log."""
    fn = _HOOKS.get("ml_request")
    for acct in accts:
        if not fn:
            break
        try:
            r = fn("GET", path, acct=acct)
        except Exception as e:
            if log is not None:
                log.append("%s %s: %s" % (acct, path, str(e)[:60]))
            continue
        st = getattr(r, "status_code", None)
        if log is not None:
            log.append("%s %s: %s" % (acct, path, st))
        if r is not None and st == 200:
            try:
                return r.json()
            except Exception:
                pass
    return None


def _nombre_slug(t: str) -> str:
    """Nombre legible sacado del link (…/eliminador-sarro-manchas-banos/p/MCO…)."""
    m = re.search(r"mercadoli[bv]re\.com\.co/(?:MCO-\d+-)?([a-z0-9-]{6,})(?:/p/|_JM|/)", t or "", re.I)
    if not m:
        return ""
    w = m.group(1).replace("-", " ").strip()
    return (w[:1].upper() + w[1:])[:120]


def mlprov_fetch(texto: str) -> dict:
    """Link de una publicación de la tienda de De Rocha en ML → datos del producto.
    Acepta, en este orden de intento:
      1. articulo.mercadolibre.com.co/MCO-… (publicación normal)
      2. links de catálogo /p/MCO…?pdp_filters=seller_id:… (como los de la tienda):
         busca la publicación de ESE vendedor dentro del catálogo
      3. si ML no deja leer la publicación, usa la ficha del catálogo o, como último
         recurso, el nombre del link: el producto se registra igual."""
    t = (texto or "").strip()
    if re.search(r"/pagina/|listado\.mercadoli", t, re.I) and not re.search(r"MCO-?\d{6,}", t, re.I):
        return {"ok": False, "error": "Ese es el link de la tienda. Abre el producto y pega el link de ESA publicación."}
    T = t.upper()
    log = []
    pid_m = re.search(r"/P/(MCO\d{6,})", T)
    pid = pid_m.group(1) if pid_m else ""
    sel_m = re.search(r"SELLER_ID(?:%3A|:|=)(\d{4,})", T)
    sid = sel_m.group(1) if sel_m else ""
    iid = ml_item_from(t)
    if iid == pid:
        iid = ""          # en un /p/ el MCO es del catálogo, no de la publicación
    it, catalogo, prod = {}, False, {}
    # 1) publicación directa
    if iid:
        it = _ml_try("/items/%s" % iid, log=log) or {}
    # 2) catálogo: la publicación del vendedor del filtro (o la ganadora)
    if not it.get("id") and pid:
        for q in (("/products/%s/items?seller_id=%s" % (pid, sid)) if sid else None,
                  "/products/%s/items" % pid):
            if not q:
                continue
            res = (_ml_try(q, log=log) or {}).get("results") or []
            if sid:
                res = [x for x in res if str(x.get("seller_id")) == sid] or res
            if res:
                win = res[0]
                it = _ml_try("/items/%s" % win.get("item_id"), log=log) or {}
                if not it.get("id"):
                    it = {"id": win.get("item_id"), "price": win.get("price"),
                          "seller_id": win.get("seller_id"),
                          "available_quantity": win.get("available_quantity")}
                break
        if not it.get("id") or not it.get("title"):
            prod = _ml_try("/products/%s" % pid, log=log) or {}
            if not it.get("id"):
                win = (prod.get("buy_box_winner") or {})
                if win.get("item_id") and (not sid or str(win.get("seller_id")) == sid):
                    it = _ml_try("/items/%s" % win["item_id"], log=log) or \
                        {"id": win["item_id"], "price": win.get("price"),
                         "seller_id": win.get("seller_id")}
                    catalogo = not sid
    # 3) último recurso: se registra con lo que haya
    ref = (it.get("id") or iid or pid or "").upper()
    if not ref:
        return {"ok": False, "error": "No encontré el código MCO en ese link de MercadoLibre.", "intentos": log}
    nombre = (it.get("title") or prod.get("name") or _nombre_slug(t) or "")[:120]
    foto = (it.get("thumbnail") or "")
    if not foto:
        pics = prod.get("pictures") or []
        foto = (pics[0].get("url") if pics else "") or ""
    bbw = prod.get("buy_box_winner") or {}
    precio = _int(it.get("price"), 0) or (
        _int(bbw.get("price"), 0) if (not sid or str(bbw.get("seller_id")) == sid) else 0) or None
    seller = it.get("seller_id") or (int(sid) if sid else None)
    nick = ""
    if seller:
        nick = ((_ml_try("/users/%s" % seller, log=log) or {}).get("nickname") or "").strip()
    if ref.startswith("MCO") and it.get("id"):
        link = "https://articulo.mercadolibre.com.co/%s" % ref.replace("MCO", "MCO-", 1)
    elif pid:
        link = "https://www.mercadolibre.com.co/p/%s" % pid + \
            ("?pdp_filters=seller_id%%3A%s" % sid if sid else "")
    else:
        link = "https://articulo.mercadolibre.com.co/%s" % ref.replace("MCO", "MCO-", 1)
    return {"ok": True, "ref": ref, "link": link, "nombre": nombre, "precio": precio,
            "foto": foto.replace("http://", "https://"),
            "vendedor": nick or ("davidfgiraldo" if sid == "467990121" else ""),
            "seller_id": seller, "stock_ml": it.get("available_quantity"),
            "estado": it.get("status"), "catalogo_ganador": catalogo,
            "parcial": not bool(it.get("title")), "intentos": log[-8:]}


_DROPI_COMBO = {}   # combinación base/cabecera/ruta que ya funcionó


def _jwt_claims(token: str) -> dict:
    import base64, json as _j
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        c = _j.loads(base64.urlsafe_b64decode(p))
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def _dropi_combos(token: str, base: str):
    """Dropi solo acepta el token de integración en api.dropi.co/integrations
    con la cabecera `dropi-integration-key` y — en tokens tipo WooCommerce —
    con cabeceras estilo WordPress (User-Agent con la URL de la tienda del
    token + Referer/Origin), como las manda el plugin Dropify. Se prueban
    pocas combinaciones para no disparar el límite de peticiones de Dropi."""
    c = _jwt_claims(token)
    tienda = str(c.get("integration_url") or c.get("url") or
                 "https://boun-web-deploy.onrender.com").strip() or "https://boun-web-deploy.onrender.com"
    if not tienda.startswith("http"):
        tienda = "https://" + tienda
    wp = {"User-Agent": "WordPress/6.6; %s" % tienda, "Referer": tienda,
          "Origin": tienda.rstrip("/")}
    plana = {"User-Agent": "BOUN-Inventario/1.0"}
    b = "https://api.dropi.co/integrations"
    out = []
    for extra, tag in ((wp, "wordpress"), (plana, "plana")):
        for hname in ("dropi-integration-key", "dropi-integracion-key"):
            for ruta in ("/products/v2/%s", "/products/%s"):
                out.append((b, hname, token, ruta, extra, tag))
    return out


def _clean_token(t: str) -> str:
    t = (t or "").strip().strip('"').strip("'").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    return "".join(t.split())   # sin saltos de línea ni espacios internos


def token_info(t: str) -> dict:
    """Diagnóstico NO secreto del token: largo, forma JWT y claims públicos."""
    import base64, json as _j
    t = _clean_token(t)
    info = {"largo": len(t), "partes": len(t.split("."))}
    try:
        p = t.split(".")[1]
        p += "=" * (-len(p) % 4)
        c = _j.loads(base64.urlsafe_b64decode(p))
        info.update({k: c.get(k) for k in ("aud", "sub", "iss", "exp", "integration_url", "ip_url") if k in c})
        info["claims"] = sorted(c.keys())
    except Exception:
        info["jwt"] = "no decodifica (¿copiado incompleto?)"
    return info


def dropi_fetch(dropi_id, token: str, base: str, debug: bool = False) -> dict:
    """Lee un producto de Dropi con el token de integración. Usa la
    combinación que ya funcionó; si no hay, prueba las conocidas."""
    token = _clean_token(token)
    combos = _dropi_combos(token, base)
    k = _DROPI_COMBO.get("key")
    if k:
        combos = [c for c in combos if (c[1], c[3], c[5]) == k] + \
                 [c for c in combos if (c[1], c[3], c[5]) != k]
    err, log = "sin respuesta", []
    for (b, hname, hval, ruta, extra, tag) in combos:
        url = b + (ruta % dropi_id)
        hdrs = {hname: hval, "Accept": "application/json",
                "Content-Type": "application/json;charset=UTF-8"}
        hdrs.update(extra)
        try:
            r = requests.get(url, headers=hdrs, timeout=12)
            code = r.status_code
        except Exception as e:
            code, r = "ERR", None
            err = "conexión: %s" % str(e)[:80]
        msg = ""
        if r is not None:
            try:
                j = r.json()
                msg = str(j.get("message") or j.get("status") or "")[:120] if isinstance(j, dict) else ""
            except Exception:
                msg = r.text[:120]
        log.append("%s · %s %s → %s %s" % (tag, hname, url.replace(str(dropi_id), "{id}"), code, msg))
        if r is None:
            continue
        if code == 429 or "exceeded the allowed" in msg.lower():
            err = "Dropi limitó las peticiones (espera unos minutos)"
            break
        if code in (401, 403) or "access denied" in msg.lower():
            err = "Dropi rechazó el token (%s%s)" % (code, (": " + msg) if msg else "")
            continue
        if code != 200:
            if err.startswith("sin respuesta"):
                err = "Dropi respondió %s %s" % (code, msg)
            continue
        try:
            parsed = _parse_dropi_product(r.json())
        except Exception:
            parsed = None
        if parsed:
            _DROPI_COMBO["key"] = (hname, ruta, tag)
            parsed.update({"ok": True, "ruta": url.replace(str(dropi_id), "{id}"),
                           "cabecera": "%s (%s)" % (hname, tag)})
            if debug:
                parsed["intentos"] = log
            return parsed
        err = "respuesta sin stock"
        if debug:
            log.append("   cuerpo: %s" % r.text[:200])
    out = {"ok": False, "error": err}
    if debug:
        out["intentos"] = log
    return out


def sync_stock() -> dict:
    token = db.get_setting(K_TOKEN, "")
    if not token:
        return {"ok": False, "error": "Falta el token de Dropi", "leidos": 0}
    cfg = get_cfg()
    prods = get_productos()
    leidos, errores, cambios = 0, 0, []
    # Dropi limita ~10 consultas seguidas: por ciclo se leen como máximo 8,
    # empezando por las que llevan más tiempo sin leerse (rotación).
    cand = sorted([p for p in prods if p.get("estado") != "migrado" and p.get("dropi_id")],
                  key=lambda x: (x.get("stock_fuente") == "dropi", x.get("stock_ts") or ""))
    cola, vistos = [], set()
    for p in cand:   # un solo llamado por link de Dropi (aunque lo usen varios productos)
        k = str(p["dropi_id"]).strip()
        if k in vistos:
            continue
        vistos.add(k)
        cola.append(p)
        if len(cola) >= 8:
            break
    for p in cola:
        antes = publicable(p, cfg)
        r = dropi_fetch(p["dropi_id"], token, cfg.get("dropi_base"))
        if r.get("ok"):
            leidos += 1
            p["stock_proveedor"] = int(r["stock"])
            p["stock_ts"] = _iso()
            p["stock_fuente"] = "dropi"
            p["stock_error"] = ""
            if r.get("precio"):
                p["precio_dropi"] = r["precio"]
            if r.get("proveedor") and not (p.get("proveedor_dropi") or "").strip():
                p["proveedor_dropi"] = r["proveedor"]   # solo si estaba vacío (no pisa lo editado)
            if publicable(p, cfg) != antes:
                cambios.append(p["sku"])
            for q in hermanos(prods, p):     # el grupo cambia igual que p
                if publicable(q, cfg) != publicable(dict(q, **{c: p[c] for c in _CAMPOS_STOCK if c in p}), cfg):
                    cambios.append(q["sku"])
        else:
            errores += 1
            p["stock_error"] = r.get("error") or "error"
            if leidos == 0 and "rechazó el token" in (r.get("error") or ""):
                break   # token inválido: no insistir con los demás productos
            if "limitó" in (r.get("error") or ""):
                break   # Dropi pidió esperar: se reintenta en el próximo ciclo
        time.sleep(6)   # espaciado para no disparar el límite de Dropi
    # Guardar SOLO los campos de stock sobre la versión ACTUAL de los productos:
    # la lectura tarda ~1 min y en ese tiempo alguien pudo editar un producto
    # (publicaciones, costo…); guardar la copia vieja borraba esos cambios.
    campos = ("stock_proveedor", "stock_ts", "stock_fuente", "stock_error",
              "precio_dropi", "proveedor_dropi")
    with _LOCK:
        actuales = get_productos()
        for p in cola:
            k = str(p["dropi_id"]).strip()
            # todos los productos (vigentes) que usan ese mismo link de Dropi
            for q in actuales:
                if q.get("estado") != "migrado" and not es_externo(q) and \
                        str(q.get("dropi_id") or "").strip() == k:
                    for c in campos:
                        if c in p:
                            q[c] = p[c]
        _save_productos(actuales)
    _propagar_cambios(cambios)
    return {"ok": errores == 0, "leidos": leidos, "errores": errores,
            "cambios": cambios}


def _propagar_cambios(skus):
    fn = _HOOKS.get("propagate")
    if not fn:
        return
    cfg = get_cfg()
    prods = get_productos()
    for sku in skus:
        p = _find(prods, sku)
        if p:
            try:
                fn(sku, publicable(p, cfg))
            except Exception:
                pass


# ── Ventas desde MercadoLibre ────────────────────────────────────────────────

def _ml(path, acct):
    fn = _HOOKS.get("ml_request")
    if not fn:
        return None
    try:
        r = fn("GET", path, acct=acct)
    except Exception:
        return None
    if r is None or r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def _uid(acct):
    if acct not in _UID:
        me = _ml("/users/me", acct)
        if me and me.get("id"):
            _UID[acct] = str(me["id"])
    return _UID.get(acct)


_EST_ENVIO = {
    "delivered": "entregada", "shipped": "en camino",
    "ready_to_ship": "por despachar", "handling": "por despachar",
    "pending": "por despachar", "not_delivered": "no entregada",
    "returned": "devuelta", "cancelled": "cancelada",
}


def _item_map(prods):
    m = {}
    for p in prods:
        for it in p.get("ml_items") or []:
            iid = (it.get("item_id") or "").strip().upper()
            if iid:
                m[iid] = p["sku"]
    return m


def _venta_from(acct, order, oi, sku, prods, tarifas, ventas_prev):
    item = oi.get("item") or {}
    iid = (item.get("id") or "").upper()
    key = "%s|%s|%s" % (acct, order.get("id"), iid)
    prev = ventas_prev.get(key) or {}
    qty = _int(oi.get("quantity"), 1)
    unit = float(oi.get("unit_price") or 0)
    fee = float(oi.get("sale_fee") or 0)
    sh = order.get("shipping") or {}
    sid = str(sh.get("id") or "")
    shipment = _ml("/shipments/%s" % sid, acct) if sid else None
    shipment = shipment or {}
    lt = sh.get("logistic_type") or shipment.get("logistic_type") or ""
    ra = shipment.get("receiver_address") or {}
    state = (ra.get("state") or {}).get("name", "")
    city = (ra.get("city") or {}).get("name", "")
    muni = (ra.get("municipality") or {}).get("name", "")
    barrio = (ra.get("neighborhood") or {}).get("name", "")
    es_flex = lt == "self_service"
    if es_flex:
        zona, tarifa = zona_flex(state, city, muni, tarifas)
        envio = "flex"
    elif lt == "fulfillment":
        zona, tarifa, envio = (city or state), 0, "full"
    else:
        zona, tarifa, envio = (city or muni or state), 0, "agencia"
    # Costo de envío que ML le cobra a BOUN (para el neto estimado).
    cost_ml = prev.get("envio_ml")
    if cost_ml is None and sid:
        c = _ml("/shipments/%s/costs" % sid, acct) or {}
        snd = c.get("senders") or []
        cost_ml = float((snd[0] or {}).get("cost") or 0) if snd else 0.0
    cost_ml = float(cost_ml or 0)
    ship_status = shipment.get("status") or ""
    if (order.get("status") or "") == "cancelled":
        estado = "cancelada"
    else:
        estado = _EST_ENVIO.get(ship_status, ship_status or "por despachar")
        sub = (shipment.get("substatus") or "").lower()
        if ship_status in ("ready_to_ship", "handling") and sub in (
                "dropped_off", "in_hub", "picked_up", "in_transit", "on_route",
                "out_for_delivery", "soon_deliver", "authorized_by_carrier",
                "in_packing_list", "packed", "in_warehouse", "received_by_carrier"):
            estado = "en camino"     # ya lo entregaron a la agencia / transportadora
    p = _find(prods, sku) or {}
    costo_u = prev.get("costo_u")
    if envio == "full":
        # Full = inventario propio (comprado a De Rocha y enviado a Full):
        # su costo es el de compra, no el de dropshipping.
        costo_u = _int(p.get("costo_full") or p.get("costo"), 0) if prev.get("envio") != "full" or costo_u is None else costo_u
    elif costo_u is None:
        costo_u = _int(p.get("costo"), 0)
    created = order.get("date_created") or ""
    try:
        fecha = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(TZ)
        fecha_s = fecha.strftime("%Y-%m-%d %H:%M")
    except Exception:
        fecha_s = created[:16].replace("T", " ")
    bruto = unit * qty
    neto = bruto - fee * qty - cost_ml
    v = {
        "key": key, "acct": acct, "order_id": str(order.get("id")),
        "pack": str(order.get("pack_id") or ""), "ship": sid,
        "item_id": iid, "sku": sku, "titulo": (item.get("title") or "")[:90],
        "fecha": fecha_s, "qty": qty, "precio_u": unit, "bruto": bruto,
        "comision": round(fee * qty), "envio_ml": round(cost_ml),
        "neto_ml": round(neto),
        "envio": envio, "logistic": lt, "zona": zona, "barrio": barrio,
        "localidad": muni,
        "ciudad": city, "depto": state,
        "tarifa_flex": tarifa, "estado": estado, "envio_status": "%s/%s" % (ship_status, (shipment.get("substatus") or "")),
        "comprador": ((order.get("buyer") or {}).get("nickname") or "")[:40],
        "costo_u": costo_u,
        # campos manuales que la sincronización NUNCA pisa
        "excluir": prev.get("excluir", False),
        "envio_override": prev.get("envio_override"),
        "nota": prev.get("nota", ""),
        "leido": _iso(),
    }
    return v


# Devoluciones que ya llegaron a nuestra bodega (sección Devoluciones): esas
# ventas dejan de ser deuda con el proveedor (De Rocha las descuenta al recibir
# la devolución). Las que van a Full no cuentan: no vuelven al proveedor.
_DEV_CACHE = {"t": 0.0, "m": {}}


def _devueltas() -> dict:
    if time.time() - _DEV_CACHE["t"] < 60:
        return _DEV_CACHE["m"]
    m = {}
    try:
        rows = db._sb_get("app_settings?key=eq.devoluciones_v1&select=value")
        if rows:
            items = (json.loads(rows[0]["value"]) or {}).get("items") or {}
            for iid, it in items.items():
                if it.get("llego") and it.get("donde") != "full":
                    skus = [(x.get("sku") or "").upper() for x in (it.get("productos") or [])]
                    m[str(iid)] = {"fecha": it.get("llego"), "titulo": it.get("titulo") or "",
                                   "skus": [k for k in skus if k]}
        _DEV_CACHE.update(t=time.time(), m=m)
    except Exception:
        return _DEV_CACHE["m"]      # si falla, se usa lo último leído
    return m


def calc_venta(v: dict) -> dict:
    """Completa una venta con lo que se le debe al proveedor y la utilidad."""
    v = dict(v)
    envio_prov = v.get("envio_override")
    if envio_prov in (None, ""):
        envio_prov = v.get("tarifa_flex") if v.get("envio") == "flex" else 0
        if v.get("tarifa_no_cobra"):
            envio_prov = 0
    sin_tarifa = v.get("envio") == "flex" and envio_prov is None \
        and v.get("envio_override") in (None, "")
    envio_prov = _int(envio_prov, 0)
    cancel_sin_envio = v.get("estado") == "cancelada" and \
        v.get("logistic") != "fulfillment"
    producto = _int(v.get("costo_u"), 0) * _int(v.get("qty"), 1)
    # Ventas Full: salen de inventario propio (ya comprado a De Rocha); no se
    # le deben al proveedor dropshipping ni entran a los tiquetes.
    propio = v.get("envio") == "full"
    if propio:
        envio_prov = 0
        sin_tarifa = False
    dev = None
    if not propio and v.get("acct") in ("boun", "kat"):
        dm = _devueltas()
        dev = dm.get(str(v.get("order_id") or ""))
        if not dev:
            dp = dm.get(str(v.get("pack") or ""))
            # devolución de un paquete: solo las ventas cuyo SKU va en ella
            if dp and (not dp["skus"] or (v.get("sku") or "").upper() in dp["skus"]):
                dev = dp
    v["devuelta_bodega"] = dev["fecha"] if dev else None
    if v.get("excluir") or cancel_sin_envio or propio or dev:
        debe = 0
    else:
        debe = producto + envio_prov
    v["envio_proveedor"] = envio_prov
    v["costo_producto"] = producto
    v["debe"] = debe
    v["sin_tarifa"] = bool(sin_tarifa)
    v["inventario_propio"] = propio
    v["utilidad"] = (0 if (v.get("excluir") or v.get("estado") == "cancelada" or dev)
                     else _int(v.get("neto_ml")) - (producto if propio else debe))
    v["cuenta"] = not (v.get("excluir") or v.get("estado") == "cancelada" or dev)
    return v


def sync_ventas(full: bool = False) -> dict:
    cfg = get_cfg()
    prods = get_productos()
    tarifas = get_tarifas()
    imap = _item_map(prods)
    with _LOCK:
        ventas = _get(K_VENTAS, {}) or {}
    estado = _get(K_SYNC, {}) or {}
    try:
        desde = datetime.fromisoformat(cfg.get("desde") or DEF_CFG["desde"]).replace(tzinfo=TZ)
    except Exception:
        desde = datetime.fromisoformat(DEF_CFG["desde"]).replace(tzinfo=TZ)
    # Incremental: relee desde 3 días antes de la última lectura completa.
    last = None if full else estado.get("ventas_hasta")
    if last:
        try:
            desde = max(desde, datetime.fromisoformat(last) - timedelta(days=3))
        except Exception:
            pass
    now = _now()
    fmt = "%Y-%m-%dT%H:%M:%S.000-05:00"
    nuevas, errores, vistos = 0, [], set()
    for acct in ("boun", "kat"):
        uid = _uid(acct)
        if not uid:
            errores.append("sin conexión ML %s" % acct.upper())
            continue
        offset = 0
        while True:
            d = _ml("/orders/search?seller=%s&order.date_created.from=%s"
                    "&order.date_created.to=%s&sort=date_asc&limit=50&offset=%d"
                    % (uid, desde.strftime(fmt), now.strftime(fmt), offset), acct)
            if d is None:
                errores.append("orders/search %s" % acct.upper())
                break
            res = d.get("results") or []
            for od in res:
                for oi in od.get("order_items") or []:
                    item = oi.get("item") or {}
                    iid = (item.get("id") or "").upper()
                    ssku = (item.get("seller_sku") or "").strip().upper()
                    sku = imap.get(iid) or (ssku if ssku.startswith("DS-") and _find(prods, ssku) else None)
                    if not sku:
                        continue
                    v = _venta_from(acct, od, oi, sku, prods, tarifas, ventas)
                    if v["key"] not in ventas:
                        nuevas += 1
                    ventas[v["key"]] = v
                    vistos.add(v["key"])
            offset += 50
            if not res or offset >= (d.get("paging") or {}).get("total", 0):
                break
    # Refresca ventas viejas que aún no terminan (fuera de la ventana leída).
    for k, v in list(ventas.items()):
        if k in vistos or v.get("estado") in ("entregada", "cancelada", "devuelta"):
            continue
        if v.get("acct") == "fala":
            continue          # Falabella se refresca en su propio bloque
        od = _ml("/orders/%s" % v["order_id"], v.get("acct") or "boun")
        if not od:
            continue
        for oi in od.get("order_items") or []:
            if ((oi.get("item") or {}).get("id") or "").upper() == v.get("item_id"):
                ventas[k] = _venta_from(v.get("acct") or "boun", od, oi, v["sku"],
                                        prods, tarifas, ventas)
    # Falabella: De Rocha también despacha esas órdenes.
    fala_sin = []
    try:
        import dropship_fala as _fala
        desde_f = desde
        if not estado.get("fala_hasta"):      # primera lectura: todo el histórico
            try:
                desde_f = datetime.fromisoformat(cfg.get("desde") or DEF_CFG["desde"]).replace(tzinfo=TZ)
            except Exception:
                pass
        n_f, err_f, fala_sin = _fala.leer(desde_f, prods, ventas)
        if not err_f:
            estado["fala_hasta"] = now.isoformat()
        nuevas += n_f
        if err_f:
            errores.append(err_f)
    except Exception as e:
        errores.append("Falabella: %s" % str(e)[:100])
    # Un envío Flex con varias órdenes (pack) se le paga al proveedor UNA vez.
    por_envio = {}
    for k in sorted(ventas):
        v = ventas[k]
        v.pop("tarifa_no_cobra", None)
        if v.get("envio") == "flex" and v.get("ship"):
            if v["ship"] in por_envio:
                v["tarifa_no_cobra"] = True
            else:
                por_envio[v["ship"]] = k
    with _LOCK:
        _put(K_VENTAS, ventas)
    estado.update({"ventas_ts": _iso(), "ventas_hasta": now.isoformat(),
                   "ventas_error": "; ".join(errores)[:200],
                   "fala_sin": fala_sin[:40]})
    _put(K_SYNC, estado)
    return {"ok": not errores, "nuevas": nuevas, "total": len(ventas),
            "errores": errores}


# ── Inventario central (para Mapeo y motor de stock) ─────────────────────────

def ensure_inventory(p: dict) -> dict:
    """Crea (si falta) el producto DS-… en inventory_products y vincula sus
    publicaciones para que el motor de stock y el Mapeo lo reconozcan."""
    from urllib.parse import quote
    if es_externo(p) and p.get("stock_proveedor") is None:
        # Sin stock cargado no entra al motor (si entrara, publicaría 0 y
        # pausaría las publicaciones). Se maneja a mano en ML hasta cargar stock.
        return {"ok": True, "omitido": "De Rocha sin stock: fuera del motor"}
    sku = p["sku"]
    rows = db._sb_get("inventory_products?code=eq.%s&select=id,name,cost_product"
                      % quote(sku, safe="")) or []
    if rows:
        pid = rows[0]["id"]
        if _int(rows[0].get("cost_product")) != _int(p.get("costo")):
            db.inv_update_product(pid, {"cost_product": float(p.get("costo") or 0)})
    else:
        r = db.inv_create_product(sku, p.get("nombre") or sku, "dropshipping",
                                  cost_product=float(p.get("costo") or 0))
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error")}
        pid = r.get("id")
        if pid:
            db.inv_update_product(pid, {"owner": "dropshipping",
                                        "notes": "Dropshipping · %s" % nombre_prov(p)})
    links = 0
    for it in p.get("ml_items") or []:
        iid = (it.get("item_id") or "").strip().upper()
        if not iid or not pid:
            continue
        ch = "mercadolibre_kat" if it.get("acct") == "kat" else "mercadolibre"
        if db.inv_link_add(pid, ch, iid, {"title": p.get("nombre") or ""}):
            links += 1
    return {"ok": True, "pid": pid, "links": links}


# ── Resumen / KPIs / ganadores ───────────────────────────────────────────────

def _parse_fecha(s):
    try:
        return datetime.strptime((s or "")[:16], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    except Exception:
        return None


def resumen() -> dict:
    cfg = get_cfg()
    prods = get_productos()
    tarifas = get_tarifas()
    ventas = [calc_venta(v) for v in (_get(K_VENTAS, {}) or {}).values()]
    ventas.sort(key=lambda v: v.get("fecha") or "", reverse=True)
    pagos = _get(K_PAGOS, []) or []
    sync = _get(K_SYNC, {}) or {}
    total_debe = sum(v["debe"] for v in ventas)
    pagado = sum(_int(p.get("monto")) for p in pagos)
    hace30 = _now() - timedelta(days=30)
    hace7 = _now() - timedelta(days=7)

    by_sku = {}
    for v in ventas:
        s = by_sku.setdefault(v["sku"], {"u30": 0, "u7": 0, "uall": 0, "v30": 0,
                                         "bruto30": 0, "util30": 0, "utilall": 0,
                                         "cancel30": 0, "ultima": ""})
        f = _parse_fecha(v.get("fecha"))
        if v["cuenta"]:
            s["uall"] += v["qty"]
            s["utilall"] += v["utilidad"]
        if v.get("fecha", "") > s["ultima"]:
            s["ultima"] = v.get("fecha", "")
        if f and f >= hace30:
            if v["cuenta"]:
                s["u30"] += v["qty"]
                s["v30"] += 1
                s["bruto30"] += v["bruto"]
                s["util30"] += v["utilidad"]
            elif v.get("estado") == "cancelada":
                s["cancel30"] += 1
        if f and f >= hace7 and v["cuenta"]:
            s["u7"] += v["qty"]

    meta_u = _int(cfg.get("ganador_ventas30"), 15)
    meta_m = float(cfg.get("ganador_margen_pct") or 20)
    out_prods, ganadores = [], []
    for p in prods:
        s = by_sku.get(p["sku"], {"u30": 0, "u7": 0, "uall": 0, "v30": 0,
                                  "bruto30": 0, "util30": 0, "utilall": 0,
                                  "cancel30": 0, "ultima": ""})
        margen = (s["util30"] / s["bruto30"] * 100.0) if s["bruto30"] else None
        reclamos = _int(p.get("reclamos_calidad"))
        ok_u = s["u30"] >= meta_u
        ok_m = margen is not None and margen >= meta_m
        ok_r = reclamos == 0
        q = dict(p)
        q.update({
            "proveedor_tipo": tipo_prov(p),
            "sin_control": es_externo(p) and p.get("stock_proveedor") is None,
            "publicable": publicable(p, cfg),
            "colchon_efectivo": (p.get("colchon_pct") if p.get("colchon_pct") not in (None, "")
                                 else cfg["colchon_pct"]),
            "ventas30": s["u30"], "ventas7": s["u7"], "ventas_total": s["uall"],
            "util30": s["util30"], "util_total": s["utilall"],
            "margen30": round(margen, 1) if margen is not None else None,
            "cancel30": s["cancel30"], "ultima_venta": s["ultima"],
            "criterios": {"ventas": ok_u, "margen": ok_m, "reclamos": ok_r},
            "ganador": ok_u and ok_m and ok_r and p.get("estado") != "migrado",
            "dias_cobertura": (round(publicable(p, cfg) / (s["u30"] / 30.0))
                               if s["u30"] else None),
        })
        q["comparte_con"] = [h["sku"] for h in hermanos(prods, p)] if p.get("estado") != "migrado" else []
        q.pop("costos_hist", None)
        out_prods.append(q)
        if q["ganador"]:
            ganadores.append(p["sku"])

    activos = [q for q in out_prods if q.get("estado") == "activo"]
    vigentes = [q for q in out_prods if q.get("estado") != "migrado"]
    pub_dr = sum(len(q.get("ml_items") or []) for q in vigentes if q["proveedor_tipo"] == "derocha")
    # de esas, las de productos tomados de la tienda de De Rocha en ML
    pub_ml = sum(len(q.get("ml_items") or []) for q in vigentes if es_mlprov(q))
    pub_dp = sum(len(q.get("ml_items") or []) for q in vigentes if q["proveedor_tipo"] == "dropi")
    # Lo que se le debe a cada proveedor (los pagos registrados son generales)
    etq_sku = {(q.get("sku") or "").upper(): nombre_prov(q, cfg) for q in out_prods}
    debe_prov = {}
    for v in ventas:
        etq = etq_sku.get((v.get("sku") or "").upper(), cfg["proveedor"])
        debe_prov[etq] = debe_prov.get(etq, 0) + _int(v.get("debe"))
    v30 = [v for v in ventas if v["cuenta"] and (_parse_fecha(v.get("fecha")) or hace30) >= hace30]
    return {
        "cfg": cfg, "tarifas": tarifas,
        "has_token": bool(db.get_setting(K_TOKEN, "")),
        "productos": out_prods, "ventas": ventas, "pagos": pagos,
        "sync": sync, "syncing": _SYNC_LOCK.locked(),
        "ganadores": ganadores,
        "kpis": {
            "saldo": total_debe - pagado, "total_debe": total_debe,
            "pagado": pagado,
            # un solo conteo por link del proveedor (el stock es compartido)
            "stock_total": sum(_int(q.get("stock_proveedor")) for q in _unicos(activos)),
            "publicable_total": sum(q["publicable"] for q in _unicos(activos)),
            "activos": len(activos), "productos": len(out_prods),
            "unid30": sum(v["qty"] for v in v30),
            "ventas30": len(v30),
            "util30": sum(v["utilidad"] for v in v30),
            "bruto30": sum(v["bruto"] for v in v30),
            "sin_tarifa": sum(1 for v in ventas if v["sin_tarifa"] and v["cuenta"]),
            "por_despachar": sum(1 for v in ventas if v.get("estado") == "por despachar"),
            "sin_stock": sum(1 for q in activos if q["publicable"] <= 0 and not q["sin_control"]),
            "sin_control": sum(1 for q in activos if q["sin_control"]),
            "publicaciones": pub_dp + pub_dr,
            "pub_dropi": pub_dp, "pub_derocha": pub_dr, "pub_ml": pub_ml,
            "prod_dropi": sum(1 for q in vigentes if q["proveedor_tipo"] == "dropi"),
            "prod_derocha": sum(1 for q in vigentes if q["proveedor_tipo"] == "derocha"),
            "prod_ml": sum(1 for q in vigentes if es_mlprov(q)),
            "debe_por_proveedor": debe_prov,
        },
    }


def _unicos(prods):
    out, vistos = [], set()
    for q in prods:
        k = fuente_key(q) or ("sku:" + q["sku"])
        if k not in vistos:
            vistos.add(k)
            out.append(q)
    return out


def alertas_count() -> int:
    try:
        r = resumen()
        k = r["kpis"]
        return int(k["sin_tarifa"] + k["sin_stock"])
    except Exception:
        return 0


def run_sync(stock=True, ventas=True, full=False) -> dict:
    """Sincronización completa (con candado para no correr dos a la vez)."""
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True}
    out = {}
    try:
        for p in get_productos():
            if p.get("estado") != "migrado":
                try:
                    ensure_inventory(p)
                except Exception:
                    pass
        if stock:
            out["stock"] = sync_stock()
        if ventas:
            out["ventas"] = sync_ventas(full=full)
        st = _get(K_SYNC, {}) or {}
        st["ultimo"] = _iso()
        if stock:
            st["stock_ts"] = _iso()
            st["stock_error"] = "" if (out["stock"].get("ok")) else \
                (out["stock"].get("error") or "%s error(es)" % out["stock"].get("errores"))
        _put(K_SYNC, st)
    finally:
        _SYNC_LOCK.release()
    return out


def _loop():
    time.sleep(90)
    try:
        arreglar_skus_invalidos()
    except Exception:
        pass
    while True:
        try:
            cfg = get_cfg()
            if db.get_setting(K_TOKEN, ""):
                run_sync(stock=True, ventas=True)
            else:
                run_sync(stock=False, ventas=True)
            time.sleep(max(5, _int(cfg.get("sync_min"), 15)) * 60)
        except Exception:
            time.sleep(600)


# ── Cambio de SKU ────────────────────────────────────────────────────────────

def renombrar_sku(viejo: str, nuevo: str) -> dict:
    """Cambia el SKU de un producto dropshipping en todos lados: el producto,
    sus ventas registradas y el código del inventario central (motor/Mapeo).
    Las publicaciones siguen vinculadas por su MCO."""
    from urllib.parse import quote
    with _LOCK:
        prods = get_productos()
        p = _find(prods, viejo)
        if not p:
            raise HTTPException(404, "No existe %s" % viejo)
        if _find(prods, nuevo) and _find(prods, nuevo) is not p:
            raise HTTPException(400, "El SKU %s ya existe en dropshipping." % nuevo)
        rows_new = db._sb_get("inventory_products?code=eq.%s&select=id" % quote(nuevo, safe="")) or []
        if rows_new:
            raise HTTPException(400, "El código %s ya existe en el inventario central." % nuevo)
        anterior = p["sku"]
        rows = db._sb_get("inventory_products?code=eq.%s&select=id" % quote(anterior, safe="")) or []
        inv_ok = None
        for row in rows:
            inv_ok = bool(db.inv_update_product(row["id"], {"code": nuevo}))
        p["sku"] = nuevo
        p.setdefault("skus_hist", []).append({"fecha": _iso(), "antes": anterior, "despues": nuevo})
        _save_productos(prods)
        ventas = _get(K_VENTAS, {}) or {}
        n = 0
        for v in ventas.values():
            if (v.get("sku") or "").upper() == anterior.upper():
                v["sku"] = nuevo
                n += 1
        if n:
            _put(K_VENTAS, ventas)
    return {"antes": anterior, "despues": nuevo, "ventas": n,
            "inventario": inv_ok if rows else "sin fila"}


def arreglar_skus_invalidos() -> list:
    """SKUs viejos con caracteres no válidos (p. ej. un link de De Rocha con
    '/'): se renombran con el nombre del producto, como los de Dropi."""
    hechos = []
    for p in list(get_productos()):
        sku = p.get("sku") or ""
        if _SKU_OK.match(sku):
            continue
        base = sku_desde_nombre(p.get("nombre") or "", derocha=es_derocha(p)) or \
            ("DS-DR-PRODUCTO" if es_derocha(p) else "DS-PRODUCTO")
        nuevo = sku_libre(base, get_productos(), excluir=p)
        try:
            hechos.append(renombrar_sku(sku, nuevo))
        except Exception as e:
            hechos.append({"antes": sku, "error": str(e)})
    return hechos


# ── API ──────────────────────────────────────────────────────────────────────

class MlItemIn(BaseModel):
    acct: str = "boun"
    item_id: str


class ProductoIn(BaseModel):
    sku: str
    nombre: str
    costo: float = 0
    dropi_id: Optional[str] = None
    proveedor_dropi: Optional[str] = ""
    link_dropi: Optional[str] = ""
    colchon_pct: Optional[float] = None
    ml_items: List[MlItemIn] = []
    notas: Optional[str] = ""
    proveedor_tipo: Optional[str] = "dropi"     # "dropi" | "derocha" | "ml"
    link_derocha: Optional[str] = ""
    link_ml: Optional[str] = ""                 # publicación del proveedor en ML
    stock_inicial: Optional[int] = None         # opcional (De Rocha no muestra stock)


class ProductoPatch(BaseModel):
    nombre: Optional[str] = None
    costo: Optional[float] = None
    dropi_id: Optional[str] = None
    proveedor_dropi: Optional[str] = None
    link_dropi: Optional[str] = None
    colchon_pct: Optional[float] = None
    quitar_colchon_propio: Optional[bool] = None
    ml_items: Optional[List[MlItemIn]] = None
    notas: Optional[str] = None
    estado: Optional[str] = None
    reclamos_calidad: Optional[int] = None
    link_derocha: Optional[str] = None
    link_ml: Optional[str] = None
    aplicar_costo_ventas: Optional[bool] = None   # pasar el costo nuevo a las ventas ya registradas
    costo_full: Optional[float] = None            # costo de compra del inventario propio enviado a Full
    sku: Optional[str] = None                     # SKU nuevo (renombrar)


class StockIn(BaseModel):
    stock: int


class VentaPatch(BaseModel):
    excluir: Optional[bool] = None
    envio_override: Optional[float] = None
    quitar_override: Optional[bool] = None
    nota: Optional[str] = None


class PagoIn(BaseModel):
    monto: float
    fecha: Optional[str] = ""
    nota: Optional[str] = ""


class TarifaIn(BaseModel):
    zona: str
    tarifa: float
    claves: List[str] = []


class CfgIn(BaseModel):
    proveedor: Optional[str] = None
    colchon_pct: Optional[float] = None
    colchon_min: Optional[int] = None
    desde: Optional[str] = None
    ganador_ventas30: Optional[int] = None
    ganador_margen_pct: Optional[float] = None
    dropi_base: Optional[str] = None
    sync_min: Optional[int] = None
    corte_conciliado: Optional[str] = None
    fala_comision_pct: Optional[float] = None
    tarifas: Optional[List[TarifaIn]] = None
    dropi_token: Optional[str] = None
    borrar_token: Optional[bool] = None


def _clean_items(items):
    out, seen = [], set()
    for it in items or []:
        d = it if isinstance(it, dict) else it.dict()
        iid = re.sub(r"[^A-Z0-9]", "", (d.get("item_id") or "").upper())
        if not iid:
            continue
        if not iid.startswith("MCO"):
            iid = "MCO" + iid
        acct = "kat" if d.get("acct") == "kat" else "boun"
        if (acct, iid) in seen:
            continue
        seen.add((acct, iid))
        out.append({"acct": acct, "item_id": iid})
    return out


def build_router(current_user, admin, ml_request, propagate) -> APIRouter:
    _HOOKS["ml_request"] = ml_request
    _HOOKS["propagate"] = propagate
    r = APIRouter()

    import dropship_tiq as tiq

    @r.get("/api/dropship")
    def ds_get(user: dict = Depends(current_user)):
        return tiq.aplicar_a_resumen(resumen())

    @r.get("/api/dropship/count")
    def ds_count(user: dict = Depends(current_user)):
        return {"count": alertas_count()}

    @r.post("/api/dropship/sync")
    def ds_sync(stock: bool = True, ventas: bool = True, full: bool = False,
                user: dict = Depends(current_user)):
        if _SYNC_LOCK.locked():
            return {"ok": True, "busy": True}
        # full=True relee las ventas desde el inicio (no solo los últimos 3 días)
        threading.Thread(target=run_sync, kwargs={"stock": stock, "ventas": ventas,
                                                  "full": full},
                         daemon=True).start()
        return {"ok": True, "started": True}

    @r.post("/api/dropship/leer-dropi")
    def ds_leer_dropi(data: dict, user: dict = Depends(admin)):
        pid = dropi_id_from(str(data.get("link") or ""))
        if not pid:
            raise HTTPException(400, "No encontré el ID en ese link. Debe verse como …/product-details/1866621/…")
        token = db.get_setting(K_TOKEN, "")
        prods = get_productos()
        usan = [{"sku": p["sku"], "nombre": p.get("nombre") or ""} for p in prods
                if not es_derocha(p) and str(p.get("dropi_id") or "") == pid
                and p.get("estado") != "migrado"]
        out = {"ok": True, "dropi_id": pid, "ya_existe": usan[0]["sku"] if usan else None,
               "usan_link": usan,
               "link": "https://app.dropi.co/dashboard/product-details/%s/x" % pid}
        if not token:
            out.update({"leido": False, "error": "Falta el token de Dropi"})
            return out
        res = dropi_fetch(pid, token, get_cfg().get("dropi_base"))
        if not res.get("ok"):
            out.update({"leido": False, "error": res.get("error")})
            return out
        base = sku_desde_nombre(res.get("nombre") or "")
        out["sku_sugerido"] = sku_libre(base, prods) if base else ""
        out.update({"leido": True, "nombre": res.get("nombre"), "stock": res.get("stock"),
                    "precio": res.get("precio"), "sugerido": res.get("sugerido"),
                    "proveedor": res.get("proveedor"), "sku_dropi": res.get("sku_dropi"),
                    "pistas": res.get("pistas") or []})
        return out

    @r.post("/api/dropship/leer-derocha")
    def ds_leer_derocha(data: dict, user: dict = Depends(admin)):
        ref, link = derocha_ref_from(str(data.get("link") or ""))
        if not ref:
            raise HTTPException(400, "No reconocí ese link de De Rocha. Debe verse como "
                                     "https://derocha.com.co/shop/nombre-del-producto-1234")
        prods = get_productos()
        usan = [{"sku": p["sku"], "nombre": p.get("nombre") or ""} for p in prods
                if es_derocha(p) and (p.get("derocha_ref") or "") == ref
                and p.get("estado") != "migrado"]
        out = {"ok": True, "ref": ref, "link": link,
               "ya_existe": usan[0]["sku"] if usan else None, "usan_link": usan}
        res = derocha_fetch(link)
        if not res.get("ok"):
            out.update({"leido": False, "error": res.get("error")})
            return out
        base = sku_desde_nombre(res["nombre"], derocha=True)
        out.update({"leido": True, "nombre": res["nombre"], "precio": res.get("precio"),
                    "foto": res.get("foto") or "",
                    "sku_sugerido": sku_libre(base, prods) if base else ""})
        return out

    @r.post("/api/dropship/leer-ml-proveedor")
    def ds_leer_mlprov(data: dict, user: dict = Depends(admin)):
        res = mlprov_fetch(str(data.get("link") or ""))
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "No se pudo leer la publicación.")
        prods = get_productos()
        usan = [{"sku": p["sku"], "nombre": p.get("nombre") or ""} for p in prods
                if es_mlprov(p) and (p.get("ml_ref") or "").upper() == res["ref"]
                and p.get("estado") != "migrado"]
        base = sku_desde_nombre(res["nombre"], derocha=True)
        res.update({"leido": True, "ya_existe": usan[0]["sku"] if usan else None,
                    "usan_link": usan,
                    "sku_sugerido": sku_libre(base, prods) if base else ""})
        return res

    @r.post("/api/dropship/leer-ml")
    def ds_leer_ml(data: dict, user: dict = Depends(admin)):
        iid = ml_item_from(str(data.get("link") or ""))
        if not iid:
            raise HTTPException(400, "No encontré el código MCO en ese link.")
        acc_pref = data.get("acct")
        orden = [acc_pref] if acc_pref in ("boun", "kat") else []
        orden += [a for a in ("boun", "kat") if a not in orden]
        me = {}
        for acct in orden:
            try:
                me[acct] = (_ml("/users/me", acct) or {}).get("id")
            except Exception:
                me[acct] = None
        it = _ml("/items/%s" % iid, orden[0]) or {}
        if not it.get("id"):
            return {"ok": True, "item_id": iid, "leido": False,
                    "error": "MercadoLibre no devolvió la publicación %s" % iid}
        acct = next((a for a, uid in me.items() if uid and str(uid) == str(it.get("seller_id"))), None)
        ssku = ""
        for a in it.get("attributes") or []:
            if a.get("id") == "SELLER_SKU":
                ssku = a.get("value_name") or ""
        dup = next((p["sku"] for p in get_productos()
                    for x in (p.get("ml_items") or []) if x.get("item_id") == iid), None)
        return {"ok": True, "leido": True, "item_id": iid, "acct": acct,
                "ajena": acct is None, "titulo": it.get("title"), "precio": it.get("price"),
                "estado": it.get("status"), "seller_sku": ssku, "ya_en": dup,
                "foto": (it.get("thumbnail") or "").replace("http://", "https://")}

    @r.post("/api/dropship/productos")
    def ds_crear(data: ProductoIn, user: dict = Depends(admin)):
        mlp = (data.proveedor_tipo or "") == "ml" or (
            (data.proveedor_tipo or "") == "derocha" and bool((data.link_ml or "").strip())
            and not (data.link_derocha or "").strip())
        dr = (data.proveedor_tipo or "") == "derocha" and not mlp
        dr_ref, dr_link = derocha_ref_from(data.link_derocha or "") if dr else ("", "")
        if dr and not dr_ref:
            raise HTTPException(400, "Falta un link válido de De Rocha (derocha.com.co).")
        ml_info = {}
        if mlp:
            ml_info = mlprov_fetch(data.link_ml or "")
            if not ml_info.get("ok"):
                raise HTTPException(400, ml_info.get("error") or "Falta el link de la publicación del proveedor en MercadoLibre.")
        sku = limpiar_sku(data.sku, derocha=dr or mlp)
        prods = get_productos()
        if _find(prods, sku):
            raise HTTPException(400, "El SKU %s ya existe en dropshipping. Prueba con %s."
                                % (sku, sku_libre(sku, prods)))
        # Un link ya registrado SÍ se permite (mismo producto del proveedor
        # publicado con otro enfoque): el nuevo comparte el stock del grupo.
        p = {"sku": sku, "nombre": data.nombre.strip(), "costo": _int(data.costo),
             "dropi_id": (str(data.dropi_id).strip() or None) if data.dropi_id else None,
             "proveedor_dropi": data.proveedor_dropi or "",
             "link_dropi": data.link_dropi or "",
             "stock_proveedor": None, "stock_ts": "", "stock_fuente": "",
             "stock_error": "", "colchon_pct": data.colchon_pct,
             "estado": "activo", "ml_items": _clean_items(data.ml_items),
             "reclamos_calidad": 0, "notas": data.notas or "",
             "creado": _iso(), "creado_por": user.get("username", ""),
             "costos_hist": []}
        if p["dropi_id"] and not p["link_dropi"]:
            p["link_dropi"] = "https://app.dropi.co/dashboard/product-details/%s/x" % p["dropi_id"]
        if mlp:
            # Es De Rocha (su tienda en ML): cuenta igual, solo cambia el link
            p.update({"proveedor_tipo": "derocha", "derocha_ref": "", "link_derocha": "",
                      "ml_ref": ml_info["ref"], "link_ml": ml_info["link"],
                      "ml_seller_id": ml_info.get("seller_id"),
                      "tienda_ml": ml_info.get("vendedor") or "",
                      "dropi_id": None, "link_dropi": "", "proveedor_dropi": "De Rocha"})
        if dr or mlp:
            if dr:
                p.update({"proveedor_tipo": "derocha", "derocha_ref": dr_ref,
                          "link_derocha": dr_link, "dropi_id": None, "link_dropi": "",
                          "proveedor_dropi": data.proveedor_dropi or "De Rocha"})
            if data.stock_inicial is not None and str(data.stock_inicial) != "":
                p.update({"stock_proveedor": max(0, int(data.stock_inicial)),
                          "stock_ts": _iso(), "stock_fuente": "manual",
                          "stock_por": user.get("username", "")})
        grupo = hermanos(prods, p)
        if grupo:
            ref = max(grupo, key=lambda q: q.get("stock_ts") or "")
            if ref.get("stock_proveedor") is not None or p.get("stock_proveedor") is None:
                _copiar_stock(ref, [p])          # hereda el stock compartido
            else:
                _copiar_stock(p, grupo)          # stock inicial nuevo → todo el grupo
            if p.get("colchon_pct") is None and ref.get("colchon_pct") is not None:
                p["colchon_pct"] = ref["colchon_pct"]
        prods.append(p)
        _save_productos(prods)
        inv = ensure_inventory(p)
        if grupo:
            _propagar_cambios([p["sku"]] + [q["sku"] for q in grupo])
        return {"ok": True, "sku": sku, "inventario": inv,
                "comparte_con": [q["sku"] for q in grupo]}

    @r.patch("/api/dropship/productos/{sku:path}")
    def ds_editar(sku: str, data: ProductoPatch, user: dict = Depends(admin)):
        prods = get_productos()
        p = _find(prods, sku)
        if not p:
            raise HTTPException(404, "No existe %s" % sku)
        d = data.dict(exclude_unset=True)
        if d.get("costo_full") is not None:
            p["costo_full"] = _int(d["costo_full"]) or None
        if "costo" in d and _int(d["costo"]) != _int(p.get("costo")):
            p.setdefault("costos_hist", []).append(
                {"fecha": _iso(), "antes": p.get("costo"), "despues": _int(d["costo"]),
                 "por": user.get("username", "")})
            p["costo"] = _int(d["costo"])
        if es_derocha(p):
            if p.get("proveedor_tipo") == "ml":
                p["proveedor_tipo"] = "derocha"
            d.pop("dropi_id", None)
            d.pop("link_dropi", None)
            if d.get("link_ml") and not d.get("link_derocha"):
                info = mlprov_fetch(d["link_ml"])
                if not info.get("ok"):
                    raise HTTPException(400, info.get("error") or "Ese link no es de una publicación de MercadoLibre.")
                p["ml_ref"], p["link_ml"] = info["ref"], info["link"]
                p["ml_seller_id"] = info.get("seller_id")
                p["tienda_ml"] = info.get("vendedor") or p.get("tienda_ml") or ""
                p["derocha_ref"], p["link_derocha"] = "", ""
        if es_derocha(p):
            d.pop("dropi_id", None)
            d.pop("link_dropi", None)
            if d.get("link_derocha"):
                ref, link = derocha_ref_from(d["link_derocha"])
                if not ref:
                    raise HTTPException(400, "Ese link no es de un producto de De Rocha.")
                p["derocha_ref"], p["link_derocha"] = ref, link
                for k in ("ml_ref", "link_ml", "ml_seller_id", "tienda_ml"):
                    p.pop(k, None)
        for k in ("nombre", "proveedor_dropi", "link_dropi", "notas"):
            if k in d and d[k] is not None:
                p[k] = d[k]
        if "dropi_id" in d:
            p["dropi_id"] = (str(d["dropi_id"]).strip() or None) if d["dropi_id"] else None
            if p["dropi_id"]:
                p["link_dropi"] = p.get("link_dropi") or \
                    "https://app.dropi.co/dashboard/product-details/%s/x" % p["dropi_id"]
                if p.get("stock_error", "").startswith("Falta el link"):
                    p["stock_error"] = ""
        key_antes = fuente_key(p)
        if d.get("quitar_colchon_propio"):
            p["colchon_pct"] = None
        elif "colchon_pct" in d and d["colchon_pct"] is not None:
            p["colchon_pct"] = max(0.0, min(90.0, float(d["colchon_pct"])))
        grupo = hermanos(prods, p)
        if grupo and fuente_key(p) != key_antes:
            # el link cambió y ahora coincide con otro producto: toma su stock
            ref = max(grupo, key=lambda q: q.get("stock_ts") or "")
            _copiar_stock(ref, [p])
        for q in grupo:                  # el colchón sale del mismo stock: igual en el grupo
            q["colchon_pct"] = p.get("colchon_pct")
        if "reclamos_calidad" in d and d["reclamos_calidad"] is not None:
            p["reclamos_calidad"] = max(0, int(d["reclamos_calidad"]))
        if d.get("estado") in ("activo", "pausado"):
            p["estado"] = d["estado"]
        nueva_pub = False
        if "ml_items" in d and d["ml_items"] is not None:
            nuevos = _clean_items(d["ml_items"])
            nueva_pub = {x["item_id"] for x in nuevos} - {x.get("item_id") for x in (p.get("ml_items") or [])}
            p["ml_items"] = nuevos
        _save_productos(prods)
        ventas_act = 0
        if d.get("aplicar_costo_ventas"):
            # El costo de cada venta queda congelado al registrarla; con esta
            # opción se reemplaza por el costo actual del producto (p. ej. para
            # cuadrar con la factura del proveedor).
            with _LOCK:
                ventas = _get(K_VENTAS, {}) or {}
                for v in ventas.values():
                    if (v.get("sku") or "").upper() != p["sku"].upper():
                        continue
                    nuevo = _int(p.get("costo_full") or p.get("costo")) if v.get("envio") == "full" \
                        else _int(p.get("costo"))
                    if _int(v.get("costo_u"), -1) != nuevo:
                        v["costo_u"] = nuevo
                        ventas_act += 1
                _put(K_VENTAS, ventas)
        if nueva_pub:
            # Publicación recién vinculada: relee TODAS las ventas (las viejas
            # de esa publicación no entraban con la lectura incremental).
            st = _get(K_SYNC, {}) or {}
            st.pop("ventas_hasta", None)
            _put(K_SYNC, st)
        renombrado = None
        if d.get("sku") and d["sku"].strip():
            nuevo = limpiar_sku(d["sku"], derocha=es_derocha(p))
            if nuevo != p["sku"].upper():
                renombrado = renombrar_sku(p["sku"], nuevo)
                p = _find(get_productos(), nuevo) or p
        inv = ensure_inventory(p) if p.get("estado") != "migrado" else None
        _propagar_cambios([p["sku"]] + [q["sku"] for q in grupo])
        return {"ok": True, "inventario": inv, "ventas_actualizadas": ventas_act,
                "sku": p["sku"], "renombrado": renombrado}

    @r.post("/api/dropship/arreglar-skus")
    def ds_arreglar_skus(user: dict = Depends(admin)):
        return {"ok": True, "renombrados": arreglar_skus_invalidos()}

    @r.post("/api/dropship/productos/{sku:path}/stock")
    def ds_stock_manual(sku: str, data: StockIn, user: dict = Depends(current_user)):
        prods = get_productos()
        p = _find(prods, sku)
        if not p:
            raise HTTPException(404, "No existe %s" % sku)
        p["stock_proveedor"] = max(0, int(data.stock))
        p["stock_ts"] = _iso()
        p["stock_fuente"] = "manual"
        p["stock_por"] = user.get("username", "")
        p["stock_error"] = ""
        grupo = hermanos(prods, p)
        _copiar_stock(p, grupo)          # mismo stock para todos los que usan el link
        _save_productos(prods)
        for q in [p] + grupo:
            if es_externo(q) and q.get("estado") != "migrado":
                try:
                    ensure_inventory(q)   # primer stock de De Rocha / ML: entra al motor
                except Exception:
                    pass
        _propagar_cambios([p["sku"]] + [q["sku"] for q in grupo])
        return {"ok": True, "publicable": publicable(p),
                "comparte_con": [q["sku"] for q in grupo]}

    @r.post("/api/dropship/productos/{sku:path}/migrar")
    def ds_migrar(sku: str, user: dict = Depends(admin)):
        prods = get_productos()
        p = _find(prods, sku)
        if not p:
            raise HTTPException(404, "No existe %s" % sku)
        p["estado"] = "migrado"
        p["migrado_ts"] = _iso()
        p["migrado_por"] = user.get("username", "")
        _save_productos(prods)
        return {"ok": True}

    @r.post("/api/dropship/productos/{sku:path}/reactivar")
    def ds_reactivar(sku: str, user: dict = Depends(admin)):
        prods = get_productos()
        p = _find(prods, sku)
        if not p:
            raise HTTPException(404, "No existe %s" % sku)
        p["estado"] = "activo"
        p.pop("migrado_ts", None)
        _save_productos(prods)
        ensure_inventory(p)
        _propagar_cambios([p["sku"]])
        return {"ok": True}

    @r.delete("/api/dropship/productos/{sku:path}")
    def ds_borrar(sku: str, user: dict = Depends(admin)):
        prods = get_productos()
        p = _find(prods, sku)
        if not p:
            raise HTTPException(404, "No existe %s" % sku)
        prods.remove(p)
        _save_productos(prods)
        return {"ok": True}

    @r.patch("/api/dropship/ventas/{key:path}")
    def ds_venta(key: str, data: VentaPatch, user: dict = Depends(admin)):
        with _LOCK:
            ventas = _get(K_VENTAS, {}) or {}
            v = ventas.get(key)
            if not v:
                raise HTTPException(404, "Venta no encontrada")
            d = data.dict(exclude_unset=True)
            if d.get("quitar_override"):
                v["envio_override"] = None
            elif "envio_override" in d and d["envio_override"] is not None:
                v["envio_override"] = max(0, _int(d["envio_override"]))
            if "excluir" in d and d["excluir"] is not None:
                v["excluir"] = bool(d["excluir"])
            if "nota" in d and d["nota"] is not None:
                v["nota"] = d["nota"][:200]
            ventas[key] = v
            _put(K_VENTAS, ventas)
        return {"ok": True, "venta": calc_venta(v)}

    @r.post("/api/dropship/pagos")
    def ds_pago(data: PagoIn, user: dict = Depends(admin)):
        if data.monto <= 0:
            raise HTTPException(400, "El monto debe ser mayor a 0")
        with _LOCK:
            pagos = _get(K_PAGOS, []) or []
            pagos.append({"id": secrets.token_hex(6), "monto": _int(data.monto),
                          "fecha": (data.fecha or _now().strftime("%Y-%m-%d"))[:10],
                          "nota": (data.nota or "")[:200],
                          "created_by": user.get("username", ""),
                          "created_at": _iso()})
            _put(K_PAGOS, pagos)
        return {"ok": True}

    @r.delete("/api/dropship/pagos/{pid}")
    def ds_pago_borrar(pid: str, user: dict = Depends(admin)):
        with _LOCK:
            pagos = [p for p in (_get(K_PAGOS, []) or []) if p.get("id") != pid]
            _put(K_PAGOS, pagos)
            # Si el pago era de un tiquete, el tiquete vuelve a "aprobado".
            tiqs = _get(tiq.K_TIQ, []) or []
            cambio = False
            for t in tiqs:
                if t.get("pago_id") == pid:
                    t["pago_id"] = ""
                    t["estado"] = "pendiente" if t.get("historico") else "aprobado"
                    cambio = True
            if cambio:
                _put(tiq.K_TIQ, tiqs)
        return {"ok": True}

    @r.post("/api/dropship/config")
    def ds_config(data: CfgIn, user: dict = Depends(admin)):
        d = data.dict(exclude_unset=True)
        cfg = _get(K_CFG, {}) or {}
        for k in ("proveedor", "colchon_pct", "colchon_min", "desde",
                  "ganador_ventas30", "ganador_margen_pct", "dropi_base", "sync_min",
                  "corte_conciliado", "fala_comision_pct"):
            if k in d and d[k] is not None:
                cfg[k] = d[k]
        if "colchon_pct" in cfg:
            cfg["colchon_pct"] = max(0.0, min(90.0, float(cfg["colchon_pct"])))
        _put(K_CFG, cfg)
        if d.get("tarifas") is not None:
            tars = []
            for t in d["tarifas"]:
                claves = [_norm(c) for c in (t.get("claves") or []) if _norm(c)]
                if t.get("zona") and claves:
                    tars.append({"zona": t["zona"].strip(), "tarifa": _int(t.get("tarifa")),
                                 "claves": claves})
            if tars:
                _put(K_TAR, tars)
        if d.get("borrar_token"):
            db.set_setting(K_TOKEN, "")
        elif d.get("dropi_token"):
            tk = _clean_token(d["dropi_token"])
            if len(tk) < 100 or "jwt" in token_info(tk):
                raise HTTPException(400, "Ese no parece el token de Dropi (tiene %d caracteres). En Dropi → Mis Integraciones usa el botón «Copiar» y pégalo aquí." % len(tk))
            db.set_setting(K_TOKEN, tk)
        _DISP_CACHE["ts"] = 0.0
        return {"ok": True}

    @r.post("/api/dropship/probar-dropi")
    def ds_probar(user: dict = Depends(admin)):
        token = db.get_setting(K_TOKEN, "")
        if not token:
            return {"ok": False, "error": "Primero guarda el token de Dropi."}
        p = next((x for x in get_productos() if x.get("dropi_id")), None)
        if not p:
            return {"ok": False, "error": "Ningún producto tiene ID de Dropi."}
        res = dropi_fetch(p["dropi_id"], token, get_cfg().get("dropi_base"), debug=True)
        res["sku"] = p["sku"]
        res["token_info"] = token_info(token)
        return res

    tiq.register(r, current_user, admin)
    import dropship_fala as fala
    fala.register(r, current_user, admin)

    threading.Thread(target=_loop, daemon=True).start()
    return r
