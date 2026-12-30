"""
BOUN Web — backend FastAPI.
Reutiliza la misma lógica de la app de escritorio (database.py, ml_scraper,
ml_fees, scoring) y los mismos datos en Supabase. Expone una API REST y
sirve el frontend carbón.
"""
import os
import io
import time
import json
import base64
import threading
import secrets
from datetime import datetime, timezone, timedelta
import hmac as _hmac
import hashlib as _hashlib
from fastapi import FastAPI, HTTPException, Depends, Header, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (FileResponse, JSONResponse, Response,
                               RedirectResponse, HTMLResponse, StreamingResponse)
from pydantic import BaseModel
from typing import Optional, List

import database as db
import dropship
import devoluciones

app = FastAPI(title="BOUN Análisis ML")

# ── Sesiones simples en memoria (token → user) ───────────────────────────────
_SESSIONS = {}


def _current_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "No autenticado")
    tok = authorization.split(" ", 1)[1]
    u = _SESSIONS.get(tok)
    if not u:
        raise HTTPException(401, "Sesión expirada")
    return u


def _admin(user: dict = Depends(_current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(403, "Solo administradores")
    return user


# ── Auth ─────────────────────────────────────────────────────────────────────

class LoginIn(BaseModel):
    username: str
    password: str


class PwChangeIn(BaseModel):
    new_password: str


@app.get("/api/health")
def health():
    return {"ok": True, "users": db.users_count()}


@app.post("/api/login")
def login(data: LoginIn):
    r = db.verify_login(data.username, data.password)
    if not r.get("ok"):
        raise HTTPException(401, r.get("error", "Credenciales incorrectas"))
    tok = secrets.token_urlsafe(32)
    _SESSIONS[tok] = r["user"]
    return {"token": tok, "user": r["user"]}


@app.get("/api/admin-login")
def admin_login(k: str = ""):
    """Auto-login SOLO del administrador mediante un token secreto
    (ADMIN_AUTOLOGIN_TOKEN). Permite al creador entrar sin contraseña con un
    link marcado como favorito. Los demás usuarios siguen con login normal."""
    token = os.environ.get("ADMIN_AUTOLOGIN_TOKEN", "")
    if not token or k != token:
        raise HTTPException(401, "No autorizado")
    admins = [u for u in (db.list_users() or []) if u.get("role") == "admin"]
    if not admins:
        raise HTTPException(500, "Sin administrador")
    user = {"username": admins[0]["username"], "role": "admin",
            "must_change": False}
    tok = secrets.token_urlsafe(32)
    _SESSIONS[tok] = user
    return {"token": tok, "user": user}


@app.post("/api/logout")
def logout(user: dict = Depends(_current_user),
           authorization: str = Header(None)):
    _SESSIONS.pop(authorization.split(" ", 1)[1], None)
    return {"ok": True}


@app.post("/api/change-password")
def change_password(data: PwChangeIn, user: dict = Depends(_current_user)):
    if len(data.new_password) < 6:
        raise HTTPException(400, "Mínimo 6 caracteres")
    r = db.set_password(user["username"], data.new_password, must_change=False)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "No se pudo actualizar"))
    return {"ok": True}


# ── Colaboradores (admin) ────────────────────────────────────────────────────

class UserIn(BaseModel):
    username: str
    password: str


@app.get("/api/users")
def list_users(user: dict = Depends(_admin)):
    return db.list_users()


@app.post("/api/users")
def create_user(data: UserIn, user: dict = Depends(_admin)):
    r = db.create_user(data.username, data.password, role="colaborador",
                       must_change=True)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "No se pudo crear"))
    return {"ok": True}


@app.delete("/api/users/{username}")
def delete_user(username: str, user: dict = Depends(_admin)):
    return {"ok": db.delete_user(username)}


class ActiveIn(BaseModel):
    active: bool


@app.patch("/api/users/{username}/active")
def set_active(username: str, data: ActiveIn, user: dict = Depends(_admin)):
    return {"ok": db.set_user_active(username, data.active)}


class ResetIn(BaseModel):
    new_password: str


@app.post("/api/users/{username}/reset")
def reset_pw(username: str, data: ResetIn, user: dict = Depends(_admin)):
    r = db.set_password(username, data.new_password, must_change=True)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "No se pudo"))
    return {"ok": True}


class RoleIn(BaseModel):
    role: str     # 'admin' | 'colaborador'


@app.patch("/api/users/{username}/role")
def set_role(username: str, data: RoleIn, user: dict = Depends(_admin)):
    """Promueve a admin o devuelve a colaborador. Un admin tiene acceso total
    (incluye crear/editar combos). Guarda: nunca dejar la cuenta sin ningún
    administrador activo."""
    uname = (username or "").strip().lower()
    new_role = "admin" if (data.role or "").strip().lower() == "admin" else "colaborador"

    if new_role != "admin":
        # Democión: no permitir quedarse sin admins.
        n = db.count_admins()
        if n == -1:
            raise HTTPException(503, "Sin conexión. Intenta de nuevo.")
        target = next((u for u in (db.list_users() or [])
                       if u.get("username") == uname), None)
        target_is_active_admin = bool(target and target.get("role") == "admin"
                                      and target.get("active", True))
        if target_is_active_admin and n <= 1:
            raise HTTPException(400, "No puedes quitar el último administrador.")

    if not db.set_user_role(uname, new_role):
        raise HTTPException(400, "No se pudo cambiar el rol.")

    # Si el usuario tiene sesiones abiertas, refleja el rol al instante.
    for s in _SESSIONS.values():
        if s.get("username") == uname:
            s["role"] = new_role
    return {"ok": True, "username": uname, "role": new_role}


# ── Inventario ───────────────────────────────────────────────────────────────

@app.get("/api/inventory")
def inventory(user: dict = Depends(_current_user)):
    prods = db.inv_list_products()
    # Vendidos 60d MULTICANAL: al sold60 de ML (por link) se le suman las ventas
    # de Falabella y Shopify (que ML no incluye). Cacheado y no bloqueante.
    try:
        mc = _mc60_map()
        if mc:
            for p in prods:
                extra = mc.get(_mc60_norm(p.get("code")), 0)
                if extra:
                    p["sold60_total"] = int(p.get("sold60_total") or 0) + int(extra)
    except Exception:
        pass
    return prods


class InvProductIn(BaseModel):
    code: str
    name: str
    cost_product: float = 0
    cost_shipping: float = 0


@app.post("/api/inventory")
def inv_create(data: InvProductIn, user: dict = Depends(_current_user)):
    r = db.inv_create_product(data.code, data.name,
                              created_by=user.get("username", ""),
                              cost_product=data.cost_product,
                              cost_shipping=data.cost_shipping)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "No se pudo crear"))
    return r


class InvUpdateIn(BaseModel):
    code: Optional[str] = None
    name: Optional[str] = None
    cost_product: Optional[float] = None
    cost_shipping: Optional[float] = None
    qty_bogota: Optional[float] = None
    qty_yopal: Optional[float] = None
    qty_transit: Optional[float] = None
    qty_flex_med: Optional[float] = None  # bodega Flex Medellín (envíos Flex ML)
    owner: Optional[str] = None       # 'BOUN' | 'MARIA_JOSE'
    mj_qty: Optional[float] = None     # unidades de María José (0/None = todas)
    mj_anchor: Optional[str] = None    # 'YYYY-MM-DD' desde cuándo cuentan sus ventas
    mj_consumed: Optional[float] = None  # unidades ya vendidas de ella (lo pone el sync)


@app.patch("/api/inventory/{pid}")
def inv_update(pid: int, data: InvUpdateIn,
               user: dict = Depends(_current_user)):
    fields = {k: v for k, v in data.dict().items() if v is not None}
    if not fields:
        raise HTTPException(400, "Nada que actualizar")
    # Solo el administrador puede editar el SKU/código del producto.
    if "code" in fields and user.get("role") != "admin":
        raise HTTPException(403, "Solo el administrador puede editar el SKU.")
    # Las bodegas (Bogotá/Yopal/Flex Medellín) solo las edita el admin
    # directamente; los demás usuarios cargan stock con "Ingreso de mercancía".
    if user.get("role") != "admin" and ("qty_bogota" in fields or
                                        "qty_yopal" in fields or
                                        "qty_flex_med" in fields):
        raise HTTPException(403, "Solo el administrador puede editar las "
                                 "bodegas. Usa el botón «Ingreso de mercancía».")
    ok = db.inv_update_product(pid, fields)
    # Si se cambió el dueño (marcar/desmarcar como de María José), limpiar sus
    # ventas en la liquidación: al DESMARCAR desaparece de la sección; al
    # RE-MARCAR se parte de cero y el sync la repuebla desde la nueva fecha.
    # Cambio manual de dueño o de fecha de inicio → los tramos se reinician
    # (el cupo vuelve a ser uno solo desde la fecha elegida a mano).
    if ok and ("owner" in fields or "mj_anchor" in fields):
        try:
            _tr = _mj_tramos_get()
            if str(pid) in _tr:
                _tr.pop(str(pid), None)
                _mj_tramos_set(_tr)
        except Exception:
            pass
        _MJ_CACHE["ts"] = 0
    if ok and "owner" in fields:
        try:
            db._sb_delete("mj_ventas", "product_id=eq.%d" % pid)
        except Exception:
            pass
        if fields.get("owner") == "BOUN":
            try:
                db._sb_patch("inventory_products", "id=eq.%d" % pid,
                             {"mj_consumed": 0})
            except Exception:
                pass
        _MJ_CACHE["ts"] = 0     # fuerza re-sync en la próxima carga de la sección
    return {"ok": ok}


class IngresoIn(BaseModel):
    bodega: str                       # "bogota" | "yopal" | "flex_med"
    cantidad: float                   # > 0 (unidades que LLEGARON)
    nota: Optional[str] = ""


# Bodega válida → columna de stock. Flex Medellín es un contador propio
# (envíos Flex ML), aparte del motor de despacho Bogotá/Yopal.
_INGRESO_COL = {"bogota": "qty_bogota", "yopal": "qty_yopal",
                "flex_med": "qty_flex_med"}


@app.post("/api/inventory/{pid}/ingreso")
def inv_ingreso(pid: int, data: IngresoIn, user: dict = Depends(_current_user)):
    """Ingreso de mercancía: SUMA unidades a una bodega (Bogotá, Yopal o Flex
    Medellín) sobre el valor ACTUAL del sistema; nunca reemplaza el total. Así
    no se borran los descuentos que el motor ya aplicó por ventas. Deja registro
    en movimiento_stock con delta positivo. Los combos no aplican (su stock se
    deriva de los componentes)."""
    bod = (data.bodega or "").strip().lower()
    if bod not in _INGRESO_COL:
        raise HTTPException(400, "bodega debe ser 'bogota', 'yopal' o 'flex_med'")
    cant = int(data.cantidad or 0)
    if cant <= 0:
        raise HTTPException(400, "La cantidad debe ser mayor a 0")
    rows = db._sb_get("inventory_products?id=eq.%d&select=id,code,name,"
                      "qty_bogota,qty_yopal,qty_flex_med" % pid) or []
    if not rows:
        raise HTTPException(404, "Producto no encontrado")
    p = rows[0]
    codigo = p.get("code")
    if _combo_components(codigo):
        raise HTTPException(400, "Es un combo: su stock se calcula desde los "
                                 "componentes. Ingresa la mercancía en ellos.")
    col = _INGRESO_COL[bod]
    actual = int(p.get(col) or 0)
    nuevo = actual + cant
    db._sb_patch("inventory_products", "id=eq.%d" % pid, {col: nuevo})
    nota = (data.nota or "").strip()
    db._sb_post("movimiento_stock", {
        "codigo_boun": codigo, "delta": cant,
        "motivo": "ingreso_%s%s" % (bod, (" (" + nota + ")") if nota else ""),
        "canal": "manual", "order_id": ""})
    return {"ok": True, "bodega": bod, "anterior": actual,
            "ingresado": cant, "nuevo": nuevo, "code": codigo}


@app.delete("/api/inventory/{pid}")
def inv_delete(pid: int, user: dict = Depends(_admin)):
    return {"ok": db.inv_delete_product(pid)}


class AssignIn(BaseModel):
    items: list        # [[ext_id,title,thumb,sold,qty,logistic,price,net,
                       #   margin,roas,acos,sold60,inv_id,upid,channel], …]
    channels: list = None   # canales que el diálogo administra (reemplazo
                            # selectivo). None = deducir de los items.


@app.post("/api/inventory/{pid}/links")
def inv_assign(pid: int, data: AssignIn, user: dict = Depends(_current_user)):
    return {"ok": db.inv_set_links(pid, data.items, data.channels)}


# ── Excel: descargar / subir inventario ──────────────────────────────────────
# Columnas EDITABLES (las que el import lee, mapeadas por encabezado).
_XLS_EDIT = [
    ("Código", "code"),               # llave — NO se modifica, solo empareja
    ("Producto", "name"),
    ("Costo producto", "cost_product"),
    ("Costo envío", "cost_shipping"),
    ("Bodega Bogotá", "qty_bogota"),
    ("Bodega Yopal", "qty_yopal"),
    ("Bodega Flex Medellín", "qty_flex_med"),
    ("En tránsito", "qty_transit"),
]
# Columnas de SOLO LECTURA (referencia; el import las ignora).
_XLS_READONLY = ["ML Full", "Inventario total", "Vendidas 60d",
                 "Publicaciones asignadas"]

_CH_LABEL = {"mercadolibre": "ML", "mercadolibre_kat": "ML KAT",
             "falabella": "Falabella",
             "shopify_boun": "Shopify BOUN", "shopify_kat": "Shopify KAT"}


def _xls_num(v):
    """Convierte una celda (número o texto '1.234' / '$ 1.234,5') a float.
    Formato colombiano: '.' = miles, ',' = decimales."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    import re as _re
    s = str(v).strip().replace("$", "").replace(" ", "")
    if not s:
        return None
    if "," in s:
        # la coma es el decimal; los puntos son miles
        s = s.replace(".", "").replace(",", ".")
    elif _re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):
        # patrón de agrupación de miles con puntos (1.234 / 1.234.567) → entero
        s = s.replace(".", "")
    # en otros casos el '.' se interpreta como decimal (p.ej. '1.5')
    try:
        return float(s)
    except ValueError:
        return None


def _links_summary(p):
    """Texto legible de las publicaciones asignadas de un producto."""
    parts = []
    for l in p.get("links", []):
        ch = _CH_LABEL.get(l.get("channel") or "mercadolibre", l.get("channel"))
        ext = l.get("ml_item_id") or ""
        title = (l.get("ml_title") or "").strip()
        qty = int(float(l.get("ml_qty") or 0))
        sg = l.get("share_group")
        tag = (" •%s" % sg) if sg else ""
        parts.append("[%s] %s — %s (%du)%s" % (ch, ext, title, qty, tag))
    return "\n".join(parts)


@app.get("/api/inventory/export.xlsx")
def inv_export_xlsx(k: str = "", authorization: Optional[str] = Header(None)):
    """Descarga el inventario completo como Excel (.xlsx). Hoja 'Inventario'
    (una fila por producto, con costos/bodegas editables y un resumen de las
    publicaciones asignadas) + hoja 'Publicaciones' (una fila por publicación
    vinculada, para referencia). El archivo es el mismo formato que acepta el
    import: editar y volver a subir."""
    # Auth: header Bearer normal o ?k=<token> (para descarga directa por link).
    _current_user(authorization if authorization else (("Bearer " + k) if k else None))
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
    except Exception:
        raise HTTPException(500, "Falta la librería openpyxl en el servidor.")

    prods = db.inv_list_products()
    wb = Workbook()
    ws = wb.active
    ws.title = "Inventario"

    headers = [h for h, _ in _XLS_EDIT] + _XLS_READONLY
    ws.append(headers)
    hdr_fill = PatternFill("solid", fgColor="252427")
    ro_fill = PatternFill("solid", fgColor="3A3A3D")
    bold_w = Font(bold=True, color="F2ECE0")
    n_edit = len(_XLS_EDIT)
    for ci, _h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=ci)
        c.font = bold_w
        c.fill = hdr_fill if ci <= n_edit else ro_fill
        c.alignment = Alignment(vertical="center")

    for p in prods:
        u = (int(p.get("qty_bogota") or 0) + int(p.get("qty_yopal") or 0)
             + int(p.get("qty_full") or 0) + int(p.get("qty_transit") or 0)
             + int(p.get("qty_flex_med") or 0))
        ws.append([
            p.get("code", ""), p.get("name", ""),
            float(p.get("cost_product") or 0), float(p.get("cost_shipping") or 0),
            int(p.get("qty_bogota") or 0), int(p.get("qty_yopal") or 0),
            int(p.get("qty_flex_med") or 0),
            int(p.get("qty_transit") or 0),
            int(p.get("qty_full") or 0), u,
            int(p.get("sold60_total") or 0), _links_summary(p),
        ])

    widths = [18, 40, 14, 12, 14, 13, 16, 11, 9, 14, 12, 60]
    from openpyxl.utils import get_column_letter
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # Hoja de detalle de publicaciones
    ws2 = wb.create_sheet("Publicaciones")
    ws2.append(["Código producto", "Producto", "Canal", "ID publicación",
                "Título", "Stock", "Logística", "Comparte stock"])
    for ci in range(1, 9):
        ws2.cell(row=1, column=ci).font = bold_w
        ws2.cell(row=1, column=ci).fill = hdr_fill
    for p in prods:
        for l in p.get("links", []):
            ws2.append([
                p.get("code", ""), p.get("name", ""),
                _CH_LABEL.get(l.get("channel") or "mercadolibre",
                              l.get("channel")),
                l.get("ml_item_id") or "", (l.get("ml_title") or ""),
                int(float(l.get("ml_qty") or 0)), l.get("ml_logistic") or "",
                l.get("share_group") or "",
            ])
    for col, w in zip("ABCDEFGH", [18, 36, 13, 18, 46, 9, 14, 14]):
        ws2.column_dimensions[col].width = w
    ws2.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = "BOUN_inventario_%s.xlsx" % datetime.now().strftime("%Y-%m-%d")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument."
                   "spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="%s"' % fname})


@app.post("/api/inventory/import")
async def inv_import_xlsx(request: Request,
                          user: dict = Depends(_admin)):
    """Sube un Excel (el mismo que entrega export.xlsx) y actualiza los
    productos existentes emparejando por la columna 'Código'. Solo modifica
    campos editables: Producto, Costo producto, Costo envío, Bodega Bogotá,
    Bodega Yopal, En tránsito. NO crea ni borra productos, NO toca las
    publicaciones asignadas (esas se editan con «Asignar publicaciones»).
    Los combos no actualizan bodegas (su stock se deriva de los componentes).
    Solo administrador."""
    try:
        from openpyxl import load_workbook
    except Exception:
        raise HTTPException(500, "Falta la librería openpyxl en el servidor.")
    raw = await request.body()
    if not raw:
        raise HTTPException(400, "Archivo vacío.")
    try:
        wb = load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
    except Exception as e:
        raise HTTPException(400, "No se pudo leer el Excel: %s" % e)
    ws = wb["Inventario"] if "Inventario" in wb.sheetnames else wb.worksheets[0]

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        raise HTTPException(400, "La hoja está vacía.")
    header = [str(h).strip() if h is not None else "" for h in rows[0]]
    col_idx = {h: i for i, h in enumerate(header)}
    if "Código" not in col_idx:
        raise HTTPException(400, "El Excel no tiene la columna 'Código'. "
                                 "Usa el archivo descargado con «Excel».")

    # Mapa code → producto (para id + saber si es combo y valores actuales).
    prods = {str(p.get("code", "")).strip(): p for p in db.inv_list_products()}

    numeric = {"cost_product", "cost_shipping", "qty_bogota", "qty_yopal",
               "qty_transit", "qty_flex_med"}
    qty_fields = {"qty_bogota", "qty_yopal", "qty_transit", "qty_flex_med"}
    updated, unchanged, not_found, errors = [], [], [], []

    for r in rows[1:]:
        code = r[col_idx["Código"]] if col_idx["Código"] < len(r) else None
        code = ("" if code is None else str(code)).strip()
        if not code or code.upper().startswith("TOTAL"):
            continue
        p = prods.get(code)
        if not p:
            not_found.append(code)
            continue
        is_combo = bool(_combo_components(code))
        fields = {}
        for hdr, key in _XLS_EDIT:
            if key == "code" or hdr not in col_idx:
                continue
            idx = col_idx[hdr]
            if idx >= len(r):
                continue
            val = r[idx]
            if key in numeric:
                nv = _xls_num(val)
                if nv is None:
                    continue
                if is_combo and key in qty_fields:
                    continue  # combo: stock derivado, no tocar bodegas
                nv = round(nv, 2) if key.startswith("cost") else int(nv)
                cur = p.get(key)
                cur = (round(float(cur or 0), 2) if key.startswith("cost")
                       else int(float(cur or 0)))
                if nv != cur:
                    fields[key] = nv
            else:  # name
                sv = ("" if val is None else str(val)).strip()
                if sv and sv != (p.get("name") or "").strip():
                    fields[key] = sv
        if not fields:
            unchanged.append(code)
            continue
        try:
            db.inv_update_product(p["id"], fields)
            updated.append({"code": code, "changes": fields})
        except Exception as e:
            errors.append({"code": code, "error": str(e)})

    return {"ok": True, "updated": updated, "n_updated": len(updated),
            "unchanged": len(unchanged), "not_found": not_found,
            "errors": errors}


def _fetch_channel_items() -> tuple:
    """Recoge las publicaciones VIVAS de los 4 canales (MercadoLibre, Falabella,
    Shopify BOUN y Shopify KAT) en un formato común. Devuelve (items, ch_status).

    Cada item trae `channel`, `item_id`, `sku`, `title`, `thumbnail`,
    `inventory`, `price`, etc. `ch_status` informa por canal si su catálogo cargó
    (para que quien consuma no borre vínculos de un canal que no respondió).
    Lo usan tanto /api/inventory/items (asignación) como la sección Mapeo."""
    items = []
    ch_status = {}

    # ── MercadoLibre ──
    try:
        from ml_scraper import get_my_items_basic
        r = get_my_items_basic()
        if r.get("ok"):
            for it in r["items"]:
                it["channel"] = "mercadolibre"
                items.append(it)
            ch_status["mercadolibre"] = {"ok": True, "n": len(r["items"]),
                                         "faltantes": r.get("faltantes") or []}
        else:
            ch_status["mercadolibre"] = {"ok": False, "error": r.get("error")}
    except Exception as e:
        ch_status["mercadolibre"] = {"ok": False, "error": str(e)[:160]}

    # ── MercadoLibre KAT (segunda cuenta) ──
    # Este canal NO se salta en silencio. Antes, cualquier fallo de token dejaba
    # a KAT fuera del escaneo etiquetada como "no conectada", confundiendo dos
    # cosas muy distintas. Ahora se separan:
    #   · nunca autorizada   → ausencia esperada (no es falla)
    #   · autorizada + falla → ERROR REAL con el motivo, para que la auditoría lo
    #     marque como canal caído y Cerebro lo avise.
    # ml_scraper ya intenta refrescar y reintentar antes de rendirse.
    try:
        from ml_scraper import (get_my_items_basic as _gmi_kat,
                                kat_is_authorized as _kat_autorizada,
                                get_kat_auth_error as _kat_error)
        if not _kat_autorizada():
            ch_status["mercadolibre_kat"] = {"ok": False,
                                             "error": "kat_no_conectada",
                                             "nunca_conectada": True}
        else:
            rk = _gmi_kat(acct="kat")
            if rk.get("ok"):
                for it in rk["items"]:
                    it["channel"] = "mercadolibre_kat"
                    items.append(it)
                ch_status["mercadolibre_kat"] = {"ok": True, "n": len(rk["items"]),
                                                 "faltantes": rk.get("faltantes") or []}
            else:
                _kerr = rk.get("error") or _kat_error() or "fallo desconocido"
                ch_status["mercadolibre_kat"] = {
                    "ok": False, "error": _kerr,
                    "requiere_reconexion": bool(_kat_error())}
    except Exception as e:
        ch_status["mercadolibre_kat"] = {"ok": False, "error": str(e)[:160]}

    # ── Falabella (SellerSku = código BOUN) ──
    try:
        import falabella as fb
        prods = fb.get_products_list()
        n = 0
        for x in prods or []:
            st = (x.get("Status") or "").lower()
            if st and st in ("deleted", "inactive"):
                continue
            sku = x.get("SellerSku") or ""
            if not sku:
                continue
            items.append({
                "channel": "falabella", "item_id": sku, "sku": sku,
                "title": x.get("Name") or sku,
                "thumbnail": x.get("Image") or "",
                "inventory": int(float(x.get("Quantity") or 0)),
                "price": float(x.get("Price") or 0),
                "sold_total": 0, "logistic_type": "",
                "net_unit": 0, "margin_pct": 0, "ad_roas": 0,
                "ad_acos": 0, "sold_60d": 0, "inventory_id": "", "upid": "",
            })
            n += 1
        ch_status["falabella"] = {"ok": True, "n": n}
    except Exception as e:
        ch_status["falabella"] = {"ok": False, "error": str(e)[:160]}

    # ── Shopify BOUN + KAT (SKU = código BOUN) ──
    for ckey, shop in _SHOPIFY_SHOPS.items():
        try:
            vs = _shopify_products_list(shop)
            for v in vs:
                items.append({
                    "channel": ckey, "item_id": v["item_id"],
                    "sku": v.get("sku") or "", "title": v.get("title") or "",
                    "thumbnail": v.get("thumbnail") or "",
                    "inventory": int(v.get("inventory") or 0),
                    "price": float(v.get("price") or 0),
                    "sold_total": 0, "logistic_type": "", "net_unit": 0,
                    "margin_pct": 0, "ad_roas": 0, "ad_acos": 0,
                    "sold_60d": 0, "inventory_id": "", "upid": "",
                })
            ch_status[ckey] = {"ok": True, "n": len(vs)}
        except Exception as e:
            ch_status[ckey] = {"ok": False, "error": str(e)[:160]}

    return items, ch_status


@app.get("/api/inventory/items")
def inventory_items(user: dict = Depends(_current_user)):
    """Publicaciones de los 4 canales para asignar al inventario + vínculos.

    Cada item trae un campo `channel`. `channels` informa, por canal, si su
    catálogo cargó bien (para que el front conserve los canales que no
    respondieron y no borre sus vínculos al guardar)."""
    items, ch_status = _fetch_channel_items()
    links = db.inv_get_links()
    any_ok = any(v.get("ok") for v in ch_status.values())
    return {"ok": any_ok, "items": items, "links": links,
            "channels": ch_status}


# ── Mis Productos ────────────────────────────────────────────────────────────

# ── Caché en servidor de Mis Productos (refresco cada 20 min) ────────────────
_MP_CACHE = {}        # days -> {"ts": epoch, "data": result}
_MP_LOCK = threading.Lock()
_MP_TTL = 20 * 60     # 20 minutos


def _fetch_my_products(days):
    from ml_scraper import get_my_products
    r = get_my_products(days=days)
    if r.get("ok"):
        try:
            inv = db.inv_links_map()
            for pr in r.get("products", []):
                pr["inv_code"] = inv.get(pr.get("item_id"), "")
        except Exception:
            pass
        # refrescar también el stock/inventory_id de los vínculos del
        # inventario (igual que el refresco de la app de escritorio)
        try:
            sm = {pr.get("item_id"): (
                pr.get("inventory", 0) or 0, pr.get("logistic_type", "") or "",
                pr.get("sold_total", 0) or 0, pr.get("price", 0) or 0,
                pr.get("net_unit", 0) or 0, pr.get("margin_pct", 0) or 0,
                pr.get("ad_roas", 0) or 0, pr.get("ad_acos", 0) or 0,
                pr.get("sold_60d", 0) or 0, pr.get("inventory_id", "") or "",
                pr.get("upid", "") or "")
                for pr in r.get("products", []) if pr.get("item_id")}
            db.inv_refresh_link_stock(sm)
        except Exception:
            pass
    return r


@app.get("/api/my-products")
def my_products(days: int = 60, force: bool = False,
                user: dict = Depends(_current_user)):
    now = time.time()
    c = _MP_CACHE.get(days)
    if c and not force and (now - c["ts"]) < _MP_TTL:
        out = dict(c["data"])
        out["cache_age_min"] = int((now - c["ts"]) / 60)
        return out
    # refrescar (con lock para no duplicar trabajo en peticiones simultáneas)
    with _MP_LOCK:
        c = _MP_CACHE.get(days)
        if c and not force and (time.time() - c["ts"]) < _MP_TTL:
            out = dict(c["data"]); out["cache_age_min"] = int((time.time()-c["ts"])/60); return out
        r = _fetch_my_products(days)
        if r.get("ok"):
            _MP_CACHE[days] = {"ts": time.time(), "data": r}
        out = dict(r); out["cache_age_min"] = 0
        return out


def _mp_background_refresh():
    """Refresca el periodo de 60 días cada 20 min, en segundo plano,
    para que la página abra al instante con datos recientes."""
    while True:
        # precalentar primero el mapa de ventas de 7 días (lo usa el export)
        try:
            _sold7_map(force=True)
        except Exception:
            pass
        try:
            r = _fetch_my_products(60)
            if r.get("ok"):
                _MP_CACHE[60] = {"ts": time.time(), "data": r}
        except Exception:
            pass
        time.sleep(_MP_TTL)


@app.on_event("startup")
def _start_bg():
    t = threading.Thread(target=_mp_background_refresh, daemon=True)
    t.start()


@app.get("/api/product-trends")
def product_trends(item_id: str = "", title: str = "", days: int = 60,
                   user: dict = Depends(_current_user)):
    """Google Trends + visitas ML de UNA publicación (panel desplegable)."""
    out = {"trends": [], "visits": {}}
    try:
        from ml_scraper import trends_for_name, get_item_visits
        out["trends"] = trends_for_name(title) or []
    except Exception:
        pass
    try:
        from ml_scraper import get_item_visits
        out["visits"] = get_item_visits(item_id, days) or {}
    except Exception:
        pass
    return out


# ── Productos para comprar (catálogo guardado) ───────────────────────────────

@app.get("/api/products")
def products(user: dict = Depends(_current_user)):
    return db.get_all_products("viability_score DESC")


@app.get("/api/products/{pid}")
def product_get(pid: int, user: dict = Depends(_current_user)):
    p = db.get_product(pid)
    if not p:
        raise HTTPException(404, "No encontrado")
    return p


class ProductPatchIn(BaseModel):
    purchase_price: Optional[float] = None
    sale_price: Optional[float] = None
    shipping_cost: Optional[float] = None
    ml_commission_total: Optional[float] = None
    total_costs: Optional[float] = None
    net_profit: Optional[float] = None
    profit_margin_pct: Optional[float] = None
    viability_score: Optional[float] = None


@app.patch("/api/products/{pid}")
def product_patch(pid: int, data: ProductPatchIn,
                  user: dict = Depends(_current_user)):
    fields = {k: v for k, v in data.dict().items() if v is not None}
    if not fields:
        raise HTTPException(400, "Nada que actualizar")
    db.update_product(pid, fields)
    return {"ok": True}


@app.delete("/api/products/{pid}")
def product_delete(pid: int, user: dict = Depends(_admin)):
    db.delete_product(pid)
    return {"ok": True}


# ── Agregar producto (analizar link ML) ─────────────────────────────────────

class AnalyzeIn(BaseModel):
    url: str
    cost: float = 0


@app.post("/api/analyze")
def analyze(data: AnalyzeIn, user: dict = Depends(_current_user)):
    from ml_scraper import analyze_ml_url
    r = analyze_ml_url(data.url, data.cost)
    if not r.get("ok"):
        raise HTTPException(400, r.get("error", "No se pudo analizar"))
    return r


class RecalcIn(BaseModel):
    sale_price: float
    cost: float
    category: str = "Otro / General"
    commission_rate: float = 0
    advertising_pct: float = 0
    competitor_count: int = 0
    search_level: int = 0


@app.post("/api/recalc")
def recalc(data: RecalcIn, user: dict = Depends(_current_user)):
    from ml_fees import calculate_fees
    from scoring import calculate_score
    from ml_scraper import _ml_shipping_cost
    ship = _ml_shipping_cost(data.sale_price)
    fees = calculate_fees(
        sale_price=data.sale_price, purchase_price=data.cost,
        category=data.category, listing_type="Clásica",
        shipping_cost=ship, advertising_pct=(data.advertising_pct or 0) / 100.0,
        commission_rate=(data.commission_rate or None))
    lvl = data.search_level or 0
    score = calculate_score(
        profit_margin_pct=fees["profit_margin_pct"],
        monthly_sales=int(lvl * 5), competitor_count=data.competitor_count,
        search_volume=int(lvl * 50), avg_rating=4.0)
    return {"fees": fees, "shipping": ship, "score": score}


class SaveProductIn(BaseModel):
    name: str
    category: str = "Otro / General"
    purchase_price: float = 0
    sale_price: float = 0
    ml_competitor_count: int = 0
    ml_category_commission: float = 0
    ml_monthly_sales: int = 0
    ml_search_volume: int = 0
    shipping_cost: float = 0
    advertising_pct: float = 0
    ml_commission_total: float = 0
    total_costs: float = 0
    viability_score: float = 0
    profit_margin_pct: float = 0
    net_profit: float = 0
    permalink: str = ""
    image_url: str = ""


@app.post("/api/products")
def product_create(data: SaveProductIn, user: dict = Depends(_current_user)):
    d = data.dict()
    d["pdf_filename"] = d.pop("permalink", "") or ""
    d["image_path"] = d.pop("image_url", "") or ""
    d["created_by"] = user.get("username", "")
    pid = db.insert_product(d)
    return {"ok": True, "id": pid}


# ── Configuración / estado ML ────────────────────────────────────────────────

@app.get("/api/ml-status")
def ml_status(user: dict = Depends(_current_user)):
    try:
        from ml_scraper import is_connected, get_connected_username
        return {"connected": is_connected(),
                "username": get_connected_username()}
    except Exception:
        return {"connected": False, "username": ""}


# Información de la empresa + credenciales (admin)
@app.get("/api/settings")
def get_settings(user: dict = Depends(_current_user)):
    g = db.get_setting
    return {
        "company_name": g("company_name", "BOUN"),
        "company_nit": g("company_nit", ""),
        "default_user": g("default_user", "Admin"),
        "currency": g("currency", "COP"),
        "ml_app_id": g("ml_app_id", ""),
        "ml_redirect_uri": g("ml_redirect_uri", "https://boun.com.co/oauth"),
        "has_secret": bool(g("ml_client_secret", "")),
    }


class SettingsIn(BaseModel):
    company_name: Optional[str] = None
    company_nit: Optional[str] = None
    default_user: Optional[str] = None
    currency: Optional[str] = None


@app.post("/api/settings")
def save_settings(data: SettingsIn, user: dict = Depends(_admin)):
    for k, v in data.dict().items():
        if v is not None:
            db.set_setting(k, str(v))
    return {"ok": True}


class CredsIn(BaseModel):
    ml_app_id: str = ""
    ml_client_secret: str = ""
    ml_redirect_uri: str = ""


@app.post("/api/ml/credentials")
def ml_creds(data: CredsIn, user: dict = Depends(_admin)):
    if data.ml_app_id:
        db.set_setting("ml_app_id", data.ml_app_id.strip())
    if data.ml_client_secret:
        db.set_setting("ml_client_secret", data.ml_client_secret.strip())
    if data.ml_redirect_uri:
        db.set_setting("ml_redirect_uri", data.ml_redirect_uri.strip())
    return {"ok": True}


@app.get("/api/ml/auth-url")
def ml_auth_url(user: dict = Depends(_admin)):
    import urllib.parse
    from ml_scraper import ML_AUTH_URL, OAUTH_REDIRECT_URI
    app_id = db.get_setting("ml_app_id", "").strip()
    secret = db.get_setting("ml_client_secret", "").strip()
    if not app_id or not secret:
        raise HTTPException(400, "Configura primero el APP ID y Client Secret.")
    redirect = db.get_setting("ml_redirect_uri", OAUTH_REDIRECT_URI).strip() or OAUTH_REDIRECT_URI
    url = (ML_AUTH_URL + "?response_type=code&client_id="
           + urllib.parse.quote(app_id) + "&redirect_uri="
           + urllib.parse.quote(redirect))
    return {"url": url}


class ExchangeIn(BaseModel):
    code: str
    account: Optional[str] = ""   # "" | "boun" = cuenta principal · "kat" = 2ª cuenta ML


@app.post("/api/ml/exchange")
def ml_exchange(data: ExchangeIn, user: dict = Depends(_admin)):
    import time as _t
    from ml_scraper import (_extract_code, _get_session, get_ml_username,
                            ML_API, OAUTH_REDIRECT_URI)
    app_id = db.get_setting("ml_app_id", "").strip()
    secret = db.get_setting("ml_client_secret", "").strip()
    redirect = db.get_setting("ml_redirect_uri", OAUTH_REDIRECT_URI).strip() or OAUTH_REDIRECT_URI
    code = _extract_code(data.code)
    if not code:
        raise HTTPException(400, "Código inválido. Copia solo el código de la URL.")
    try:
        sx = _get_session()
        r = sx.post(ML_API + "/oauth/token", data={
            "grant_type": "authorization_code", "client_id": app_id,
            "client_secret": secret, "code": code, "redirect_uri": redirect},
            headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=15)
    except Exception as e:
        raise HTTPException(400, "Error de red: %s" % e)
    if r.status_code != 200:
        raise HTTPException(400, "Error al obtener token: %s" % r.text[:200])
    td = r.json()
    uname = get_ml_username(td.get("access_token", ""), str(td.get("user_id", "")))
    if (data.account or "").strip().lower() == "kat":
        # Segunda cuenta ML (KAT): tokens paralelos, NO tocan los de BOUN.
        db.set_setting("ml_kat_access_token", td.get("access_token", ""))
        db.set_setting("ml_kat_refresh_token", td.get("refresh_token", ""))
        db.set_setting("ml_kat_token_ts", str(_t.time()))
        db.set_setting("ml_kat_user_id", str(td.get("user_id", "")))
        db.set_setting("ml_kat_username", uname)
        return {"ok": True, "account": "kat", "username": uname}
    db.set_setting("ml_access_token", td.get("access_token", ""))
    db.set_setting("ml_refresh_token", td.get("refresh_token", ""))
    db.set_setting("ml_token_ts", str(_t.time()))
    db.set_setting("ml_user_id", str(td.get("user_id", "")))
    db.set_setting("ml_username", uname)
    return {"ok": True, "username": uname}


@app.post("/api/ml/disconnect")
def ml_disconnect(user: dict = Depends(_admin), account: str = ""):
    keys = (("ml_kat_access_token", "ml_kat_refresh_token", "ml_kat_username",
             "ml_kat_user_id", "ml_kat_token_ts")
            if (account or "").strip().lower() == "kat" else
            ("ml_access_token", "ml_refresh_token", "ml_username",
             "ml_user_id", "ml_token_ts"))
    for k in keys:
        db.set_setting(k, "")
    return {"ok": True}


@app.get("/api/ml/kat-status")
def ml_kat_status(user: dict = Depends(_current_user)):
    """Estado de la conexión de la SEGUNDA cuenta ML (KAT).

    Devuelve además POR QUÉ está caída y si hace falta reconectarla por OAuth:
    antes solo decía connected true/false y no había forma de saber si el motivo
    era recuperable (token vencido, se refresca solo) o terminal (autorización
    revocada → hay que volver a autorizar)."""
    try:
        from ml_scraper import (_ml_kat_session_auth, get_kat_auth_error,
                                kat_is_authorized)
        s, uid = _ml_kat_session_auth()
        err = get_kat_auth_error()
        return {"connected": bool(s),
                "authorized": kat_is_authorized(),
                "error": err,
                "requiere_reconexion": bool(err) and not bool(s),
                "username": db.get_setting("ml_kat_username", ""),
                "user_id": str(uid or db.get_setting("ml_kat_user_id", ""))}
    except Exception as e:
        return {"connected": False, "authorized": False, "error": str(e)[:160],
                "requiere_reconexion": False, "username": "", "user_id": ""}


# ── Dashboard ────────────────────────────────────────────────────────────────

@app.get("/api/stats")
def stats(user: dict = Depends(_current_user)):
    return db.get_stats()


# ── Ventas diarias (MercadoLibre + Falabella + total) ────────────────────────

def _ml_ads_daily(date_list: list) -> dict:
    """{fecha → {roas, acos}} de Product Ads de ML, consultando día por día
    (en paralelo). ROAS = ingresos por ads / gasto; ACOS = gasto / ingresos.
    """
    out = {}
    try:
        from concurrent.futures import ThreadPoolExecutor
        from ml_scraper import _ml_session_auth, ML_API
        s, uid = _ml_session_auth()
        if not s:
            return out
        s.headers["Api-Version"] = "1"
        adv = s.get(f"{ML_API}/advertising/advertisers?product_id=PADS",
                    timeout=12)
        adv_id = None
        if adv.status_code == 200:
            arr = adv.json().get("advertisers", [])
            if arr:
                adv_id = arr[0].get("advertiser_id")
        if not adv_id:
            return out

        def _one(day):
            cost = rev = 0.0
            try:
                r = s.get(f"{ML_API}/advertising/advertisers/{adv_id}"
                          f"/product_ads/campaigns?date_from={day}&date_to={day}"
                          f"&metrics=cost,total_amount&limit=100", timeout=15)
                if r.status_code == 200:
                    for c in r.json().get("results", []):
                        m = c.get("metrics", {}) or {}
                        cost += m.get("cost", 0) or 0
                        rev += m.get("total_amount", 0) or 0
            except Exception:
                pass
            roas = round(rev / cost, 2) if cost > 0 else None
            acos = round(cost / rev * 100, 1) if rev > 0 else None
            return day, {"roas": roas, "acos": acos}

        with ThreadPoolExecutor(max_workers=8) as ex:
            for day, v in ex.map(_one, date_list):
                out[day] = v
    except Exception:
        pass
    return out


_ML_THUMB_CACHE = {}     # item_id -> url (memoria del proceso; las fotos casi no cambian)


def _ml_thumbs(s, item_ids: list, kat: bool = False) -> dict:
    """{item_id -> miniatura https} vía multiget de /items.

    Antes cualquier 429/401/5xx de ML se tragaba en silencio y el lote de 20
    quedaba sin foto (en rangos largos, ninguna). Ahora: caché en memoria,
    reintento con espera en 429/5xx, una renovación de sesión en 401/403 y,
    si un lote sigue fallando, consulta item por item.
    """
    import time as _t
    from ml_scraper import ML_API, _ml_session_auth, _ml_kat_session_auth
    out = {i: _ML_THUMB_CACHE[i] for i in item_ids if i in _ML_THUMB_CACHE}
    pend = [i for i in dict.fromkeys(item_ids) if i and i not in out]
    st = {"s": s, "reauth": False}

    def _get(url):
        for intento in range(4):
            try:
                r = st["s"].get(url, timeout=15)
            except Exception:
                _t.sleep(1 + intento)
                continue
            if r.status_code in (401, 403) and not st["reauth"]:
                st["reauth"] = True
                try:
                    s2, _ = (_ml_kat_session_auth(force_refresh=True) if kat
                             else _ml_session_auth())
                    if s2:
                        st["s"] = s2
                except Exception:
                    pass
                continue
            if r.status_code == 429 or r.status_code >= 500:
                _t.sleep(1.5 * (intento + 1))
                continue
            return r
        return None

    def _url_of(bd):
        u = bd.get("secure_thumbnail") or bd.get("thumbnail") or ""
        if not u:
            pics = bd.get("pictures") or []
            if pics:
                u = pics[0].get("secure_url") or pics[0].get("url") or ""
        if u.startswith("http://"):
            u = "https://" + u[7:]
        return u

    sueltos = 60    # tope de consultas item por item por llamada
    for i in range(0, len(pend), 20):
        ch = pend[i:i + 20]
        r = _get(f"{ML_API}/items?ids={','.join(ch)}"
                 f"&attributes=id,secure_thumbnail,thumbnail")
        faltan = list(ch)
        if r is not None and r.status_code == 200:
            try:
                for e in r.json():
                    bd = e.get("body", {}) or {}
                    u = _url_of(bd)
                    if bd.get("id") and u:
                        out[bd["id"]] = u
                        _ML_THUMB_CACHE[bd["id"]] = u
            except Exception:
                pass
            faltan = [x for x in ch if x not in out]
        # Respaldo: item por item para lo que el multiget no devolvió.
        for iid in faltan:
            if sueltos <= 0:
                break
            sueltos -= 1
            r1 = _get(f"{ML_API}/items/{iid}"
                      f"?attributes=id,secure_thumbnail,thumbnail,pictures")
            if r1 is not None and r1.status_code == 200:
                try:
                    u = _url_of(r1.json() or {})
                    if u:
                        out[iid] = u
                        _ML_THUMB_CACHE[iid] = u
                except Exception:
                    pass
    if pend and not any(x in out for x in pend):
        print("[ventas] _ml_thumbs: 0/%d miniaturas (%s)"
              % (len(pend), "KAT" if kat else "BOUN"), flush=True)
    return out


def _ml_daily_sales(days: int = 14, date_from: str = None,
                    date_to: str = None, kat: bool = False) -> dict:
    """Ventas diarias de ML por fecha {ordenes, unidades, ingresos}.

    Rango personalizado date_from/date_to ('YYYY-MM-DD') si se pasan;
    si no, los últimos `days` días.

    Con kat=True consulta la SEGUNDA cuenta de ML (KAT) usando su token
    propio (_ml_kat_session_auth), no la de BOUN COLOMBIA.
    """
    try:
        import datetime as _dt
        from ml_scraper import (_ml_session_auth, _ml_kat_session_auth,
                                 ML_API)
        s, uid = (_ml_kat_session_auth() if kat else _ml_session_auth())
        if not s:
            return {"ok": False,
                    "error": ("MercadoLibre KAT sin conexión" if kat
                              else "MercadoLibre sin conexión")}
        co = _dt.timezone(_dt.timedelta(hours=-5))
        d_from = d_to = None
        if date_from:
            d1 = _dt.date.fromisoformat(date_from[:10])
            d2 = (_dt.date.fromisoformat(date_to[:10]) if date_to
                  else _dt.datetime.now(co).date())
            if d2 < d1:
                d1, d2 = d2, d1
            d_from, d_to = d1.isoformat(), d2.isoformat()
            from_d = _dt.datetime.combine(d1, _dt.time(0, 0, 0), co)
            to_d = _dt.datetime.combine(d2, _dt.time(23, 59, 59), co)
        else:
            to_d = _dt.datetime.now(co)
            from_d = (to_d - _dt.timedelta(days=days)).replace(
                hour=0, minute=0, second=0, microsecond=0)
        since = from_d.strftime("%Y-%m-%dT%H:%M:%S.000-05:00")
        until = to_d.strftime("%Y-%m-%dT%H:%M:%S.000-05:00")
        # Estados de ML que NO son una venta concretada y por tanto no deben
        # contar en el tablero: pago pendiente/en proceso, canceladas e
        # inválidas.  Además se deduplica por order_id porque orders/search
        # puede devolver la misma orden más de una vez (carrito / órdenes
        # gemelas sin pagar), lo que inflaba el conteo —p.ej. el arenero
        # marcaba 2 unidades con una sola venta real.
        _NO_VENTA = {"cancelled", "invalid", "payment_required",
                     "payment_in_process"}
        by, offset, seen = {}, 0, set()
        while True:
            r = s.get(f"{ML_API}/orders/search?seller={uid}"
                      f"&order.date_created.from={since}"
                      f"&order.date_created.to={until}"
                      f"&sort=date_desc&limit=50&offset={offset}", timeout=20)
            if r.status_code != 200:
                break
            d = r.json()
            results = d.get("results", [])
            for od in results:
                oid = str(od.get("id") or "")
                if oid and oid in seen:
                    continue            # orden ya contada (duplicada por la API)
                if oid:
                    seen.add(oid)
                if (od.get("status") or "") in _NO_VENTA:
                    continue            # no es una venta concretada
                # Agrupar por la fecha en hora Colombia (-05:00), no por el
                # timestamp crudo (que viene en UTC): así una venta de la
                # noche cae en su día correcto y no se corre al siguiente.
                dc = od.get("date_created") or ""
                try:
                    fecha = _dt.datetime.fromisoformat(
                        dc.replace("Z", "+00:00")).astimezone(co).date().isoformat()
                except Exception:
                    fecha = dc[:10]
                if not fecha:
                    continue
                if d_from and (fecha < d_from or fecha > d_to):
                    continue
                b = by.setdefault(fecha, {"fecha": fecha, "ordenes": 0,
                                          "unidades": 0, "ingresos": 0.0,
                                          "_prod": {}, "roas": None,
                                          "acos": None})
                b["ordenes"] += 1
                b["ingresos"] += float(od.get("total_amount") or 0)
                for oi in od.get("order_items", []):
                    q = int(oi.get("quantity") or 0)
                    b["unidades"] += q
                    it = oi.get("item") or {}
                    iid = it.get("id")
                    nm = (it.get("title") or "").strip()
                    if iid:
                        e = b["_prod"].setdefault(
                            iid, {"nombre": nm, "unidades": 0})
                        e["unidades"] += q
                        if nm and not e["nombre"]:
                            e["nombre"] = nm
            total = d.get("paging", {}).get("total", 0)
            offset += 50
            if offset >= total or not results:
                break
        dias = sorted(by.values(), key=lambda x: x["fecha"])
        all_ids = set()
        for x in dias:
            x["ingresos"] = round(x["ingresos"], 2)
            # TODOS los productos del día, ordenados por unidades (top primero).
            top = sorted(x.pop("_prod").items(),
                         key=lambda y: -y[1]["unidades"])
            x["top"] = [{"item_id": iid, "nombre": v["nombre"],
                         "unidades": v["unidades"]} for iid, v in top]
            for t in x["top"]:
                all_ids.add(t["item_id"])
        # miniaturas de los productos top
        thumbs = _ml_thumbs(s, list(all_ids), kat=kat) if all_ids else {}
        for x in dias:
            for t in x["top"]:
                # Conservar item_id: la web de ofertas relámpago lo usa para
                # cruzar ventas por día con campañas/variantes (Sección 4).
                t["img"] = thumbs.get(t.get("item_id"), "")
        # ROAS/ACOS por día desde Product Ads (si hay publicidad activa).
        # Solo para BOUN: _ml_ads_daily usa la sesión BOUN, así que para la
        # cuenta KAT se omite (no mezclar la publicidad de una con las
        # ventas de la otra).
        if not kat:
            try:
                ads = _ml_ads_daily([x["fecha"] for x in dias])
                for x in dias:
                    a = ads.get(x["fecha"])
                    if a:
                        x["roas"] = a.get("roas")
                        x["acos"] = a.get("acos")
            except Exception:
                pass
        return {"ok": True, "dias": dias}
    except Exception as e:
        _pfx = "MercadoLibre KAT" if kat else "MercadoLibre"
        return {"ok": False, "error": "%s: %s" % (_pfx, str(e)[:120])}


def _shopify_orders(shop: str, token: str, since_iso: str,
                    until_iso: str) -> list:
    """Órdenes de una tienda Shopify en el rango (paginado por Link header)."""
    import requests as _rq
    import re as _re
    out = []
    url = "https://%s/admin/api/2025-01/orders.json" % shop
    params = {"status": "any", "created_at_min": since_iso,
              "created_at_max": until_iso, "limit": 250,
              "fields": "created_at,total_price,line_items,"
                        "financial_status,cancelled_at"}
    headers = {"X-Shopify-Access-Token": token}
    for _ in range(15):
        r = _rq.get(url, params=params, headers=headers, timeout=20)
        if r.status_code != 200:
            raise Exception("HTTP %d" % r.status_code)
        out.extend(r.json().get("orders", []) or [])
        nxt = None
        for part in (r.headers.get("Link", "") or "").split(","):
            if 'rel="next"' in part:
                m = _re.search(r"<([^>]+)>", part)
                if m:
                    nxt = m.group(1)
        if not nxt:
            break
        url, params = nxt, None   # la URL "next" ya trae page_info+limit
    return out


def _shopify_orders_full(shop: str, token: str, since_iso: str,
                         until_iso: str, fields: str) -> list:
    """Como _shopify_orders pero con campos a medida (incluye envío/cliente).
    Se usa para el reporte diario de ventas Shopify al equipo."""
    import requests as _rq
    import re as _re
    out = []
    url = "https://%s/admin/api/2025-01/orders.json" % shop
    params = {"status": "any", "created_at_min": since_iso,
              "created_at_max": until_iso, "limit": 250, "fields": fields}
    headers = {"X-Shopify-Access-Token": token}
    for _ in range(15):
        r = _rq.get(url, params=params, headers=headers, timeout=20)
        if r.status_code != 200:
            raise Exception("HTTP %d" % r.status_code)
        out.extend(r.json().get("orders", []) or [])
        nxt = None
        for part in (r.headers.get("Link", "") or "").split(","):
            if 'rel="next"' in part:
                m = _re.search(r"<([^>]+)>", part)
                if m:
                    nxt = m.group(1)
        if not nxt:
            break
        url, params = nxt, None
    return out


def _shopify_product_images(shop: str, token: str, product_ids) -> dict:
    """{str(product_id): url_imagen destacada} para productos Shopify.
    Las órdenes no traen la imagen, así que se consulta /products.json?ids=."""
    import requests as _rq
    out = {}
    ids = [str(p) for p in product_ids if p]
    if not ids:
        return out
    headers = {"X-Shopify-Access-Token": token}
    url = "https://%s/admin/api/2025-01/products.json" % shop
    for i in range(0, len(ids), 250):
        chunk = ids[i:i + 250]
        try:
            r = _rq.get(url, params={"ids": ",".join(chunk),
                                     "fields": "id,image", "limit": 250},
                        headers=headers, timeout=20)
            if r.status_code != 200:
                continue
            for p in r.json().get("products", []) or []:
                src = (p.get("image") or {}).get("src") or ""
                if src:
                    out[str(p.get("id"))] = src
        except Exception:
            continue
    return out


def _shopify_variant_images(shop: str, token: str, product_ids):
    """Devuelve (prod_img, var_img): mapas {str(product_id): src} y
    {str(variant_id): src}. La imagen de VARIANTE permite mostrar en el reporte
    el color real vendido (ej. Lila vs Negro); si la variante no tiene imagen
    propia asignada en Shopify, el consumidor cae al featured del producto."""
    import requests as _rq
    prod_img, var_img = {}, {}
    ids = [str(p) for p in product_ids if p]
    if not ids:
        return prod_img, var_img
    seen, uids = set(), []
    for x in ids:
        if x not in seen:
            seen.add(x)
            uids.append(x)
    headers = {"X-Shopify-Access-Token": token}
    url = "https://%s/admin/api/2025-01/products.json" % shop
    for i in range(0, len(uids), 250):
        chunk = uids[i:i + 250]
        try:
            r = _rq.get(url, params={"ids": ",".join(chunk),
                                     "fields": "id,image,images,variants",
                                     "limit": 250},
                        headers=headers, timeout=20)
            if r.status_code != 200:
                continue
            for p in r.json().get("products", []) or []:
                pid = str(p.get("id"))
                feat = (p.get("image") or {}).get("src") or ""
                if feat:
                    prod_img[pid] = feat
                imgs = p.get("images") or []
                # 1) por images[].variant_ids
                for img in imgs:
                    src = img.get("src") or ""
                    if not src:
                        continue
                    for vid in (img.get("variant_ids") or []):
                        var_img[str(vid)] = src
                # 2) fallback por variants[].image_id
                by_id = {str(im.get("id")): im.get("src") for im in imgs}
                for v in (p.get("variants") or []):
                    vid = str(v.get("id"))
                    if vid in var_img:
                        continue
                    iid = v.get("image_id")
                    if iid and str(iid) in by_id and by_id[str(iid)]:
                        var_img[vid] = by_id[str(iid)]
        except Exception:
            continue
    return prod_img, var_img


def _shopify_daily_sales(days: int = 14, date_from: str = None,
                         date_to: str = None) -> dict:
    """Ventas diarias combinadas de las tiendas Shopify (BOUN + KAT)."""
    import datetime as _dt
    co = _dt.timezone(_dt.timedelta(hours=-5))
    d_from = d_to = None
    if date_from:
        d1 = _dt.date.fromisoformat(date_from[:10])
        d2 = (_dt.date.fromisoformat(date_to[:10]) if date_to
              else _dt.datetime.now(co).date())
        if d2 < d1:
            d1, d2 = d2, d1
        d_from, d_to = d1.isoformat(), d2.isoformat()
        from_d = _dt.datetime.combine(d1, _dt.time(0, 0, 0), co)
        to_d = _dt.datetime.combine(d2, _dt.time(23, 59, 59), co)
    else:
        to_d = _dt.datetime.now(co)
        from_d = (to_d - _dt.timedelta(days=days)).replace(
            hour=0, minute=0, second=0, microsecond=0)
    since_iso, until_iso = from_d.isoformat(), to_d.isoformat()
    by, ok_any, errors, store_imgs = {}, False, [], {}
    for ckey, shop in _SHOPIFY_SHOPS.items():
        tok = db.get_setting("shopify_token::%s" % shop, "")
        if not tok:
            continue
        try:
            orders = _shopify_orders(shop, tok, since_iso, until_iso)
            ok_any = True
        except Exception as e:
            errors.append("%s: %s" % (ckey.replace("shopify_", ""),
                                      str(e)[:80]))
            continue
        tienda = ckey.replace("shopify_", "").upper()
        pids = set()
        # Solo cuentan ventas REALES: excluir canceladas y pagos no
        # completados (pending/expired/voided). Antes contaba "status: any"
        # sin filtrar, inflando ventas con pedidos vencidos o cancelados.
        _PAID_OK = {"paid", "partially_paid", "partially_refunded", "refunded"}
        for od in orders:
            if od.get("cancelled_at"):
                continue
            if (od.get("financial_status") or "").lower() not in _PAID_OK:
                continue
            ca = od.get("created_at") or ""
            try:
                dt = _dt.datetime.fromisoformat(
                    ca.replace("Z", "+00:00")).astimezone(co)
            except Exception:
                continue
            fecha = dt.strftime("%Y-%m-%d")
            if d_from and (fecha < d_from or fecha > d_to):
                continue
            b = by.setdefault(fecha, {"fecha": fecha, "ordenes": 0,
                                      "unidades": 0, "ingresos": 0.0,
                                      "_prod": {}, "roas": None, "acos": None})
            b["ordenes"] += 1
            b["ingresos"] += float(od.get("total_price") or 0)
            for li in od.get("line_items", []):
                q = int(li.get("quantity") or 0)
                b["unidades"] += q
                nm = (li.get("title") or "").strip()
                pid = li.get("product_id")
                if pid:
                    pids.add(pid)
                k = "%s|%s" % (tienda, li.get("sku") or nm or pid)
                e = b["_prod"].setdefault(
                    k, {"nombre": "[%s] %s" % (tienda, nm), "unidades": 0,
                        "pid": pid, "tienda": tienda})
                e["unidades"] += q
        # Imágenes de los productos vendidos de esta tienda.
        try:
            store_imgs[tienda] = _shopify_product_images(shop, tok, pids)
        except Exception:
            store_imgs[tienda] = {}
    dias = sorted(by.values(), key=lambda x: x["fecha"])
    for d in dias:
        d["ingresos"] = round(d["ingresos"], 2)
        top = sorted(d.pop("_prod").values(), key=lambda v: -v["unidades"])
        d["top"] = [{"nombre": t["nombre"], "unidades": t["unidades"],
                     "img": store_imgs.get(t.get("tienda"), {}).get(
                         str(t.get("pid")), "")} for t in top]
    if not ok_any:
        return {"ok": False,
                "error": "Shopify: " + ("; ".join(errors) or "sin tiendas")}
    return {"ok": True, "dias": dias}


_SALES_CACHE = {}        # days -> {"ts": epoch, "data": ...}
_SALES_TTL = 10 * 60
_FAL_LAST_GOOD = {}      # rango -> {"ts": epoch, "dias": [...]} última lectura ok


def _build_sales(days: int, date_from: str = None, date_to: str = None) -> dict:
    ml = _ml_daily_sales(days, date_from, date_to)
    mlk = _ml_daily_sales(days, date_from, date_to, kat=True)
    try:
        import falabella as fb
        fa = fb.daily_sales(days, date_from, date_to)
    except Exception as e:
        fa = {"ok": False, "error": "Falabella: %s" % str(e)[:120]}
    try:
        sh = _shopify_daily_sales(days, date_from, date_to)
    except Exception as e:
        sh = {"ok": False, "error": "Shopify: %s" % str(e)[:120]}
    # Degradación elegante: si Falabella cae (503), mostrar la última lectura
    # buena de ese mismo rango marcada como "stale", en vez de quedar vacío.
    _fal_key = "%s|%s|%s" % (days, date_from or "", date_to or "")
    fal_ok = bool(fa.get("ok"))
    fal_error = fa.get("error", "")
    fal_stale, fal_as_of = False, 0
    if fal_ok:
        _FAL_LAST_GOOD[_fal_key] = {"ts": time.time(),
                                    "dias": fa.get("dias", [])}
    else:
        lg = _FAL_LAST_GOOD.get(_fal_key)
        if lg:
            fa = {"ok": True, "dias": lg["dias"]}
            fal_stale = True
            fal_as_of = int((time.time() - lg["ts"]) / 60)
    combo = {}

    _empty = lambda: {"ordenes": 0, "unidades": 0, "ingresos": 0,
                      "roas": None, "acos": None, "top": []}

    def _add(src, key):
        if src.get("ok"):
            for d in src.get("dias", []):
                b = combo.setdefault(d["fecha"], {
                    "fecha": d["fecha"], "ml": _empty(), "ml_kat": _empty(),
                    "falabella": _empty(), "shopify": _empty()})
                b[key] = {"ordenes": d["ordenes"], "unidades": d["unidades"],
                          "ingresos": d["ingresos"], "roas": d.get("roas"),
                          "acos": d.get("acos"), "top": d.get("top", [])}
    _add(ml, "ml")
    _add(mlk, "ml_kat")
    _add(fa, "falabella")
    _add(sh, "shopify")
    dias = []
    for f in sorted(combo):
        b = combo[f]
        b.setdefault("ml_kat", _empty())
        b.setdefault("shopify", _empty())
        b["total"] = {
            "ordenes": b["ml"]["ordenes"] + b["ml_kat"]["ordenes"]
            + b["falabella"]["ordenes"] + b["shopify"]["ordenes"],
            "unidades": b["ml"]["unidades"] + b["ml_kat"]["unidades"]
            + b["falabella"]["unidades"] + b["shopify"]["unidades"],
            "ingresos": round(b["ml"]["ingresos"] + b["ml_kat"]["ingresos"]
                              + b["falabella"]["ingresos"]
                              + b["shopify"]["ingresos"], 2)}
        dias.append(b)
    return {"ok": True, "days": days, "dias": dias,
            "date_from": date_from or "", "date_to": date_to or "",
            "ml_ok": bool(ml.get("ok")), "ml_error": ml.get("error", ""),
            "mlk_ok": bool(mlk.get("ok")), "mlk_error": mlk.get("error", ""),
            "fal_ok": fal_ok, "fal_error": fal_error,
            "fal_stale": fal_stale, "fal_as_of": fal_as_of,
            "shop_ok": bool(sh.get("ok")), "shop_error": sh.get("error", "")}


@app.get("/api/sales")
def sales(days: int = 14, date_from: str = "", date_to: str = "",
          force: bool = False, user: dict = Depends(_current_user)):
    now = time.time()
    key = ("range:%s:%s" % (date_from, date_to)) if date_from else ("days:%d" % days)
    c = _SALES_CACHE.get(key)
    if c and not force and (now - c["ts"]) < _SALES_TTL:
        out = dict(c["data"]); out["cache_age_min"] = int((now - c["ts"]) / 60)
        return out
    data = _build_sales(days, date_from or None, date_to or None)
    _SALES_CACHE[key] = {"ts": time.time(), "data": data}
    out = dict(data); out["cache_age_min"] = 0
    return out


# ── Exportación de inventario (solo lectura, protegida por token) ─────────────
# Ruta PÚBLICA (sin sesión de usuario) pensada para que un agente externo lea
# el inventario en tiempo real pasando solo una URL con ?key=...  No toca el
# login ni las demás rutas: es puramente aditiva.

# Caché del nº de ventas por publicación en los últimos 7 días.  Se obtiene de
# ML con get_my_products(days=7) (el campo sold_60d ahí trae el conteo de la
# ventana pedida) y NO se escribe en la base, para no pisar el dato de 60 días.
_SOLD7_CACHE = {"ts": 0.0, "map": {}}
_SOLD7_TTL = 20 * 60


def _sold7_map(force: bool = False) -> dict:
    """item_id → unidades vendidas en los últimos 7 días (cacheado 20 min).

    Consulta SOLO el endpoint de órdenes de ML (ligero), no el scrape pesado
    de get_my_products — así es rápido y fiable en Render free.
    """
    now = time.time()
    if (not force and _SOLD7_CACHE["map"]
            and (now - _SOLD7_CACHE["ts"]) < _SOLD7_TTL):
        return _SOLD7_CACHE["map"]
    try:
        import datetime as _dt
        from ml_scraper import _ml_session_auth, ML_API
        s, uid = _ml_session_auth()
        if not s:
            return _SOLD7_CACHE["map"]
        to_d = _dt.date.today()
        from_d = to_d - _dt.timedelta(days=7)
        since = from_d.strftime("%Y-%m-%dT00:00:00.000-00:00")
        until = to_d.strftime("%Y-%m-%dT23:59:59.000-00:00")
        m = {}
        offset = 0
        while True:
            r = s.get(f"{ML_API}/orders/search?seller={uid}"
                      f"&order.date_created.from={since}"
                      f"&order.date_created.to={until}"
                      f"&sort=date_desc&limit=50&offset={offset}", timeout=20)
            if r.status_code != 200:
                break
            d = r.json()
            results = d.get("results", [])
            for od in results:
                for oi in od.get("order_items", []):
                    iid = (oi.get("item") or {}).get("id")
                    if iid:
                        m[iid] = m.get(iid, 0) + (oi.get("quantity", 0) or 0)
            total = d.get("paging", {}).get("total", 0)
            offset += 50
            if offset >= total or not results:
                break
        _SOLD7_CACHE["ts"] = now
        _SOLD7_CACHE["map"] = m
    except Exception:
        pass
    return _SOLD7_CACHE["map"]


# ── Vendidos 60d multicanal (Falabella + Shopify) ────────────────────────────
# El sold60 de ML ya viene por link (ml_sold60). Falabella y Shopify NO, así
# que el "Vendidos 60d" del inventario los ignoraba. Esto los cuenta aparte,
# cacheado 30 min y NO bloqueante (se refresca en background; mientras tanto
# devuelve lo último). Clave = código BOUN normalizado (espacios colapsados).
_MC60_CACHE = {"ts": 0.0, "map": {}, "running": False}
_MC60_TTL = 30 * 60
_MC60_LOCK = threading.Lock()


def _mc60_norm(c) -> str:
    return " ".join(str(c or "").split())


def _mc60_refresh():
    """Calcula {codigo -> unidades 60d en Falabella + Shopify}. Best-effort."""
    import datetime as _dt
    m = {}
    try:
        co = timezone(timedelta(hours=-5))
        to_d = _dt.datetime.now(co)
        from_d = (to_d - timedelta(days=60)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        # ── Falabella (por tramos de 30 días: GetOrders falla con ventanas grandes) ──
        try:
            import falabella as fb
            import sync as _sync
            if fb.is_connected():
                orders, seen = [], set()
                cur, step = from_d, timedelta(days=30)
                while cur < to_d:
                    nxt = min(cur + step, to_d)
                    try:
                        chunk = fb.get_orders(cur.isoformat(), nxt.isoformat())
                    except Exception:
                        chunk = []
                    for o in chunk:
                        oid = str(o.get("OrderId") or "")
                        if oid and oid not in seen:
                            seen.add(oid)
                            orders.append(o)
                    cur = nxt
                oids = [str(o.get("OrderId")) for o in orders if o.get("OrderId")]
                items = fb._all_order_items(oids) if oids else []
                for it in items:
                    code = None
                    for cand in (it.get("Sku"), it.get("SellerSku")):
                        c = str(cand or "").strip()
                        if c and _sync.FAL_SKU_TO_BOUN.get(c):
                            code = _sync.FAL_SKU_TO_BOUN.get(c)
                            break
                    if code:
                        k = _mc60_norm(code)
                        m[k] = m.get(k, 0) + 1
        except Exception:
            pass
        # ── Shopify (SKU del line_item = código BOUN) ──
        try:
            since_iso = from_d.isoformat()
            until_iso = to_d.isoformat()
            for ckey, shop in _SHOPIFY_SHOPS.items():
                tok = db.get_setting("shopify_token::%s" % shop, "")
                if not tok:
                    continue
                try:
                    orders = _shopify_orders(shop, tok, since_iso, until_iso)
                except Exception:
                    continue
                for od in orders:
                    for li in od.get("line_items", []):
                        code = _mc60_norm(li.get("sku"))
                        if code:
                            m[code] = m.get(code, 0) + int(li.get("quantity") or 0)
        except Exception:
            pass
        _MC60_CACHE["ts"] = time.time()
        _MC60_CACHE["map"] = m
    finally:
        _MC60_CACHE["running"] = False


def _mc60_map() -> dict:
    """Devuelve el mapa cacheado; si está vencido dispara un refresco en
    background (no bloquea) y devuelve lo último disponible."""
    now = time.time()
    stale = (now - _MC60_CACHE["ts"]) >= _MC60_TTL
    if stale and not _MC60_CACHE["running"]:
        with _MC60_LOCK:
            if not _MC60_CACHE["running"]:
                _MC60_CACHE["running"] = True
                threading.Thread(target=_mc60_refresh, daemon=True).start()
    return _MC60_CACHE["map"]


_EXPORT_CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Cache-Control": "no-store",
}


def _img_full(thumb: str) -> str:
    """Sube la miniatura de ML a resolución original (-I.jpg → -O.jpg)."""
    t = thumb or ""
    for s in ("-I.jpg", "-I.webp", "-I.png"):
        if t.endswith(s):
            return t[: -len(s)] + s.replace("-I", "-O")
    return t


def _permalink_from_mco(mco: str) -> str:
    """Reconstruye un permalink usable desde el id de publicación (MCO…)."""
    mco = (mco or "").strip()
    if mco.startswith("MCO") and mco[3:].isdigit():
        return "https://articulo.mercadolibre.com.co/MCO-" + mco[3:]
    return ""


@app.options("/api/export/inventario.json")
def export_inventario_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/export/inventario.json")
def export_inventario(key: str = ""):
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)

    prods = db.inv_list_products()
    # ventas 7 días: SOLO lectura de caché (no bloquear la petición con un
    # fetch a ML). El refresco en segundo plano la mantiene caliente.
    s7 = _SOLD7_CACHE["map"]
    # ¿ya se calculó al menos una vez? Si sí, una publicación que no aparece
    # en el mapa = 0 ventas reales; si aún no, vendidos_7d = null.
    s7_warm = _SOLD7_CACHE["ts"] > 0
    productos = []
    for p in prods:
        pubs = []
        for l in p.get("links", []):
            # Este export es ML (permalinks MCO, ventas 7d de ML): los demás
            # canales no aplican aquí.
            if (l.get("channel") or "mercadolibre") != "mercadolibre":
                continue
            mco = l.get("ml_item_id") or ""
            thumb = l.get("ml_thumb") or ""
            imagenes = [_img_full(thumb)] if thumb else []
            roas_v = float(l.get("ml_roas") or 0)
            pub = {
                "mco": mco,
                "titulo": l.get("ml_title") or "",
                "permalink": _permalink_from_mco(mco),
                # Estadísticas de ventas por publicación (para rankear)
                "vendidos_60d": int(l.get("ml_sold60") or 0),
                "vendidos_7d": (s7.get(mco, 0) if s7_warm else None),
                "roas": (round(roas_v, 2) if roas_v > 0 else None),
                "imagenes": imagenes,
            }
            # Marca de stock compartido (A, B, …) si la app la detectó
            if l.get("share_group"):
                pub["comparte_stock_grupo"] = l["share_group"]
            if l.get("ml_logistic"):
                pub["logistica"] = l["ml_logistic"]
            pubs.append(pub)

        mg = float(p.get("avg_margin") or 0)
        ro = float(p.get("avg_roas") or 0)
        ac = float(p.get("avg_acos") or 0)
        productos.append({
            "codigo": p.get("code") or "",
            "nombre": p.get("name") or "",
            # La app no tiene un campo dedicado de SKU Falabella: se toma del
            # campo "Notas" del producto (queda vacío si no se ha llenado).
            "sku_falabella": (p.get("notes") or "").strip(),
            "bodega_bogota": int(p.get("qty_bogota") or 0),
            "bodega_yopal": int(p.get("qty_yopal") or 0),
            "ml_full": int(p.get("qty_full") or 0),
            "en_camino": int(p.get("qty_transit") or 0),
            "vendidos_60d": int(p.get("sold60_total") or 0),
            "margen": (f"{mg:.1f}%" if mg else "—"),
            "roas": (f"{ro:.2f}x" if ro else "—"),
            "acos": (f"{ac:.1f}%" if ac else "—"),
            # La app no calcula un sugerido de compra para el inventario.
            "sugerido_compra": None,
            "publicaciones": pubs,
        })

    out = {
        "generado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total": len(productos),
        "productos": productos,
    }
    return JSONResponse(out, headers=_EXPORT_CORS)


# ── API Falabella (ventas / catálogo / stock) — protegida por token ──────────
# Mismas reglas que el export: pública (sin sesión), ?key= vs BOUN_EXPORT_TOKEN,
# CORS abierto, no-store. Pensada para un agente externo sin internet abierto.

def _falabella_guard(key: str):
    """Devuelve una JSONResponse de error si no pasa auth/credenciales; si todo
    bien, devuelve None."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    import falabella as fb
    if not fb.is_connected():
        return JSONResponse({"error": "missing_falabella_credentials"},
                            status_code=500, headers=_EXPORT_CORS)
    return None


@app.options("/api/falabella/ventas")
@app.options("/api/falabella/productos")
@app.options("/api/falabella/set-stock")
def falabella_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/falabella/ventas")
def falabella_ventas(key: str = "", dias: int = 1):
    g = _falabella_guard(key)
    if g:
        return g
    import falabella as fb
    try:
        return JSONResponse(fb.ventas_por_sku(dias), headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


@app.get("/api/falabella/productos")
def falabella_productos(key: str = ""):
    g = _falabella_guard(key)
    if g:
        return g
    import falabella as fb
    try:
        return JSONResponse(fb.get_products_list(), headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


@app.get("/api/falabella/set-stock")
def falabella_set_stock(key: str = "", sku: str = "", cantidad: str = "",
                        dry: str = ""):
    g = _falabella_guard(key)
    if g:
        return g
    if not sku:
        return JSONResponse({"error": "bad_request"}, status_code=400,
                            headers=_EXPORT_CORS)
    try:
        c = int(cantidad)
        if c < 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JSONResponse({"error": "bad_request"}, status_code=400,
                            headers=_EXPORT_CORS)
    import falabella as fb
    try:
        if dry == "1":
            return JSONResponse(fb.set_stock(sku, c, dry=True),
                                headers=_EXPORT_CORS)
        res = fb.set_stock(sku, c, dry=False)
        return JSONResponse({"ok": True, "sku": sku, "cantidad": c,
                             "respuesta": res}, headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]},
                            status_code=502, headers=_EXPORT_CORS)


# ── Publicador SEO multicanal (genera publicaciones) — protegido por token ──
# Mismas reglas que el export: ?key= vs BOUN_EXPORT_TOKEN, CORS abierto.
# Reúne el motor SEO (seo_publisher) + creación en Falabella (falabella).

def _pub_guard(key: str, authorization: Optional[str] = None):
    """Acepta ?key=BOUN_EXPORT_TOKEN O una sesión Bearer válida (como la SPA),
    así la página publicador.html puede llamar logueada sin exponer el token."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if token and key == token:
        return None
    if authorization and authorization.startswith("Bearer "):
        if _SESSIONS.get(authorization.split(" ", 1)[1]):
            return None
    return JSONResponse({"error": "unauthorized"}, status_code=401,
                        headers=_EXPORT_CORS)


@app.options("/api/publisher/keywords")
@app.options("/api/publisher/package")
@app.options("/api/publisher/falabella/categories")
@app.options("/api/publisher/falabella/attributes")
@app.options("/api/publisher/falabella/create")
def publisher_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/publisher/keywords")
def publisher_keywords(key: str = "", ref: str = "", family: str = "",
                       authorization: Optional[str] = Header(None)):
    g = _pub_guard(key, authorization)
    if g:
        return g
    import seo_publisher as sp
    try:
        return JSONResponse(sp.analyze_reference(ref, family or None),
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=500,
                            headers=_EXPORT_CORS)


@app.get("/api/publisher/package")
def publisher_package(key: str = "", sku: str = "", ref: str = "",
                      family: str = "", color: str = "", price: int = 0,
                      list_price: int = 0, parents: str = "",
                      authorization: Optional[str] = Header(None)):
    g = _pub_guard(key, authorization)
    if g:
        return g
    import seo_publisher as sp
    fam = family or sp.detect_family(ref or sku or "")
    ar = sp.analyze_reference(ref, fam)
    ranked = ar["keywords"]
    titles = sp.title_variants(fam, color=color, ranked=ranked)
    long_t = sp.build_long_title(fam, color=color, ranked=ranked)
    out = {
        "sku": sku, "familia": fam, "color": color,
        "precio": price, "precio_lista": list_price,
        "titulo_recomendado": titles[0] if titles else "",
        "titulos": titles,
        "titulo_largo": long_t,
        "descripcion": sp.build_description(fam, color=color, ranked=ranked),
        "caracteristicas": sp.build_features(fam, color=color),
        "atributos": sp.FAMILY_SPECS.get(fam, sp.FAMILY_SPECS["sleep"]),
        "keywords": ranked[:12],
        "fotos_reglas": {"mercadolibre": sp.ML_PHOTO_RULES},
        "ml": {"parent_ids": [p.strip() for p in (parents or "").split(",")
                              if p.strip()]},
        "falabella": {"seller_sku": sku},
    }
    return JSONResponse(out, headers=_EXPORT_CORS)


@app.get("/api/publisher/falabella/categories")
def publisher_fala_categories(key: str = "", q: str = "",
                              authorization: Optional[str] = Header(None)):
    g = _pub_guard(key, authorization)
    if g:
        return g
    import falabella as fb
    if not fb.is_connected():
        return JSONResponse({"error": "missing_falabella_credentials"},
                            status_code=500, headers=_EXPORT_CORS)
    try:
        return JSONResponse({"categorias": fb.search_categories(q)[:80]},
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


@app.get("/api/publisher/falabella/attributes")
def publisher_fala_attrs(key: str = "", category: str = "",
                         authorization: Optional[str] = Header(None)):
    g = _pub_guard(key, authorization)
    if g:
        return g
    import falabella as fb
    if not fb.is_connected():
        return JSONResponse({"error": "missing_falabella_credentials"},
                            status_code=500, headers=_EXPORT_CORS)
    try:
        return JSONResponse({"atributos": fb.get_category_attributes(category)},
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


class FalaCreateIn(BaseModel):
    sku: str
    title: str
    description: str = ""
    brand: str = "BOUN"
    category: str
    price: int = 0
    images: list = []
    family: str = "sleep"
    color: str = ""
    dry: bool = True


@app.post("/api/publisher/falabella/create")
def publisher_fala_create(data: FalaCreateIn, key: str = "",
                          authorization: Optional[str] = Header(None)):
    g = _pub_guard(key, authorization)
    if g:
        return g
    import seo_publisher as sp
    pkg = {"sku": data.sku, "titulo_recomendado": data.title,
           "descripcion": data.description, "precio": data.price,
           "atributos": sp.FAMILY_SPECS.get(data.family,
                                            sp.FAMILY_SPECS["sleep"]),
           "fotos": data.images}
    if data.dry:
        return JSONResponse(sp.publish_falabella(pkg, category_id=data.category,
                            brand=data.brand, dry=True), headers=_EXPORT_CORS)
    import falabella as fb
    if not fb.is_connected():
        return JSONResponse({"error": "missing_falabella_credentials"},
                            status_code=500, headers=_EXPORT_CORS)
    try:
        res = sp.publish_falabella(pkg, category_id=data.category,
                                   brand=data.brand, dry=False)
        return JSONResponse({"ok": True, "respuesta": res},
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]},
                            status_code=502, headers=_EXPORT_CORS)


# ── API MercadoLibre (leer/fijar SELLER_SKU) — protegida por token ───────────
# Reutiliza el token de ML del backend (mismo que /api/inventory). El access
# token NUNCA se devuelve. Refresca y reintenta una vez si ML responde 401.

def _ml_guard(key: str):
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    from ml_scraper import is_connected
    if not is_connected():
        return JSONResponse({"error": "ml_not_connected"}, status_code=500,
                            headers=_EXPORT_CORS)
    return None


def _ml_request(method: str, path: str, json_body=None, timeout: int = 20,
                headers=None, acct: str = "boun"):
    """Petición a la API de ML con el token del backend; si responde 401,
    refresca el token y reintenta una vez. `headers` mergea headers extra
    (p. ej. x-version para /user-products/.../stock). Devuelve el Response o None.
    acct: "boun" (cuenta principal) o "kat" (segunda cuenta ML, token ml_kat_*)."""
    from ml_scraper import (_ml_session_auth, _try_refresh, ML_API,
                            _ml_kat_session_auth, _kat_try_refresh)
    if acct == "kat":
        s, _uid = _ml_kat_session_auth()
        # force=True: si ML acaba de rechazar ESTE token, un refresh "perezoso"
        # podría devolver el mismo y el reintento fallaría igual.
        _refresh = lambda: _kat_try_refresh(force=True)
    else:
        s, _uid = _ml_session_auth()
        _refresh = _try_refresh
    if not s:
        return None
    url = ML_API + path
    r = s.request(method, url, json=json_body, timeout=timeout, headers=headers)
    if r.status_code == 401:
        tok = _refresh()
        if tok:
            s.headers["Authorization"] = "Bearer " + tok
            r = s.request(method, url, json=json_body, timeout=timeout,
                          headers=headers)
    return r


def _seller_sku(attrs) -> Optional[str]:
    for a in (attrs or []):
        if a.get("id") == "SELLER_SKU":
            return a.get("value_name")
    return None


@app.options("/api/ml/item")
@app.options("/api/ml/set-sku")
def ml_sku_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/ml/item")
def ml_item(key: str = "", item_id: str = ""):
    g = _ml_guard(key)
    if g:
        return g
    if not item_id:
        return JSONResponse({"ok": False, "error": "bad_request"},
                            status_code=400, headers=_EXPORT_CORS)
    try:
        r = _ml_request("GET", "/items/%s" % item_id)
        if r is None:
            return JSONResponse({"ok": False, "error": "ml_not_connected"},
                                status_code=502, headers=_EXPORT_CORS)
        if r.status_code != 200:
            return JSONResponse({"ok": False, "error": r.text[:200],
                                 "ml_status": r.status_code}, status_code=502,
                                headers=_EXPORT_CORS)
        d = r.json()
        out = {"ok": True, "item_id": item_id,
               "seller_sku": _seller_sku(d.get("attributes")),
               "variations": [
                   {"id": v.get("id"),
                    "seller_sku": (v.get("seller_custom_field")
                                   or _seller_sku(v.get("attributes")))}
                   for v in (d.get("variations") or [])]}
        return JSONResponse(out, headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]},
                            status_code=502, headers=_EXPORT_CORS)


@app.get("/api/ml/set-sku")
def ml_set_sku(key: str = "", item_id: str = "", sku: str = "", dry: str = ""):
    g = _ml_guard(key)
    if g:
        return g
    if not item_id or not sku:
        return JSONResponse({"ok": False, "error": "bad_request"},
                            status_code=400, headers=_EXPORT_CORS)
    try:
        import json as _json
        # leer el ítem: estado, catálogo y variaciones
        r = _ml_request("GET", "/items/%s" % item_id)
        if r is None:
            return JSONResponse({"ok": False, "error": "ml_not_connected"},
                                status_code=502, headers=_EXPORT_CORS)
        if r.status_code != 200:
            return JSONResponse({"ok": False, "error": r.text[:300],
                                 "ml_status": r.status_code}, status_code=502,
                                headers=_EXPORT_CORS)
        item = r.json()
        status = item.get("status")
        catalog = bool(item.get("catalog_listing"))
        variations = item.get("variations") or []
        # Publicaciones CERRADAS: ML no las deja modificar y no necesitan SKU.
        if status == "closed":
            return JSONResponse({"ok": False, "skip": True, "reason": "closed",
                                 "item_id": item_id, "status": status,
                                 "catalog_listing": catalog},
                                headers=_EXPORT_CORS)
        # Con variaciones → el SKU por variación va en seller_custom_field
        # (las variaciones no usan el atributo SELLER_SKU). Se envían TODAS.
        if variations:
            body = {"variations": [
                {"id": v.get("id"), "seller_custom_field": sku}
                for v in variations]}
            applied = "variations"
        else:
            body = {"attributes": [{"id": "SELLER_SKU", "value_name": sku}]}
            applied = "item"
        if dry == "1":
            return JSONResponse({"ok": True, "item_id": item_id, "set": sku,
                                 "applied_to": applied, "status": status,
                                 "catalog_listing": catalog, "dry_run": True,
                                 "body": body}, headers=_EXPORT_CORS)
        pr = _ml_request("PUT", "/items/%s" % item_id, json_body=body)
        if pr is None:
            return JSONResponse({"ok": False, "error": "ml_not_connected"},
                                status_code=502, headers=_EXPORT_CORS)
        if pr.status_code in (200, 201):
            return JSONResponse({"ok": True, "item_id": item_id, "set": sku,
                                 "applied_to": applied,
                                 "ml_status": pr.status_code},
                                headers=_EXPORT_CORS)
        # error: devolver el error CRUDO de ML (cause/code/message)
        try:
            err = pr.json()
        except Exception:
            err = pr.text[:500]
        txt = _json.dumps(err) if isinstance(err, (dict, list)) else str(err)
        # no modificable (catálogo/cerrada) → skip, no es un error real
        if "not_modifiable" in txt or "catalog_listing" in txt:
            return JSONResponse({"ok": False, "skip": True,
                                 "reason": "closed/catalog", "item_id": item_id,
                                 "ml_status": pr.status_code, "error": err},
                                headers=_EXPORT_CORS)
        return JSONResponse({"ok": False, "error": err,
                             "ml_status": pr.status_code}, status_code=502,
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]},
                            status_code=502, headers=_EXPORT_CORS)


@app.options("/api/ml/set-stock")
def ml_set_stock_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


def _ml_set_stock_one(item_id: str, cantidad: int, dry: bool = False,
                      max_delta=None, reactivate: bool = False,
                      acct: str = "boun") -> dict:
    """Fija available_quantity de UNA publicación ML al valor ABSOLUTO `cantidad`.
    Devuelve un dict plano (lo usan el endpoint y el motor de propagación).

    Seguridad:
    - Salta Full y cerradas (skip, no error). Catálogo se escribe por /items.
    - Escritura absoluta → idempotente: reaplicar el mismo plan no descuadra.
    - `max_delta`: si |nuevo-actual| supera el tope, NO escribe (skip=delta_guard).
    - Snapshot del stock `actual` para auditoría y reversión.
    - `reactivate=True`: si la publicación está PAUSADA por falta de stock
      (sub_status `out_of_stock`) y hay cantidad>0, la vuelve a poner ACTIVA al
      escribir el stock. Las pausadas por otra razón se saltan (no se reactivan).
    """
    try:
        c = int(cantidad)
        if c < 0:
            return {"ok": False, "error": "bad_request", "item_id": item_id}
        r = _ml_request(
            "GET", "/items/%s?attributes=id,status,sub_status,available_quantity,"
                   "variations,shipping,catalog_listing,user_product_id" % item_id,
            acct=acct)
        if r is None:
            return {"ok": False, "error": "ml_not_connected", "item_id": item_id}
        if r.status_code != 200:
            return {"ok": False, "error": r.text[:300],
                    "ml_status": r.status_code, "item_id": item_id}
        item = r.json()
        status = item.get("status")
        sub = item.get("sub_status") or []
        logistic = (item.get("shipping") or {}).get("logistic_type")
        variations = item.get("variations") or []
        # Guardrails: no tocar Full ni cerradas/catálogo (no contar como error).
        if logistic == "fulfillment":
            return {"ok": False, "skip": True, "reason": "full",
                    "item_id": item_id}
        if status == "closed":
            return {"ok": False, "skip": True, "reason": "closed",
                    "item_id": item_id}
        # Catálogo: se escribe por /items como cualquier publicación (ML propaga
        # al resto del user_product). El endpoint /user-products/{upid}/stock/
        # type/selling_address solo existe en MLA y MLC; en MCO responde 400
        # "the site is blocked for modifications to the selling address".
        es_catalogo = item.get("catalog_listing") is True
        # Pausadas: solo se tocan si reactivate=True Y están pausadas por falta de
        # stock Y hay algo que cargar. Las pausadas a propósito quedan intactas.
        # Excepción: si el objetivo es 0 y la pausada aún muestra unidades,
        # se baja a 0 sin cambiarle el estado, para que no quede stock fantasma.
        reactivar = False
        if status == "paused":
            if reactivate and ("out_of_stock" in sub) and c > 0:
                reactivar = True
            elif (c == 0
                  and (int(item.get("available_quantity") or 0) > 0
                       or any(int(v.get("available_quantity") or 0) > 0
                              for v in variations))):
                pass    # sigue pausada; solo se corrige la cantidad
            else:
                return {"ok": False, "skip": True, "reason": "paused",
                        "item_id": item_id}
        # Con variaciones → fija available_quantity en CADA variación (mismo N
        # por defecto). Sin variaciones → en el ítem. `actual` = snapshot previo.
        if variations:
            applied_to = "variations"
            actual = sum(int(v.get("available_quantity") or 0)
                         for v in variations)
            body = {"variations": [{"id": v.get("id"), "available_quantity": c}
                                   for v in variations if v.get("id")]}
        else:
            applied_to = "item"
            actual = int(item.get("available_quantity") or 0)
            body = {"available_quantity": c}
        if reactivar:
            body["status"] = "active"   # revive la publicación agotada
        # Guardia de salto: evita escrituras desproporcionadas por un cálculo raro.
        if max_delta is not None and abs(c - actual) > max_delta:
            return {"ok": False, "skip": True, "reason": "delta_guard",
                    "item_id": item_id, "actual": actual, "target": c,
                    "max_delta": max_delta, "applied_to": applied_to}
        if dry:
            return {"ok": True, "dry_run": True, "item_id": item_id, "set": c,
                    "actual": actual, "applied_to": applied_to, "reactivar": reactivar,
                    "status": status, "logistic": logistic, "body": body}
        pr = _ml_request("PUT", "/items/%s" % item_id, json_body=body,
                         acct=acct)
        if pr is None:
            return {"ok": False, "error": "ml_not_connected", "item_id": item_id}
        if pr.status_code in (200, 201):
            return {"ok": True, "item_id": item_id, "set": c, "actual": actual,
                    "applied_to": applied_to, "reactivar": reactivar,
                    "ml_status": pr.status_code}
        txt = (pr.text or "").lower()
        if es_catalogo and pr.status_code in (400, 403, 409, 422):
            # Rechazo de ML en catálogo: saltado, conservando el motivo crudo.
            return {"ok": False, "skip": True, "reason": "catalog_blocked",
                    "detail": (pr.text or "")[:300],
                    "ml_status": pr.status_code, "item_id": item_id}
        if "not_modifiable" in txt or "catalog_listing" in txt:
            return {"ok": False, "skip": True, "reason": "closed/catalog",
                    "item_id": item_id}
        try:
            err = pr.json()
        except Exception:
            err = pr.text[:500]
        return {"ok": False, "error": err, "ml_status": pr.status_code,
                "item_id": item_id}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "item_id": item_id}


def _ml_up_stock_one(upid, c, dry=False, max_delta=None, item_id="",
                     reactivate=True, loc_type="selling_address",
                     acct: str = "boun"):
    """Stock de depósito vendedor (selling_address) de un user_product vía API
    oficial. GET /user-products/{upid}/stock (lee x-version + actual); PUT a
    /user-products/{upid}/stock/type/selling_address con {"quantity": c} y el
    x-version. ML propaga a todas las publicaciones del upid."""
    try:
        c = int(c)
    except (ValueError, TypeError):
        return {"ok": False, "error": "bad_request", "upid": upid}
    g = _ml_request("GET", "/user-products/%s/stock" % upid, acct=acct)
    if g is None:
        return {"ok": False, "error": "ml_not_connected", "upid": upid}
    if g.status_code != 200:
        return {"ok": False, "error": (g.text or "")[:300],
                "ml_status": g.status_code, "upid": upid, "reason": "up_get"}
    xver = g.headers.get("x-version") or g.headers.get("X-Version") or ""
    try:
        data = g.json()
    except Exception:
        data = {}
    actual = 0
    for loc in (data.get("locations") or []):
        if loc.get("type") == "selling_address":
            actual = int(loc.get("quantity") or 0)
            break
    if max_delta is not None and abs(c - actual) > max_delta:
        return {"ok": False, "skip": True, "reason": "delta_guard", "upid": upid,
                "actual": actual, "target": c, "max_delta": max_delta,
                "applied_to": "user_product", "item_id": item_id}
    if dry:
        return {"ok": True, "dry_run": True, "upid": upid, "item_id": item_id,
                "set": c, "actual": actual, "x_version": xver,
                "applied_to": "user_product"}
    hdrs = {"x-version": str(xver)} if xver else None
    body = {"quantity": c}
    pr = _ml_request("PUT", "/user-products/%s/stock/type/%s" % (upid, loc_type),
                     json_body=body, headers=hdrs, acct=acct)
    if pr is None:
        return {"ok": False, "error": "ml_not_connected", "upid": upid}
    if pr.status_code in (200, 201, 204):
        return {"ok": True, "upid": upid, "item_id": item_id, "set": c,
                "actual": actual, "applied_to": "user_product",
                "ml_status": pr.status_code}
    # ML bloquea la escritura por API en algunas cuentas (selling address
    # blocked). No es un error real del motor: lo tratamos como SALTADO para no
    # ensuciar el scan; la publicacion de catalogo se stockea por otra via.
    return {"ok": False, "skip": True, "reason": "catalog_blocked",
            "detail": (pr.text or "")[:300], "ml_status": pr.status_code,
            "upid": upid, "item_id": item_id, "sent_body": body}


@app.get("/api/ml/up-stock")
def ml_up_stock(key: str = "", upid: str = "", item_id: str = "",
                cantidad: str = "", dry: str = "1", loc_type: str = "selling_address",
                via: str = "", acct: str = "boun",
                authorization: Optional[str] = Header(None)):
    """DIAGNÓSTICO/escritura de stock por user_product (catálogo). Auth por
    sesión (Bearer) o key. Sin `cantidad` → solo GET (stock + x-version). Con
    `cantidad`: dry=1 calcula; dry=0 escribe a /stock/type/{loc_type}."""
    try:
        _current_user(authorization)
    except Exception:
        gg = _ml_guard(key)
        if gg:
            return gg
    acct = "kat" if acct == "kat" else "boun"
    up = upid
    if not up and item_id:
        r = _ml_request("GET", "/items/%s?attributes=user_product_id,"
                        "catalog_listing" % item_id, acct=acct)
        if r is not None and r.status_code == 200:
            up = (r.json() or {}).get("user_product_id") or ""
    if not up:
        return JSONResponse({"ok": False, "error": "missing upid/item_id"},
                            status_code=400, headers=_EXPORT_CORS)
    # Info del item (catalog_listing/logística) para diagnóstico
    item_info = {}
    if item_id:
        ri = _ml_request("GET", "/items/%s?attributes=id,status,catalog_listing,"
                         "user_product_id,shipping" % item_id, acct=acct)
        if ri is not None and ri.status_code == 200:
            ij = ri.json() or {}
            item_info = {"catalog_listing": ij.get("catalog_listing"),
                         "status": ij.get("status"),
                         "user_product_id": ij.get("user_product_id"),
                         "logistic": (ij.get("shipping") or {}).get("logistic_type")}
    if cantidad == "":
        s = _ml_request("GET", "/user-products/%s/stock" % up, acct=acct)
        if s is None:
            return JSONResponse({"ok": False, "error": "ml_not_connected"},
                                status_code=502, headers=_EXPORT_CORS)
        try:
            body = s.json()
        except Exception:
            body = (s.text or "")[:1000]
        return JSONResponse({"ok": s.status_code == 200,
                             "ml_status": s.status_code,
                             "x_version": s.headers.get("x-version"),
                             "upid": up, "item": item_info, "stock": body},
                            status_code=200, headers=_EXPORT_CORS)
    try:
        c = int(cantidad)
        if c < 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "error": "bad_request"},
                            status_code=400, headers=_EXPORT_CORS)
    if via == "items" and item_id:
        # Probar escribir por /items (ruta de publicación normal). Para no-catálogo
        # ML acepta available_quantity; ML propaga al catálogo sincronizado.
        res = _ml_set_stock_one(item_id, c, dry=(dry == "1"), reactivate=True,
                                acct=acct)
        res["item_info"] = item_info
        code = 200 if (res.get("ok") or res.get("skip")) else 502
        return JSONResponse(res, status_code=code, headers=_EXPORT_CORS)
    res = _ml_up_stock_one(up, c, dry=(dry == "1"), item_id=item_id, loc_type=loc_type,
                           acct=acct)
    res["item_info"] = item_info
    code = 200 if (res.get("ok") or res.get("skip")) else 502
    return JSONResponse(res, status_code=code, headers=_EXPORT_CORS)


@app.get("/api/ml/set-stock")
def ml_set_stock(key: str = "", item_id: str = "", cantidad: str = "",
                 dry: str = ""):
    """Fija available_quantity de una publicación ML (no toca Full ni cerradas).
    dry=1 devuelve el body sin enviar."""
    g = _ml_guard(key)
    if g:
        return g
    if not item_id:
        return JSONResponse({"ok": False, "error": "bad_request"},
                            status_code=400, headers=_EXPORT_CORS)
    try:
        c = int(cantidad)
        if c < 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "error": "bad_request"},
                            status_code=400, headers=_EXPORT_CORS)
    res = _ml_set_stock_one(item_id, c, dry=(dry == "1"))
    code = 200 if (res.get("ok") or res.get("skip")) else 502
    return JSONResponse(res, status_code=code, headers=_EXPORT_CORS)


# ── Motor de sincronización — helpers de canales + pipeline (DRY-RUN) ────────

_SHOPIFY_SHOPS = {"shopify_boun": "uapngf-er.myshopify.com",
                  "shopify_kat": "2kp2p9-qu.myshopify.com"}


def _shopify_variants_by_sku(shop: str, sku: str) -> list:
    """Variantes activas de una tienda Shopify con ese SKU (= código BOUN)."""
    tok = db.get_setting("shopify_token::%s" % shop, "")
    if not tok:
        return []
    q = ('query($q:String!){productVariants(first:20,query:$q){edges{node{'
         'id sku inventoryQuantity product{status} inventoryItem{id}}}}}')
    try:
        import requests as _rq
        r = _rq.post("https://%s/admin/api/2025-01/graphql.json" % shop,
                     json={"query": q, "variables": {"q": "sku:%s" % sku}},
                     headers={"X-Shopify-Access-Token": tok}, timeout=15)
        if r.status_code != 200:
            return []
        edges = (((r.json().get("data") or {}).get("productVariants") or {})
                 .get("edges") or [])
        out = []
        for e in edges:
            n = e.get("node") or {}
            if (n.get("product") or {}).get("status") == "ACTIVE":
                out.append({"key": n.get("id"), "ventas": 0,
                            "actual": n.get("inventoryQuantity"),
                            "inv_item": (n.get("inventoryItem") or {}).get("id")})
        return out
    except Exception:
        return []


def _shopify_products_list(shop: str, limit_pages: int = 8) -> list:
    """Variantes ACTIVAS de una tienda Shopify (para el diálogo de asignar).
    Devuelve [{item_id(gid de variante), sku, title, inventory, price,
    thumbnail}, …]. Paginado y acotado para no colgar la petición."""
    tok = db.get_setting("shopify_token::%s" % shop, "")
    if not tok:
        return []
    q = ('query($cursor:String){products(first:100,after:$cursor,'
         'query:"status:active"){pageInfo{hasNextPage endCursor}'
         'edges{node{title featuredImage{url} variants(first:25){edges{node{'
         'id title sku inventoryQuantity price}}}}}}}')
    out, cursor, pages = [], None, 0
    import requests as _rq
    while pages < limit_pages:
        try:
            r = _rq.post("https://%s/admin/api/2025-01/graphql.json" % shop,
                         json={"query": q, "variables": {"cursor": cursor}},
                         headers={"X-Shopify-Access-Token": tok}, timeout=20)
            if r.status_code != 200:
                break
            data = (r.json().get("data") or {}).get("products") or {}
        except Exception:
            break
        for e in (data.get("edges") or []):
            n = e.get("node") or {}
            ptitle = n.get("title") or ""
            thumb = (n.get("featuredImage") or {}).get("url") or ""
            for ve in ((n.get("variants") or {}).get("edges") or []):
                vn = ve.get("node") or {}
                vt = vn.get("title") or ""
                full = ptitle if (not vt or vt == "Default Title") \
                    else "%s · %s" % (ptitle, vt)
                out.append({
                    "item_id": vn.get("id") or "",
                    "sku": vn.get("sku") or "",
                    "title": full,
                    "thumbnail": thumb,
                    "inventory": vn.get("inventoryQuantity") or 0,
                    "price": float(vn.get("price") or 0),
                })
        pi = data.get("pageInfo") or {}
        pages += 1
        if not pi.get("hasNextPage"):
            break
        cursor = pi.get("endCursor")
    return out


_SHOP_LOC = {}


def _shopify_location_id(shop: str, tok: str):
    """Primera location activa de la tienda (cacheada). Necesaria para fijar
    inventario con inventorySetQuantities."""
    if shop in _SHOP_LOC:
        return _SHOP_LOC[shop]
    if not tok:
        return None
    q = "query{locations(first:10){edges{node{id name isActive}}}}"
    try:
        import requests as _rq
        r = _rq.post("https://%s/admin/api/2025-01/graphql.json" % shop,
                     json={"query": q},
                     headers={"X-Shopify-Access-Token": tok}, timeout=15)
        if r.status_code != 200:
            return None
        edges = (((r.json().get("data") or {}).get("locations") or {})
                 .get("edges") or [])
        for e in edges:
            n = e.get("node") or {}
            if n.get("isActive"):
                _SHOP_LOC[shop] = n.get("id")
                return _SHOP_LOC[shop]
    except Exception:
        pass
    return None


def _shopify_set_inventory(shop: str, tok: str, inv_item: str, location: str,
                           cantidad: int, actual=None, dry: bool = False,
                           max_delta=None) -> dict:
    """Fija el inventario 'available' (valor ABSOLUTO → idempotente) de un
    inventoryItem en una location, vía inventorySetQuantities. Respeta max_delta."""
    c = int(cantidad)
    if max_delta is not None and actual is not None and abs(c - actual) > max_delta:
        return {"ok": False, "skip": True, "reason": "delta_guard",
                "inv_item": inv_item, "actual": actual, "target": c,
                "max_delta": max_delta}
    if dry:
        return {"ok": True, "dry_run": True, "shop": shop, "inv_item": inv_item,
                "actual": actual, "set": c}
    m = ("mutation($input:InventorySetQuantitiesInput!){"
         "inventorySetQuantities(input:$input){userErrors{field message}}}")
    variables = {"input": {"name": "available", "reason": "correction",
                           "ignoreCompareQuantity": True,
                           "quantities": [{"inventoryItemId": inv_item,
                                           "locationId": location,
                                           "quantity": c}]}}
    try:
        import requests as _rq
        r = _rq.post("https://%s/admin/api/2025-01/graphql.json" % shop,
                     json={"query": m, "variables": variables},
                     headers={"X-Shopify-Access-Token": tok}, timeout=20)
        if r.status_code != 200:
            return {"ok": False, "error": r.text[:200], "http": r.status_code,
                    "inv_item": inv_item}
        data = (r.json().get("data") or {}).get("inventorySetQuantities") or {}
        errs = data.get("userErrors") or []
        if errs:
            return {"ok": False, "error": errs, "inv_item": inv_item}
        return {"ok": True, "shop": shop, "inv_item": inv_item, "actual": actual,
                "set": c}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "inv_item": inv_item}


def _ml_active_pubs(product_id: int, include_paused_oos: bool = False) -> tuple:
    """(activas[{key,ventas}], excluidas[]) de ML para un producto (no-Full).
    Si include_paused_oos=True, también mete en 'activas' las publicaciones
    pausadas por falta de stock (sub_status out_of_stock) para que el escaneo
    las reactive; las pausadas por otra razón siguen excluidas."""
    links = db._sb_get("inventory_links?product_id=eq.%d&%sselect=ml_item_id,"
                       "ml_sold60,ml_logistic"
                       % (product_id, db._ml_only_filter())) or []
    activas, excl = [], []
    for l in links:
        iid = l.get("ml_item_id")
        if not iid:
            continue
        r = _ml_request("GET", "/items/%s?attributes=id,status,sub_status,"
                        "shipping,catalog_listing,user_product_id" % iid)
        st = lg = None; sub = []; up = ""; cat = False
        if r is not None and r.status_code == 200:
            jd = r.json(); st = jd.get("status")
            lg = (jd.get("shipping") or {}).get("logistic_type")
            sub = jd.get("sub_status") or []
            up = jd.get("user_product_id") or ""
            cat = bool(jd.get("catalog_listing"))
        if lg == "fulfillment":
            excl.append({"item_id": iid, "motivo": "full"})
        elif st == "active":
            activas.append({"key": iid, "ventas": int(l.get("ml_sold60") or 0),
                            "upid": up, "catalog": cat})
        elif include_paused_oos and st == "paused" and "out_of_stock" in sub:
            # agotada → entra al reparto para que el escritor la reactive
            activas.append({"key": iid, "ventas": int(l.get("ml_sold60") or 0),
                            "upid": up, "catalog": cat})
        else:
            excl.append({"item_id": iid, "motivo": st or "?"})
    return activas, excl


def _ml_kat_pubs(ext_ids: list, include_paused_oos: bool = False) -> list:
    """Publicaciones KAT con su user_product, para agrupar hermanas igual que en
    BOUN: comparten stock en ML, así que son UN grupo y se escriben una vez.
    Entran las activas y (si include_paused_oos) las agotadas; Full, cerradas y
    pausadas por otra razón no se llevan parte del reparto. Si ML no responde
    por una, se conserva como grupo propio (comportamiento anterior)."""
    info = {}
    for i in range(0, len(ext_ids), 20):
        r = _ml_request("GET", "/items?ids=%s&attributes=id,status,sub_status,"
                        "shipping,catalog_listing,user_product_id"
                        % ",".join(ext_ids[i:i + 20]), acct="kat")
        if r is None or r.status_code != 200:
            continue
        for e in (r.json() or []):
            b = e.get("body") or {}
            if e.get("code") == 200 and b.get("id"):
                info[b["id"]] = b
    out = []
    for iid in ext_ids:
        b = info.get(iid)
        if b is None or not b.get("status"):
            out.append({"key": iid, "ventas": 0, "upid": "", "catalog": False})
            continue
        if (b.get("shipping") or {}).get("logistic_type") == "fulfillment":
            continue
        agotada = (b["status"] == "paused"
                   and "out_of_stock" in (b.get("sub_status") or []))
        if b["status"] == "active" or (agotada and include_paused_oos):
            out.append({"key": iid, "ventas": 0,
                        "upid": b.get("user_product_id") or "",
                        "catalog": bool(b.get("catalog_listing"))})
    return out


def _reps_por_userproduct(pubs: list) -> list:
    """Agrupa publicaciones ML por user_product y devuelve UN representante por
    grupo: las que comparten upid comparten stock en ML, así que cuentan como UN
    solo grupo y se escriben UNA vez. Por grupo elige un representante
    ESCRIBIBLE (no-catálogo, mayor ventas) para mandarle el write por /items; ML
    propaga al resto del upid (incluida la de catálogo). Los grupos solo-catálogo
    igual reciben un rep (su write se saltará/bloqueará y se reporta)."""
    groups = {}
    for p in pubs:
        gk = p.get("upid") or ("__solo__:" + str(p.get("key")))
        groups.setdefault(gk, []).append(p)
    reps = []
    for gk, members in groups.items():
        escribibles = [x for x in members if not x.get("catalog")]
        pool = escribibles or members
        rep = max(pool, key=lambda x: int(x.get("ventas") or 0))
        reps.append({"key": rep["key"],
                     "ventas": sum(int(x.get("ventas") or 0) for x in members)})
    return reps


def _reparto_por_userproduct(disp: int, pubs: list) -> dict:
    """Reparte `disp` entre publicaciones ML agrupando por user_product.
    (Se mantiene por compatibilidad; el plan usa el pool ML unificado.)"""
    import sync as _sync
    return _sync.reparto(disp, _reps_por_userproduct(pubs))


def _compute_plan(codigo: str, disponible: int, reactivate: bool = False) -> dict:
    """Reparto del disponible entre las publicaciones activas de TODOS los
    canales, con un POOL ÚNICO: el inventario físico es uno solo, así que la
    suma de lo publicado en ML BOUN + ML KAT + Falabella + Shopify ×2 nunca
    supera el disponible. Si reactivate=True, ML incluye también las pausadas
    por falta de stock.
    REGLA TEMPORAL `ml_solo_bogota`: cuando está activa, MercadoLibre (ambas
    cuentas) no puede llevarse más de (disponible − Yopal); su parte del pool se
    capa a ese tope y el excedente no se reasigna."""
    import sync as _sync
    out = {}
    prows = db._sb_get("inventory_products?code=eq.%s&select=id,qty_yopal"
                       % _q_(codigo)) or []
    pid = prows[0]["id"] if prows else None
    disp_ml = disponible
    if prows and _ml_solo_bogota():
        if _combo_components(codigo):
            disp_ml = _combo_armable(codigo)[0]   # combo: solo armables en Bogotá
        else:
            disp_ml = max(0, disponible - int(prows[0].get("qty_yopal") or 0))
    # ── POOL ÚNICO DE INVENTARIO PARA TODOS LOS CANALES ──────────────────────
    # TODOS los canales (ML BOUN, ML KAT, Falabella y los 2 Shopify) venden del
    # MISMO inventario físico, así que NO puede dárseles el disponible completo a
    # cada uno por separado: eso publicaba varias veces las mismas unidades
    # (23-ago-2026: GD 018 GRIS, 247 en bodega → 247 ofertadas en ML BOUN + 247
    # en ML KAT = 494 comprables). Ahora se reparte UNA sola vez entre los grupos
    # de todos los canales y después se separa el plan por canal.
    # Las claves del reparto van prefijadas "canal|id" para que dos canales con
    # el mismo identificador (p. ej. un seller_sku de Falabella igual al código)
    # no se pisen entre sí.
    grupos = []

    def _add_grupos(canal, items):
        for it in items:
            grupos.append({"key": "%s|%s" % (canal, it["key"]),
                           "ventas": int(it.get("ventas") or 0)})

    # MercadoLibre BOUN (agrupado por user_product: las hermanas sincronizadas
    # comparten stock en ML, así que cuentan como UN grupo).
    ml_act, ml_excl = ([], [])
    if pid:
        ml_act, ml_excl = _ml_active_pubs(pid, include_paused_oos=reactivate)
    _add_grupos("mercadolibre", _reps_por_userproduct(ml_act))
    # MercadoLibre KAT (2ª cuenta): publicaciones MAPEADAS en inventory_links.
    kat_ids = []
    if pid and db.channel_supported():
        try:
            for _l in (db._sb_get(
                    "inventory_links?product_id=eq.%d&channel=eq.mercadolibre_kat"
                    "&select=ml_item_id" % pid) or []):
                _ext = (_l.get("ml_item_id") or "").strip()
                if _ext:
                    kat_ids.append(_ext)
        except Exception:
            pass
    _add_grupos("mercadolibre_kat",
                _reps_por_userproduct(_ml_kat_pubs(
                    sorted(set(kat_ids)), include_paused_oos=reactivate)))
    # Falabella: SKUs del CSV histórico + las publicaciones MAPEADAS en
    # inventory_links (sección Mapeo). Antes el reparto usaba SOLO el CSV
    # estático, así que una publicación de Falabella mapeada por Mapeo y que no
    # estuviera en el CSV (p. ej. PA001BAG-LILA) nunca recibía stock. Ahora se
    # unen ambas fuentes (dedup por seller_sku) para no dejar ninguna afuera.
    fal_skus = {f["seller_sku"] for f in _sync.falabella_skus(codigo)}
    if pid and db.channel_supported():
        try:
            for _l in (db._sb_get(
                    "inventory_links?product_id=eq.%d&channel=eq.falabella"
                    "&select=ml_item_id" % pid) or []):
                _ext = (_l.get("ml_item_id") or "").strip()
                if _ext:
                    fal_skus.add(_ext)
        except Exception:
            pass
    _add_grupos("falabella",
                [{"key": sk, "ventas": 0} for sk in sorted(fal_skus)])
    # Shopify ×2
    _shop_vs = {}
    for ckey, shop in _SHOPIFY_SHOPS.items():
        _shop_vs[ckey] = _shopify_variants_by_sku(shop, codigo)
        _add_grupos(ckey, _shop_vs[ckey])

    plan = _sync.reparto(disponible, grupos)

    # REGLA `ml_solo_bogota`: MercadoLibre (ambas cuentas) solo puede despachar
    # lo que hay en Bogotá, así que su parte del pool se capa a `disp_ml`. El
    # excedente NO se reasigna a los otros canales (criterio conservador: mejor
    # publicar de menos que arriesgar una sobreventa).
    if disp_ml < disponible:
        _mlk = [k for k in plan
                if k.startswith("mercadolibre|") or k.startswith("mercadolibre_kat|")]
        _exceso = sum(plan[k] for k in _mlk) - disp_ml
        for k in sorted(_mlk, key=lambda x: -plan[x]):
            if _exceso <= 0:
                break
            _quita = min(plan[k], _exceso)
            plan[k] -= _quita
            _exceso -= _quita

    def _plan_de(canal):
        _pref = canal + "|"
        return {k[len(_pref):]: v for k, v in plan.items() if k.startswith(_pref)}

    _rep_ml = _plan_de("mercadolibre")
    if min(disponible, disp_ml) <= 0:
        # Sin unidades: las PAUSADAS también se llevan a 0 (antes quedaban fuera
        # del plan y conservaban unidades que ya no existen; caso lila, dic-2026).
        for _e in ml_excl:
            if _e.get("motivo") == "paused":
                _rep_ml.setdefault(_e["item_id"], 0)
    out["mercadolibre"] = {"reparto": _rep_ml, "excluidas": ml_excl}
    _rep_kat = _plan_de("mercadolibre_kat")
    if min(disponible, disp_ml) <= 0:
        for _k in kat_ids:          # el escritor salta Full, cerradas y las ya en 0
            _rep_kat.setdefault(_k, 0)
    out["mercadolibre_kat"] = {"reparto": _rep_kat}
    out["falabella"] = {"reparto": _plan_de("falabella")}
    for ckey in _SHOPIFY_SHOPS:
        out[ckey] = {"reparto": _plan_de(ckey),
                     "variantes": len(_shop_vs.get(ckey) or [])}
    return out


def _q_(v):
    import urllib.parse as _u
    return _u.quote(str(v), safe="")


def _ds_disp(codigo: str):
    """Disponible de un código DROPSHIPPING (stock del proveedor − colchón), o
    None si el código usa las bodegas propias. Nunca rompe el motor."""
    try:
        return dropship.disp_for(codigo)
    except Exception:
        return None


def _ds_sin_control(codigo: str) -> bool:
    """Dropshipping De Rocha sin stock leído: el motor no descuenta bodegas ni
    escribe stock en sus publicaciones (aunque estén vinculadas)."""
    try:
        return bool(dropship.sin_control(codigo))
    except Exception:
        return False


def _pending_cola(codigo: str) -> int:
    rows = db._sb_get("cola_bodega?codigo_boun=eq.%s&estado=eq.pendiente&"
                      "select=cantidad" % _q_(codigo)) or []
    return sum(int(r.get("cantidad") or 0) for r in rows)


# ── COMBOS (kits) ────────────────────────────────────────────────────────────
# Un combo es un producto publicado cuyo stock se calcula de sus componentes y
# que, al venderse, descuenta del inventario los productos que lo componen.
# Definición guardada como JSON en el setting `combos_def`:
#   {"PACK-DUO": [{"codigo": "PA002", "cant": 1}, {"codigo": "PA003", "cant": 1}]}

def _combos_def() -> dict:
    raw = db.get_setting("combos_def", "")
    if not raw:
        return {}
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _combo_components(codigo: str):
    """[{codigo, cant}, …] de un combo, o None si el código NO es un combo."""
    c = _combos_def().get(codigo)
    return c if (isinstance(c, list) and c) else None


def _combo_armable(codigo: str):
    """(armables_en_Bogotá, armables_en_Yopal). Un combo se arma con componentes
    de UNA sola bodega → se calcula el mínimo por bodega (no se mezclan)."""
    comps = _combo_components(codigo)
    if not comps:
        return (0, 0)
    bb = yy = None
    for comp in comps:
        ccod = str(comp.get("codigo") or "").strip()
        cq = max(1, int(comp.get("cant") or 1))
        if not ccod:
            continue
        rows = db._sb_get("inventory_products?code=eq.%s&select=qty_bogota,"
                          "qty_yopal" % _q_(ccod)) or []
        if not rows:
            return (0, 0)   # falta un componente → no se puede armar en ninguna
        b = int(rows[0].get("qty_bogota") or 0) // cq
        y = int(rows[0].get("qty_yopal") or 0) // cq
        bb = b if bb is None else min(bb, b)
        yy = y if yy is None else min(yy, y)
    return (max(0, bb or 0), max(0, yy or 0))


def _combo_disponible(codigo: str) -> int:
    """Total de combos armables = armables en Bogotá + armables en Yopal (cada
    combo se arma con componentes de una sola bodega; no se mezclan bodegas)."""
    b, y = _combo_armable(codigo)
    return b + y


def _sync_apply_channels() -> set:
    """Lista blanca de canales habilitados para ESCRITURA real. Separada de
    `sync_enabled` (que solo controla la ingesta de ventas). Vacío = nadie
    escribe → DRY-RUN puro. Ej.: setting `sync_apply_channels='mercadolibre'`.
    Kill-switch = vaciar el setting. Acepta coma o punto y coma."""
    raw = (db.get_setting("sync_apply_channels", "")
           or os.environ.get("SYNC_APPLY_CHANNELS", ""))
    return {c.strip() for c in raw.replace(";", ",").split(",") if c.strip()}


def _sync_apply_max_delta():
    """Tope de salto absoluto por publicación (guardia anti-cálculo-raro).
    setting `sync_apply_max_delta` o env SYNC_APPLY_MAX_DELTA. 0/vacío = sin tope."""
    try:
        v = int(db.get_setting("sync_apply_max_delta", "")
                or os.environ.get("SYNC_APPLY_MAX_DELTA", "") or "0")
        return v if v > 0 else None
    except Exception:
        return None


def _apply_plan(codigo: str, plan: dict, order_id: str = "",
                dry: bool = False, force=None, ignore_delta: bool = False,
                reactivate: bool = False) -> dict:
    """Aplica el plan de reparto SOLO a los canales en la lista blanca
    (`_sync_apply_channels`), o a `force` si se pasa (para previsualizar).

    - Hoy implementa MercadoLibre (escritor probado, valor absoluto =
      idempotente). Falabella/Shopify quedan listos para sumarse después.
    - Cada escritura se audita best-effort en la tabla `sync_aplicacion`
      (si no existe aún, `_sb_post` falla en silencio y no rompe el flujo).
    - `dry=True` calcula y devuelve lo que escribiría, sin enviar nada.
    - `ignore_delta=True` desactiva el tope de salto (lo usa el escaneo de
      reconciliación para poder rellenar agotadas grandes 0→N).
    """
    permitidos = set(force) if force else _sync_apply_channels()
    max_delta = None if ignore_delta else _sync_apply_max_delta()
    out = {"permitidos": sorted(permitidos), "dry": dry, "canales": {}}
    # Guardia central: un código dropshipping SIN CONTROL nunca recibe
    # escrituras de stock (cubre ventas, ingresos de bodega, ajustes y scan).
    if _ds_sin_control(codigo):
        out["saltado"] = "ds_sin_control"
        return out
    if not permitidos:
        return out  # nadie habilitado → no escribe (DRY-RUN puro)
    # ── MercadoLibre ──────────────────────────────────────────────────────────
    if "mercadolibre" in permitidos:
        ml_res = []
        reparto = (plan.get("mercadolibre", {}) or {}).get("reparto", {}) or {}
        for item_id, cant in reparto.items():
            r = _ml_set_stock_one(str(item_id), int(cant), dry=dry,
                                  max_delta=max_delta, reactivate=reactivate)
            ml_res.append(r)
            if not dry:
                _safe(db._sb_post, "sync_aplicacion", {
                    "codigo_boun": codigo, "canal": "mercadolibre",
                    "ref": str(item_id), "order_id": str(order_id),
                    "actual": r.get("actual"), "objetivo": r.get("set"),
                    "ok": bool(r.get("ok")),
                    "detalle": str(r.get("reason") or r.get("error") or "")[:200]})
        out["canales"]["mercadolibre"] = ml_res
    # ── MercadoLibre KAT (2ª cuenta, token ml_kat_*) ─────────────────────────
    if "mercadolibre_kat" in permitidos:
        mlk_res = []
        reparto = (plan.get("mercadolibre_kat", {}) or {}).get("reparto", {}) or {}
        for item_id, cant in reparto.items():
            r = _ml_set_stock_one(str(item_id), int(cant), dry=dry,
                                  max_delta=max_delta, reactivate=reactivate,
                                  acct="kat")
            mlk_res.append(r)
            if not dry:
                _safe(db._sb_post, "sync_aplicacion", {
                    "codigo_boun": codigo, "canal": "mercadolibre_kat",
                    "ref": str(item_id), "order_id": str(order_id),
                    "actual": r.get("actual"), "objetivo": r.get("set"),
                    "ok": bool(r.get("ok")),
                    "detalle": str(r.get("reason") or r.get("error") or "")[:200]})
        out["canales"]["mercadolibre_kat"] = mlk_res
    # ── Falabella ─────────────────────────────────────────────────────────────
    # fb.set_stock fija el valor absoluto (ProductUpdate) y _post ya reintenta los
    # 503/429 con backoff. No hay snapshot barato del stock actual → sin delta_guard.
    if "falabella" in permitidos:
        import falabella as fb
        fal_res = []
        reparto = (plan.get("falabella", {}) or {}).get("reparto", {}) or {}
        for sku, cant in reparto.items():
            try:
                if dry:
                    r = {"ok": True, "dry_run": True, "sku": sku, "set": int(cant)}
                else:
                    resp = fb.set_stock(sku, int(cant), dry=False)
                    r = {"ok": True, "sku": sku, "set": int(cant), "respuesta": resp}
            except Exception as e:
                r = {"ok": False, "sku": sku, "set": int(cant),
                     "error": str(e)[:200]}
            fal_res.append(r)
            if not dry:
                _safe(db._sb_post, "sync_aplicacion", {
                    "codigo_boun": codigo, "canal": "falabella", "ref": str(sku),
                    "order_id": str(order_id), "actual": None,
                    "objetivo": int(cant), "ok": bool(r.get("ok")),
                    "detalle": str(r.get("error") or "")[:200]})
        out["canales"]["falabella"] = fal_res
    # ── Shopify (BOUN y/o KAT) ────────────────────────────────────────────────
    for ckey in ("shopify_boun", "shopify_kat"):
        if ckey not in permitidos:
            continue
        shop = _SHOPIFY_SHOPS[ckey]
        tok = db.get_setting("shopify_token::%s" % shop, "")
        loc = _shopify_location_id(shop, tok)
        vmap = {v["key"]: v for v in _shopify_variants_by_sku(shop, codigo)}
        sh_res = []
        reparto = (plan.get(ckey, {}) or {}).get("reparto", {}) or {}
        for vid, cant in reparto.items():
            v = vmap.get(vid) or {}
            inv = v.get("inv_item")
            if not inv or not loc:
                r = {"ok": False, "skip": True,
                     "reason": "sin_inv_item_o_location", "ref": vid}
            else:
                r = _shopify_set_inventory(shop, tok, inv, loc, int(cant),
                                           actual=v.get("actual"), dry=dry,
                                           max_delta=max_delta)
                r["ref"] = vid
            sh_res.append(r)
            if not dry:
                _safe(db._sb_post, "sync_aplicacion", {
                    "codigo_boun": codigo, "canal": ckey, "ref": str(vid),
                    "order_id": str(order_id), "actual": v.get("actual"),
                    "objetivo": int(cant), "ok": bool(r.get("ok")),
                    "detalle": str(r.get("reason") or r.get("error") or "")[:200]})
        out["canales"][ckey] = sh_res
    return out


def _descontar_una(canal, order_id, p, cantidad, es_full, es_flex=False):
    """Registra la venta de UN producto y asigna/descuenta bodega (misma lógica
    del motor: Full / Flex Medellín / regla ML-Bogotá / ambas→pendiente /
    una→auto / sin stock).
    Devuelve (asignado, bog, yop) con las bodegas ya actualizadas en memoria.
    Flex (es_flex): la venta salió por Mercado Envíos Flex → SIEMPRE la despacha
    la bodega de Bogotá (regla de Sebastián, 29-dic-2026). Sin unidades en
    Bogotá queda PENDIENTE; nunca sale de Yopal. Los DS (De Rocha) no llegan
    aquí: los despacha el proveedor (ver _process_sale)."""
    pid = p["id"]
    codigo = p.get("code")
    bog = int(p.get("qty_bogota") or 0)
    yop = int(p.get("qty_yopal") or 0)
    mov = db._sb_post("movimiento_stock", {
        "codigo_boun": codigo, "delta": -cantidad,
        "motivo": "venta_%s%s" % (canal, "_full" if es_full else
                                  ("_flex" if es_flex else "")),
        "canal": canal, "order_id": str(order_id)})
    cola = {"movimiento_id": (mov or {}).get("id"), "codigo_boun": codigo,
            "nombre": p.get("name"), "cantidad": cantidad,
            "canal": canal, "order_id": str(order_id)}
    if es_full is True:
        cola.update({"estado": "full"})
        db._sb_post("cola_bodega", cola)
        asignado = "full"
    elif es_flex is True:
        # Flex → siempre Bogotá; si no hay, PENDIENTE (el humano decide).
        if bog > 0:
            bog = max(0, bog - cantidad)
            db._sb_patch("inventory_products", "id=eq.%d" % pid,
                         {"qty_bogota": bog})
            db._sb_post("movimiento_stock", {
                "codigo_boun": codigo, "delta": -cantidad,
                "motivo": "asignacion_bodega_bogota_flex", "canal": canal,
                "order_id": str(order_id)})
            cola.update({"estado": "confirmado", "bodega_asignada": "bogota",
                         "auto": True})
            db._sb_post("cola_bodega", cola)
            asignado = "bogota(auto-flex)"
        else:
            cola.update({"estado": "pendiente"})
            db._sb_post("cola_bodega", cola)
            asignado = "pendiente(flex_sin_stock)"
    elif canal in ("mercadolibre", "ml", "ml_kat") and _ml_solo_bogota() \
            and bog > 0:
        bog = max(0, bog - cantidad)
        db._sb_patch("inventory_products", "id=eq.%d" % pid, {"qty_bogota": bog})
        db._sb_post("movimiento_stock", {
            "codigo_boun": codigo, "delta": -cantidad,
            "motivo": "asignacion_bodega_bogota_ml", "canal": canal,
            "order_id": str(order_id)})
        cola.update({"estado": "confirmado", "bodega_asignada": "bogota",
                     "auto": True})
        db._sb_post("cola_bodega", cola)
        asignado = "bogota(auto-ml)"
    elif bog > 0 and yop > 0:
        cola.update({"estado": "pendiente"})
        db._sb_post("cola_bodega", cola)
        asignado = "pendiente"
    elif bog > 0:
        bog = max(0, bog - cantidad)
        db._sb_patch("inventory_products", "id=eq.%d" % pid, {"qty_bogota": bog})
        db._sb_post("movimiento_stock", {
            "codigo_boun": codigo, "delta": -cantidad,
            "motivo": "asignacion_bodega_bogota", "canal": canal,
            "order_id": str(order_id)})
        cola.update({"estado": "confirmado", "bodega_asignada": "bogota",
                     "auto": True})
        db._sb_post("cola_bodega", cola)
        asignado = "bogota(auto)"
    elif yop > 0:
        yop = max(0, yop - cantidad)
        db._sb_patch("inventory_products", "id=eq.%d" % pid, {"qty_yopal": yop})
        db._sb_post("movimiento_stock", {
            "codigo_boun": codigo, "delta": -cantidad,
            "motivo": "asignacion_bodega_yopal", "canal": canal,
            "order_id": str(order_id)})
        cola.update({"estado": "confirmado", "bodega_asignada": "yopal",
                     "auto": True})
        db._sb_post("cola_bodega", cola)
        asignado = "yopal(auto)"
    else:
        cola.update({"estado": "pendiente"})
        db._sb_post("cola_bodega", cola)
        asignado = "pendiente(sin stock)"
    return asignado, bog, yop


def _propagar(codigo, disp, order_id):
    """Calcula el plan para un código y lo aplica a sus canales (lista blanca)."""
    plan = _compute_plan(codigo, disp)
    aplicado = _apply_plan(codigo, plan, order_id=order_id)
    return plan, aplicado


def _combo_vender(canal, order_id, codigo, cantidad, es_full, es_flex=False):
    """Venta de un COMBO: descuenta sus componentes desde la MISMA bodega (un
    combo solo se arma si todos sus componentes están juntos). Decide cuántos
    salen de Bogotá y cuántos de Yopal; descuenta y propaga cada componente y el
    propio combo (= armables totales).
    Flex (es_flex): el combo salió por Flex → sus componentes se descuentan
    SIEMPRE de Bogotá. Si no alcanza, el faltante queda sin descontar
    (sobreventa reportada); no se toca Yopal."""
    comps = _combo_components(codigo) or []
    items = []
    for comp in comps:
        ccod = str(comp.get("codigo") or "").strip()
        cq = max(1, int(comp.get("cant") or 1))
        rows = db._sb_get("inventory_products?code=eq.%s&select=id,code,name,"
                          "qty_bogota,qty_yopal,qty_flex_med" % _q_(ccod)) or []
        items.append({"codigo": ccod, "cant": cq,
                      "row": (rows[0] if rows else None)})
    # ── Decidir de qué bodega(s) sale el combo (componentes de la MISMA) ──────
    plan_bog = plan_yop = 0
    if es_full is not True:
        def _cap(wh):
            best = None
            for it in items:
                if not it["row"]:
                    return 0
                mk = int(it["row"].get(wh) or 0) // it["cant"]
                best = mk if best is None else min(best, mk)
            return max(0, best or 0)
        cap_bog = _cap("qty_bogota")
        # Flex sale siempre de Bogotá, nunca de Yopal.
        cap_yop = 0 if (es_flex is True
                        or (canal in ("mercadolibre", "ml", "ml_kat")
                            and _ml_solo_bogota())) else _cap("qty_yopal")
        if cap_bog >= cantidad:           # cabe todo en Bogotá
            plan_bog = cantidad
        elif cap_yop >= cantidad:         # cabe todo en Yopal
            plan_yop = cantidad
        else:                             # ninguna sola alcanza → divide lo posible
            plan_bog = min(cantidad, cap_bog)
            plan_yop = min(cantidad - plan_bog, cap_yop)
    faltante = cantidad - (plan_bog + plan_yop)  # >0 = sobreventa (no había stock junto)
    # ── Descontar cada componente de la(s) bodega(s) decidida(s) ─────────────
    res_comp = []
    for it in items:
        ccod = it["codigo"]; cq = it["cant"]; row = it["row"]; ccant = cantidad * cq
        if not row:
            res_comp.append({"componente": ccod, "skip": True,
                             "motivo": "no_en_inventario"})
            continue
        pid = row["id"]
        db._sb_post("movimiento_stock", {
            "codigo_boun": ccod, "delta": -ccant,
            "motivo": "venta_combo_%s" % canal, "canal": canal,
            "order_id": str(order_id)})
        if es_full is True:
            res_comp.append({"componente": ccod, "cantidad": ccant, "bodega": "full"})
            continue
        nb = int(row.get("qty_bogota") or 0); ny = int(row.get("qty_yopal") or 0)
        from_bog = plan_bog * cq; from_yop = plan_yop * cq
        if from_bog:
            nb = max(0, nb - from_bog)
            db._sb_patch("inventory_products", "id=eq.%d" % pid, {"qty_bogota": nb})
            db._sb_post("movimiento_stock", {
                "codigo_boun": ccod, "delta": -from_bog,
                "motivo": "asignacion_bodega_bogota_combo", "canal": canal,
                "order_id": str(order_id)})
        if from_yop:
            ny = max(0, ny - from_yop)
            db._sb_patch("inventory_products", "id=eq.%d" % pid, {"qty_yopal": ny})
            db._sb_post("movimiento_stock", {
                "codigo_boun": ccod, "delta": -from_yop,
                "motivo": "asignacion_bodega_yopal_combo", "canal": canal,
                "order_id": str(order_id)})
        cdisp = max(0, nb + ny - _pending_cola(ccod))
        _propagar(ccod, cdisp, order_id)
        res_comp.append({"componente": ccod, "cantidad": ccant,
                         "bogota": from_bog, "yopal": from_yop, "disponible": cdisp})
    db._sb_post("movimiento_stock", {
        "codigo_boun": codigo, "delta": -cantidad,
        "motivo": "venta_combo_%s" % canal, "canal": canal,
        "order_id": str(order_id)})
    combo_disp = _combo_disponible(codigo)
    plan, aplicado = _propagar(codigo, combo_disp, order_id)
    return {"codigo": codigo, "combo": True, "cantidad": cantidad,
            "componentes": res_comp, "disponible_combo": combo_disp,
            "reparto_bodega": {"bogota": plan_bog, "yopal": plan_yop,
                               "faltante": max(0, faltante)},
            "plan": plan, "aplicado": aplicado}


def _process_sale(canal: str, order_id: str, items: list,
                  payload=None) -> dict:
    """Pipeline (DRY-RUN): idempotencia → descuento central (cola_bodega) →
    recalcula disponible → plan de reparto a los 4 canales. NO escribe en
    los canales. items = [(codigo_boun, cantidad), …]. Si el código vendido es
    un COMBO, descuenta sus componentes en vez de la bodega del combo."""
    import datetime as _dt
    ev = db._sb_get("evento_venta?canal=eq.%s&order_id=eq.%s&select=id,estado"
                    % (_q_(canal), _q_(order_id))) or []
    # idempotencia: si ya está procesado o en curso, no volver a descontar
    if ev and ev[0].get("estado") in ("procesado", "procesando"):
        return {"ok": True, "idempotente": True, "canal": canal,
                "order_id": order_id, "estado": ev[0].get("estado")}
    if not ev:
        db._sb_post("evento_venta", {"canal": canal, "order_id": str(order_id),
                                     "estado": "procesando", "payload": payload})
    else:
        db._sb_patch("evento_venta", "canal=eq.%s&order_id=eq.%s"
                     % (_q_(canal), _q_(order_id)), {"estado": "procesando"})
    resultados = []
    for raw in items:
        # items: (codigo, cantidad), (codigo, cantidad, es_full) o
        # (codigo, cantidad, es_full, es_flex). es_full=True cuando el envío
        # salió de Full (ML logistic_type=fulfillment); es_flex=True cuando salió
        # por Mercado Envíos Flex (logistic_type=self_service) → Bogotá.
        # None/False = desconocido → se decide por stock de bodega.
        codigo, cantidad = raw[0], int(raw[1])
        es_full = raw[2] if len(raw) >= 3 else None
        es_flex = bool(raw[3]) if len(raw) >= 4 else False
        # COMBO: descuenta sus componentes en vez de la bodega del propio combo.
        if _combo_components(codigo):
            resultados.append(_combo_vender(canal, order_id, codigo, cantidad,
                                            es_full, es_flex))
            continue
        prows = db._sb_get("inventory_products?code=eq.%s&select=id,code,name,"
                           "qty_bogota,qty_yopal,qty_flex_med" % _q_(codigo)) or []
        if not prows:
            resultados.append({"codigo": codigo, "skip": True,
                               "motivo": "no_en_inventario_central"})
            continue
        # DROPSHIPPING SIN CONTROL (De Rocha sin stock leído): solo se registra
        # el movimiento; no se tocan bodegas ni se propaga stock a canales.
        if _ds_sin_control(codigo):
            db._sb_post("movimiento_stock", {
                "codigo_boun": codigo, "delta": -cantidad,
                "motivo": "venta_%s_dropship_sin_control" % canal,
                "canal": canal, "order_id": str(order_id)})
            resultados.append({"codigo": codigo, "cantidad": cantidad,
                               "es_full": bool(es_full), "es_flex": es_flex,
                               "bodega": "dropship_sin_control",
                               "skip": True, "motivo": "ds_sin_control"})
            continue
        # DROPSHIPPING: el producto está en la bodega del proveedor (no en las
        # de BOUN). No se toca Bogotá/Yopal/Flex Medellín: se registra el
        # movimiento, se baja el espejo del stock del proveedor y se propaga el
        # nuevo disponible (stock proveedor − colchón).
        if _ds_disp(codigo) is not None:
            db._sb_post("movimiento_stock", {
                "codigo_boun": codigo, "delta": -cantidad,
                "motivo": "venta_%s_dropship" % canal, "canal": canal,
                "order_id": str(order_id)})
            disp = dropship.on_sale(codigo, cantidad) or 0
            plan, aplicado = _propagar(codigo, disp, order_id)
            resultados.append({"codigo": codigo, "cantidad": cantidad,
                               "es_full": bool(es_full), "es_flex": es_flex,
                               "bodega": "dropship",
                               "disponible_tras_venta": disp,
                               "plan": plan, "aplicado": aplicado})
            continue
        # Descuento de bodega + registro (helper reutilizable, también para combos)
        asignado, bog, yop = _descontar_una(canal, order_id, prows[0], cantidad,
                                            es_full, es_flex)
        disp = max(0, bog + yop - _pending_cola(codigo))
        # Propagación a canales: escribe SOLO los de la lista blanca (si vacía,
        # sigue en DRY-RUN).
        plan, aplicado = _propagar(codigo, disp, order_id)
        resultados.append({"codigo": codigo, "cantidad": cantidad,
                           "es_full": bool(es_full), "es_flex": es_flex,
                           "bodega": asignado,
                           "disponible_tras_venta": disp,
                           "plan": plan, "aplicado": aplicado})
    db._sb_patch("evento_venta", "canal=eq.%s&order_id=eq.%s"
                 % (_q_(canal), _q_(order_id)),
                 {"estado": "procesado",
                  "procesado_at": _dt.datetime.now(
                      _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return {"ok": True, "dry_run": not bool(_sync_apply_channels()),
            "canal": canal, "order_id": order_id, "resultados": resultados}


def _sync_enabled() -> bool:
    """Interruptor maestro de la ingestión automática (poller + webhooks).
    Apagado por defecto: el motor queda desplegado pero no procesa ventas reales
    hasta activarlo (setting sync_enabled=1). /api/sync/simular siempre funciona."""
    return (db.get_setting("sync_enabled", "") == "1"
            or os.environ.get("SYNC_ENABLED", "") == "1")


def _ml_code_for_item(item_id: str) -> str:
    """código BOUN de una publicación ML (vía inventory_links → product code)."""
    links = db._sb_get("inventory_links?ml_item_id=eq.%s&%sselect=product_id"
                       % (_q_(item_id), db._ml_only_filter())) or []
    if not links:
        return ""
    p = db._sb_get("inventory_products?id=eq.%d&select=code"
                   % links[0]["product_id"]) or []
    return p[0]["code"] if p else ""


def _ml_kat_code_for_item(item_id: str) -> str:
    """código BOUN de una publicación de la 2ª cuenta ML (KAT), vía
    inventory_links channel=mercadolibre_kat."""
    links = db._sb_get("inventory_links?ml_item_id=eq.%s&channel=eq."
                       "mercadolibre_kat&select=product_id" % _q_(item_id)) or []
    if not links:
        return ""
    p = db._sb_get("inventory_products?id=eq.%d&select=code"
                   % links[0]["product_id"]) or []
    return p[0]["code"] if p else ""


def _ml_item_full(item_id: str) -> bool:
    """¿La publicación ML vendida es Full? Usa el logistic_type guardado en
    inventory_links (=fulfillment). Si no hay dato, asume que NO (la lógica de
    bodega decide)."""
    links = db._sb_get("inventory_links?ml_item_id=eq.%s&%sselect=ml_logistic"
                       % (_q_(item_id), db._ml_only_filter())) or []
    return bool(links) and (links[0].get("ml_logistic") == "fulfillment")


def _ml_order_logistic(order: dict, acct: str = "boun") -> str:
    """logistic_type REAL del envío de una orden ML (nivel orden, no listing).
    'fulfillment' = Full · 'self_service' = Flex · 'xd_drop_off'/'cross_docking'
    = correo/colecta. Lee shipping.logistic_type y, si no viene, consulta el
    envío por su id (con el token de la cuenta `acct`). '' si no se determina."""
    sh = order.get("shipping") or {}
    lt = sh.get("logistic_type")
    if lt:
        return lt
    sid = sh.get("id")
    if sid:
        for intento in range(2):     # un fallo pasajero no debe perder el dato
            try:
                r = _ml_request("GET", "/shipments/%s" % sid, acct=acct)
                if r is not None and r.status_code == 200:
                    lt = (r.json() or {}).get("logistic_type") or ""
                    if lt:
                        return lt
            except Exception:
                pass
            if intento == 0:
                time.sleep(2)
    return ""


def _ml_order_flags(order: dict):
    """(es_full, es_flex) según el logistic_type real del envío de la orden.
    es_full es None cuando ML no informa el envío (decide la publicación)."""
    lt = _ml_order_logistic(order)
    if not lt:
        return None, False
    return (lt == "fulfillment"), (lt == "self_service")


def _ml_venta_full(orden_full, item_id: str) -> bool:
    """¿La venta salió de Full? Manda el envío REAL de la orden: una publicación
    Full con Flex activo también vende por Flex, y esa unidad sale de bodega.
    Solo si ML no informó el envío se usa el tipo de la publicación."""
    return _ml_item_full(item_id) if orden_full is None else bool(orden_full)


def _ml_kat_order_flags(order: dict):
    """(es_full, es_flex) de una orden de la 2ª cuenta ML (KAT)."""
    lt = _ml_order_logistic(order, acct="kat")
    return (lt == "fulfillment"), (lt == "self_service")


def _process_async(canal, order_id, items, payload=None):
    threading.Thread(target=lambda: _safe(_process_sale, canal, order_id,
                                          items, payload), daemon=True).start()


def _safe(fn, *a, **k):
    try:
        fn(*a, **k)
    except Exception:
        pass


# ── Webhooks (responden 200 rápido; el pipeline corre en hilo) ───────────────

@app.post("/webhooks/shopify/{tienda}")
async def webhook_shopify(tienda: str, request: Request):
    shop = _SHOPIFY_SHOPS.get("shopify_%s" % tienda)
    if not shop:
        return Response(status_code=404)
    _cid, sec = _shopify_app_creds(shop)
    raw = await request.body()
    given = request.headers.get("x-shopify-hmac-sha256", "")
    calc = base64.b64encode(
        _hmac.new(sec.encode(), raw, _hashlib.sha256).digest()).decode()
    if not (sec and given and _hmac.compare_digest(calc, given)):
        return Response(status_code=401)
    try:
        data = json.loads(raw or b"{}")
        oid = str(data.get("id") or data.get("order_id") or "")
        items = [((li.get("sku") or "").strip(), int(li.get("quantity") or 0))
                 for li in data.get("line_items", [])
                 if (li.get("sku") or "").strip() and li.get("quantity")]
        if oid and items and _sync_enabled():
            _process_async("shopify_%s" % tienda, oid, items,
                           {"webhook": "shopify"})
    except Exception:
        pass
    return Response(status_code=200)


@app.post("/webhooks/mercadolibre")
async def webhook_ml(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    resource = data.get("resource", "") or ""
    # solo órdenes. La notificación trae user_id → distingue cuenta BOUN vs KAT.
    if "/orders/" in resource and _sync_enabled():
        oid = resource.rstrip("/").split("/")[-1]
        notif_uid = str(data.get("user_id") or "")
        kat_uid = db.get_setting("ml_kat_user_id", "")
        es_kat = bool(kat_uid) and notif_uid == str(kat_uid)

        def _work():
            if es_kat:
                r = _ml_request("GET", "/orders/%s" % oid, acct="kat")
                if not r or r.status_code != 200:
                    return
                order = r.json()
                es_full, es_flex = _ml_kat_order_flags(order)
                agg = {}
                for oi in order.get("order_items", []):
                    iid = (oi.get("item") or {}).get("id")
                    qty = int(oi.get("quantity") or 0)
                    code = _ml_kat_code_for_item(iid) if iid else ""
                    if code and qty:
                        k = (code, es_full)
                        agg[k] = agg.get(k, 0) + qty
                items = [(c, q, f, es_flex) for (c, f), q in agg.items()]
                if items:
                    _safe(_process_sale, "ml_kat", oid, items,
                          {"webhook": "ml_kat"})
                return
            r = _ml_request("GET", "/orders/%s" % oid)
            if not r or r.status_code != 200:
                return
            order = r.json()
            of, es_flex = _ml_order_flags(order)   # nivel orden (envío real)
            agg = {}
            for oi in order.get("order_items", []):
                iid = (oi.get("item") or {}).get("id")
                qty = int(oi.get("quantity") or 0)
                code = _ml_code_for_item(iid) if iid else ""
                if code and qty:
                    k = (code, _ml_venta_full(of, iid))
                    agg[k] = agg.get(k, 0) + qty
            items = [(c, q, f, es_flex) for (c, f), q in agg.items()]
            if items:
                _safe(_process_sale, "ml", oid, items, {"webhook": "ml"})
        threading.Thread(target=_work, daemon=True).start()
    return Response(status_code=200)


# ── Webhook Wompi → crea el pedido en Shopify (conciliación) ─────────────────
# Wompi NO tiene app nativa de Shopify: cuando un cliente paga por Wompi en el
# checkout de la tienda, Shopify NO crea el pedido (queda como carrito
# abandonado) y el dinero entra sin registro → venta perdida silenciosa.
# Este webhook recibe el evento de pago APROBADO de Wompi, busca el carrito
# abandonado que coincide por email + monto y crea el pedido PAGADO por la
# Admin API (equivale a hacerlo a mano). Idempotente por id de transacción.

def _wompi_secret() -> str:
    # .strip() OBLIGATORIO: el valor pegado en Render traía un caracter
    # invisible (45 chars vs 44 reales del secreto Wompi) y tumbó la firma
    # de TODOS los eventos con 401 (ventas de Angela y Laura, jul-2026).
    return (db.get_setting("wompi_events_secret", "")
            or os.environ.get("WOMPI_EVENTS_SECRET", "")).strip()


def _wompi_verify(body: dict, secret: str) -> bool:
    """Valida el checksum del evento Wompi: SHA256 de la concatenación de los
    valores de signature.properties (en orden) + timestamp + secret."""
    try:
        sig = body.get("signature") or {}
        props = sig.get("properties") or []
        given = str(sig.get("checksum") or "").strip()
        if not (secret and props and given):
            return False
        parts = []
        for path in props:
            cur = body.get("data") or {}
            for key in str(path).split("."):
                cur = cur.get(key) if isinstance(cur, dict) else None
            parts.append("" if cur is None else str(cur))
        ts = body.get("timestamp")
        raw = "".join(parts) + ("" if ts is None else str(ts)) + secret
        calc = _hashlib.sha256(raw.encode()).hexdigest()
        return _hmac.compare_digest(calc.lower(), given.lower())
    except Exception:
        return False


def _wompi_match_checkout(checkouts: list, email: str, amount_cop: float):
    """Del listado de carritos abandonados Shopify, devuelve el MÁS RECIENTE
    que coincide por email (case-insensitive) y total == amount_cop (±1 COP)."""
    email = (email or "").strip().lower()
    best = None
    for c in checkouts or []:
        cem = (c.get("email") or (c.get("customer") or {}).get("email") or "")
        if email and cem.strip().lower() != email:
            continue
        try:
            tot = float(c.get("total_price") or 0)
        except Exception:
            tot = 0.0
        if abs(tot - amount_cop) > 1.0:
            continue
        ca = c.get("created_at") or ""
        if best is None or ca > (best.get("created_at") or ""):
            best = c
    return best


def _shopify_gql(shop: str, token: str, query: str, variables: dict = None):
    import requests as _rq
    r = _rq.post("https://%s/admin/api/2025-01/graphql.json" % shop,
                 headers={"X-Shopify-Access-Token": token,
                          "Content-Type": "application/json"},
                 json={"query": query, "variables": variables or {}}, timeout=25)
    if r.status_code != 200:
        raise Exception("gql HTTP %d" % r.status_code)
    j = r.json()
    if j.get("errors"):
        raise Exception("gql errors: %s" % str(j["errors"])[:200])
    return j.get("data") or {}


def _norm_gql_checkout(node: dict) -> dict:
    """Normaliza un AbandonedCheckout de GraphQL al MISMO shape que usaba la
    REST /checkouts.json (para que _wompi_match_checkout y
    _shopify_create_paid_order sigan funcionando sin cambios)."""
    lis = []
    for e in ((node.get("lineItems") or {}).get("edges") or []):
        n = e.get("node") or {}
        vid = ((n.get("variant") or {}).get("legacyResourceId"))
        if vid:
            try:
                vid = int(vid)
            except Exception:
                pass
        lis.append({"variant_id": vid, "quantity": n.get("quantity") or 0,
                    "title": n.get("title") or "", "variant_title": ""})

    def _addr(a):
        if not a:
            return None
        return {"name": a.get("name"), "address1": a.get("address1"),
                "address2": a.get("address2"), "city": a.get("city"),
                "province": a.get("province"), "zip": a.get("zip"),
                "country": a.get("country"), "phone": a.get("phone")}

    cust = node.get("customer") or {}
    cid = None
    gid = cust.get("id") or ""
    if "/" in str(gid):
        try:
            cid = int(str(gid).rsplit("/", 1)[1])
        except Exception:
            cid = None
    money = ((node.get("totalPriceSet") or {}).get("shopMoney") or {})
    return {
        "id": node.get("id"),
        "token": node.get("name") or node.get("id") or "",
        "created_at": node.get("createdAt") or "",
        "completed_at": node.get("completedAt"),
        "email": cust.get("email") or "",
        "customer": {"id": cid, "email": cust.get("email") or ""},
        "currency": money.get("currencyCode") or "COP",
        "total_price": money.get("amount") or "0",
        "line_items": lis,
        "shipping_address": _addr(node.get("shippingAddress")),
        "billing_address": _addr(node.get("billingAddress")),
    }


def _shopify_abandoned_checkouts_gql(shop: str, token: str) -> list:
    q = """query { abandonedCheckouts(first: 100, reverse: true) { edges { node {
      id name createdAt completedAt
      totalPriceSet { shopMoney { amount currencyCode } }
      customer { id email }
      shippingAddress { name address1 address2 city province zip country phone }
      billingAddress { name address1 address2 city province zip country phone }
      lineItems(first: 20) { edges { node { title quantity variant { legacyResourceId } } } }
    } } } }"""
    data = _shopify_gql(shop, token, q)
    edges = ((data.get("abandonedCheckouts") or {}).get("edges") or [])
    return [_norm_gql_checkout(e.get("node") or {}) for e in edges]


def _shopify_abandoned_checkouts_rest(shop: str, token: str) -> list:
    import requests as _rq
    url = "https://%s/admin/api/2025-01/checkouts.json" % shop
    r = _rq.get(url, params={"limit": 250},
                headers={"X-Shopify-Access-Token": token}, timeout=20)
    if r.status_code != 200:
        raise Exception("checkouts HTTP %d" % r.status_code)
    return r.json().get("checkouts", []) or []


def _shopify_abandoned_checkouts(shop: str, token: str) -> list:
    # REST /checkouts.json es la PRINCIPAL: devuelve email + line_items con
    # variant_id y sí funciona (14 carritos verificados 5-ago). GraphQL
    # abandonedCheckouts queda solo de respaldo por si la REST fallara, aunque
    # exige "protected customer data access" para leer el email del cliente
    # (hoy da "Access denied for customer field" con el token actual).
    try:
        return _shopify_abandoned_checkouts_rest(shop, token)
    except Exception:
        return _shopify_abandoned_checkouts_gql(shop, token)


def _shopify_create_paid_order(shop: str, token: str, checkout: dict,
                               amount_cop: float, wompi_tx: str,
                               wompi_ref: str) -> dict:
    import requests as _rq
    line_items = []
    for li in checkout.get("line_items", []) or []:
        vid = li.get("variant_id")
        qty = int(li.get("quantity") or 0)
        if vid and qty:
            line_items.append({"variant_id": vid, "quantity": qty})
    if not line_items:
        raise Exception("checkout sin line_items con variant_id")
    order = {
        "email": (checkout.get("email")
                  or (checkout.get("customer") or {}).get("email") or ""),
        "currency": checkout.get("currency") or "COP",
        "financial_status": "paid",
        "line_items": line_items,
        "note": ("Pago Wompi %s (ref %s) conciliado automáticamente desde el "
                 "carrito abandonado %s." % (wompi_tx, wompi_ref,
                                             checkout.get("token") or "")),
        "note_attributes": [
            {"name": "wompi_tx", "value": wompi_tx},
            {"name": "wompi_ref", "value": wompi_ref},
            {"name": "origen", "value": "webhook-wompi"},
        ],
        "tags": "wompi-auto",
        "transactions": [{"kind": "sale", "status": "success",
                          "amount": "%.2f" % amount_cop, "gateway": "Wompi"}],
        "send_receipt": True,
        "send_fulfillment_receipt": False,
    }
    # 🚚 ENVÍO Y DESCUENTOS — sin esto el pedido se arma SOLO con el precio de
    # los productos y no cuadra con lo que el cliente pagó de verdad (caso
    # #1036, 22-ago-2026: pedido $60.000 contra $70.000 cobrados por Wompi,
    # porque los $10.000 de flete no se copiaban). Replicamos el checkout.
    ship = []
    for sl in checkout.get("shipping_lines", []) or []:
        try:
            precio = float(sl.get("price") or 0)
        except Exception:
            precio = 0.0
        ship.append({"title": sl.get("title") or "Envío",
                     "price": "%.2f" % precio,
                     "code": sl.get("code") or sl.get("title") or "Envio"})
    if not ship:
        # Sin shipping_lines explícitas: reconstruir el flete como la
        # diferencia entre el total del checkout y el subtotal de productos.
        try:
            sub = float(checkout.get("subtotal_price") or 0)
            tot = float(checkout.get("total_price") or 0) or amount_cop
        except Exception:
            sub = tot = 0.0
        flete = round(tot - sub, 2)
        if sub > 0 and flete >= 1:
            ship.append({"title": "Envío", "price": "%.2f" % flete,
                         "code": "Envio"})
    if ship:
        order["shipping_lines"] = ship
    # Los descuentos van aparte: si el cliente usó un cupón y no lo copiamos,
    # el pedido sale MÁS caro que lo cobrado (el error simétrico al del flete).
    dcs = []
    for dc in checkout.get("discount_codes", []) or []:
        if dc.get("code") and dc.get("amount") is not None:
            dcs.append({"code": dc.get("code"),
                        "amount": "%.2f" % float(dc.get("amount") or 0),
                        "type": dc.get("type") or "fixed_amount"})
    if dcs:
        order["discount_codes"] = dcs
    sa = checkout.get("shipping_address")
    if sa:
        order["shipping_address"] = sa
        order["billing_address"] = checkout.get("billing_address") or sa
    cust = checkout.get("customer") or {}
    if cust.get("id"):
        order["customer"] = {"id": cust["id"]}
    r = _rq.post("https://%s/admin/api/2025-01/orders.json" % shop,
                 headers={"X-Shopify-Access-Token": token,
                          "Content-Type": "application/json"},
                 json={"order": order}, timeout=25)
    if r.status_code not in (200, 201):
        raise Exception("orders POST HTTP %d: %s" % (r.status_code,
                                                     r.text[:200]))
    return r.json().get("order", {}) or {}


def _wompi_alerta(txid: str, email: str, amount_cop: float, ref: str,
                  checkout: dict, err: str):
    """Deja un pendiente 🔴 en Cerebro (setting `cerebro_alertas`) con TODO el
    detalle para crear el pedido a mano, cuando el webhook no pudo crearlo
    (p. ej. el token sin scope write_orders, o sin carrito que coincida).
    Dedupe por wompi_tx. Sirve de red de seguridad para NO perder ventas."""
    prod = addr = ""
    if checkout:
        lis = []
        for li in checkout.get("line_items", []) or []:
            nom = ("%s %s x%s" % (li.get("title") or "",
                                  li.get("variant_title") or "",
                                  li.get("quantity") or 1)).strip()
            lis.append(nom)
        prod = "; ".join([x for x in lis if x])
        sa = checkout.get("shipping_address") or {}
        addr = ", ".join([x for x in [sa.get("address1"), sa.get("address2"),
                          sa.get("city"), sa.get("province"), sa.get("phone")]
                          if x])
    txt = ("Pago Wompi APROBADO $%.0f de %s (tx %s, ref %s) SIN pedido en "
           "Shopify. " % (amount_cop, email or "?", txid, ref))
    if prod:
        txt += "Producto: %s. " % prod
    if addr:
        txt += "Envío: %s. " % addr
    if err:
        txt += "Motivo: %s. " % err
    txt += "→ Crear el pedido a mano y marcarlo pagado."
    try:
        raw = db.get_setting("cerebro_alertas", "")
        arr = json.loads(raw) if raw else []
        if not isinstance(arr, list):
            arr = []
    except Exception:
        arr = []
    if any(isinstance(a, dict) and a.get("wompi_tx") == txid for a in arr):
        return
    arr.append({"sev": "err", "title": "Pago Wompi sin pedido",
                "txt": txt, "wompi_tx": txid})
    db.set_setting("cerebro_alertas", json.dumps(arr[-50:]))


def _wompi_alerta_quitar(txid: str):
    """Retira la alerta 🔴 de una tx que SÍ terminó con pedido creado.

    La alerta se deja apenas falla el primer intento (para que sobreviva a un
    reinicio de Render en mitad de los reintentos); si un reintento posterior
    consigue crear el pedido, hay que borrarla o queda un falso pendiente."""
    try:
        raw = db.get_setting("cerebro_alertas", "")
        arr = json.loads(raw) if raw else []
        if not isinstance(arr, list):
            return
        keep = [a for a in arr
                if not (isinstance(a, dict) and a.get("wompi_tx") == txid)]
        if len(keep) != len(arr):
            db.set_setting("cerebro_alertas", json.dumps(keep[-50:]))
        db.set_setting("wompi_error::%s" % txid, "")
    except Exception:
        pass


# URL de eventos del plugin OFICIAL Wompi↔Shopify (Conexa). Es la que cierra
# el checkout y crea el pedido de forma nativa. Wompi solo admite UNA URL de
# eventos y ahí tenemos la nuestra, así que Conexa se quedó sin recibir nada:
# por eso ningún pago Wompi generó pedido en toda la historia de la tienda
# (los 3 hubo que crearlos a mano). Reenviamos cada evento para que las dos
# cosas convivan: Conexa crea el pedido, nosotros seguimos de red de seguridad.
# Doc: https://docs.wompi.co/en/docs/colombia/wompi-shopify-plugin/
_WOMPI_CONEXA_URL = ("https://wompi-event-shopify.conexa.ai"
                     "/api/v1/shopify/webhooks/event")


def _wompi_reenviar_a_conexa(raw: bytes, ctype: str = "application/json"):
    """Reenvía el evento TAL CUAL al plugin oficial, en segundo plano."""
    def _go():
        import requests as _rq
        try:
            r = _rq.post(_WOMPI_CONEXA_URL, data=raw,
                         headers={"Content-Type": ctype or "application/json"},
                         timeout=20)
            if r.status_code >= 300:
                db.set_setting("wompi_conexa_last_err",
                               "HTTP %d: %s" % (r.status_code, r.text[:200]))
            else:
                db.set_setting("wompi_conexa_last_ok",
                               datetime.now(timezone.utc).isoformat())
        except Exception as e:
            db.set_setting("wompi_conexa_last_err", str(e)[:200])
    threading.Thread(target=_go, daemon=True).start()


def _shopify_pedido_ya_existe(shop: str, token: str, email: str,
                              amount_cop: float) -> str:
    """¿Ya hay un pedido reciente de ese email por ese monto? Devuelve su nombre.

    Con el reenvío a Conexa el pedido lo crea el plugin oficial, así que antes
    de crear NADA hay que mirar si ya está o generaríamos un duplicado."""
    import requests as _rq
    # Ventana corta a propósito: el pedido nace del mismo pago, así que basta
    # con unas horas. Mirar 2 días haría que una compra idéntica del cliente
    # el día anterior nos hiciera creer que este pago ya tiene pedido.
    desde = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    try:
        r = _rq.get("https://%s/admin/api/2025-01/orders.json" % shop,
                    headers={"X-Shopify-Access-Token": token},
                    params={"email": email, "status": "any",
                            "created_at_min": desde, "limit": 50},
                    timeout=20)
        if r.status_code != 200:
            return ""
        for o in (r.json() or {}).get("orders", []) or []:
            try:
                if abs(float(o.get("total_price") or 0) - amount_cop) < 1:
                    return str(o.get("name") or o.get("id") or "")
            except Exception:
                continue
    except Exception:
        pass
    return ""


@app.post("/webhooks/wompi")
async def webhook_wompi(request: Request):
    raw = await request.body()
    # Lo PRIMERO, y pase lo que pase con nuestra propia validación: darle el
    # evento al plugin oficial. Si nuestro secreto estuviera mal, Conexa no
    # tiene por qué quedarse sin su notificación.
    _wompi_reenviar_a_conexa(raw, request.headers.get("content-type", ""))
    try:
        body = json.loads(raw or b"{}")
    except Exception:
        return Response(status_code=400)
    if not _wompi_verify(body, _wompi_secret()):
        # ⚠️ FIRMA INVÁLIDA — NO morir en silencio (lección 31-jul-2026: el
        # secreto de eventos quedó desactualizado en Render y 3 eventos REALES
        # del pago de Laura Hoyos se perdieron con 401 sin dejar rastro).
        # Si el cuerpo PARECE un evento real de Wompi (transacción APROBADA
        # con id), dejar alerta 🔴 en Cerebro + setting wompi_error para que
        # Sebastián cree el pedido a mano y corrija WOMPI_EVENTS_SECRET.
        # Los 401 de escáneres/basura (sin transacción) siguen silenciosos.
        try:
            _tx = (body.get("data") or {}).get("transaction") or {}
            _st = str(_tx.get("status") or "").upper()
            if (body.get("event") == "transaction.updated"
                    and _st == "APPROVED" and _tx.get("id")):
                _txid = str(_tx.get("id"))
                _amt = round(float(_tx.get("amount_in_cents") or 0) / 100.0, 2)
                _em = _tx.get("customer_email") or ""
                _rf = str(_tx.get("reference") or "")
                db.set_setting("wompi_error::%s" % _txid,
                               json.dumps({"email": _em, "amount": _amt,
                                           "ref": _rf,
                                           "err": "firma invalida (401): "
                                                  "WOMPI_EVENTS_SECRET no "
                                                  "coincide con el secreto "
                                                  "de Eventos de Wompi"}))
                _wompi_alerta(_txid, _em, _amt, _rf, None,
                              "firma inválida (401) — revisar que el secreto "
                              "de EVENTOS de Wompi esté idéntico en Render "
                              "(WOMPI_EVENTS_SECRET) y redeployar")
        except Exception:
            pass
        return Response(status_code=401)
    tx = (body.get("data") or {}).get("transaction") or {}
    txid = str(tx.get("id") or "")
    status = str(tx.get("status") or "").upper()
    if body.get("event") != "transaction.updated" or status != "APPROVED":
        return Response(status_code=200)          # solo pagos aprobados
    if not txid or db.get_setting("wompi_tx_done::%s" % txid, ""):
        return Response(status_code=200)          # ya procesado / sin id
    email = tx.get("customer_email") or ""
    ref = str(tx.get("reference") or "")
    amount_cop = round(float(tx.get("amount_in_cents") or 0) / 100.0, 2)

    def _intento():
        """Un barrido por todas las tiendas. Devuelve (creado, matched, err)."""
        matched = None
        for _ckey, shop in _SHOPIFY_SHOPS.items():
            tok = db.get_setting("shopify_token::%s" % shop, "")
            if not tok:
                continue
            # ¿El plugin de Conexa ya creó el pedido? Entonces no tocamos nada:
            # nuestro papel es de respaldo, no de segunda fuente de pedidos.
            ya = _shopify_pedido_ya_existe(shop, tok, email, amount_cop)
            if ya:
                db.set_setting("wompi_tx_done::%s" % txid,
                               "%s (creado por el plugin Wompi)" % ya)
                return True, None, ""
            try:
                chks = _shopify_abandoned_checkouts(shop, tok)
            except Exception:
                continue
            m = _wompi_match_checkout(chks, email, amount_cop)
            if not m:
                continue
            matched = m
            try:
                order = _shopify_create_paid_order(shop, tok, m,
                                                   amount_cop, txid, ref)
            except Exception as ce:
                return False, matched, str(ce)[:200]
            if order.get("id"):
                db.set_setting("wompi_tx_done::%s" % txid,
                               str(order.get("name") or order.get("id")))
                return True, matched, ""
        if not matched:
            return False, None, ("sin carrito abandonado que coincida por "
                                 "email+monto")
        return False, matched, "no se pudo crear el pedido"

    def _work():
        # ⏱️ REINTENTOS (lección 22-ago-2026, tx …-23743 de Jhan Carlos):
        # Shopify NO publica el checkout en la lista de "abandonados" hasta
        # varios minutos después de que el cliente lo deja. Con Nequi el pago
        # se aprueba en segundos, así que el webhook llegaba ANTES que el
        # carrito, no encontraba nada y alertaba: venta perdida hasta
        # reconciliarla a mano (el carrito apareció ~10 min más tarde).
        # Solo la AUSENCIA de carrito se arregla esperando; un error real
        # (token sin scope, fallo al crear) no mejora con reintentos.
        # Desde que reenviamos el evento a Conexa, el pedido lo debe crear el
        # plugin oficial: por eso ya NO miramos a t=0 —le damos aire para que
        # cierre el checkout— y cada intento comprueba antes si el pedido ya
        # existe. Solo entramos a crear si a los 15 min no lo hizo nadie.
        # El margen es deliberadamente amplio: Conexa responde en segundos, y
        # si creásemos antes de que él termine tendríamos DOS pedidos del mismo
        # pago. Vale más que el respaldo tarde a que duplique.
        esperas = [900, 600, 900]             # intentos a t = 15, 25 y 40 min
        matched = None
        err = ""
        alertado = False
        for i, espera in enumerate(esperas):
            if espera:
                time.sleep(espera)
            # ¿lo creó a mano Sebastián (o el endpoint /reconciliar) entretanto?
            if db.get_setting("wompi_tx_done::%s" % txid, ""):
                if alertado:
                    _wompi_alerta_quitar(txid)
                return
            try:
                creado, matched, err = _intento()
            except Exception as e:
                creado, err = False, str(e)[:200]
            if creado:
                if alertado:
                    _wompi_alerta_quitar(txid)
                return                        # ✅ pedido creado, listo
            if not alertado:
                # Alertar YA, sin esperar a agotar los reintentos: si Render
                # reinicia a mitad de camino este thread muere y la venta se
                # perdería en silencio. Si un reintento lo salva, se retira.
                db.set_setting("wompi_error::%s" % txid,
                               json.dumps({"email": email,
                                           "amount": amount_cop,
                                           "ref": ref, "err": err}))
                _wompi_alerta(txid, email, amount_cop, ref, matched, err)
                alertado = True
            if matched:
                return                        # el carrito está: no es cuestión
                                              # de esperar, es un error real

    threading.Thread(target=_work, daemon=True).start()
    return Response(status_code=200)


class WompiReconcileIn(BaseModel):
    email: str = ""
    amount: float = 0
    tienda: Optional[str] = None   # "boun" | "kat" | None = ambas tiendas
    tx: Optional[str] = None       # id de la transacción Wompi (para el candado)
    dry: bool = True               # True = solo diagnostica, NO crea la orden
    force: bool = False            # ignora el candado wompi_tx_done


@app.get("/api/wompi/estado")
def wompi_estado(user: dict = Depends(_admin)):
    """Salud del puente a Conexa: sin esto el reenvío es una caja negra.

    Si `ultimo_error` tiene algo y `ultimo_ok` está viejo, el plugin oficial NO
    está recibiendo los eventos y los pedidos volverán a no crearse solos."""
    return {"conexa_url": _WOMPI_CONEXA_URL,
            "ultimo_ok": db.get_setting("wompi_conexa_last_ok", ""),
            "ultimo_error": db.get_setting("wompi_conexa_last_err", "")}


@app.post("/api/wompi/reconciliar")
def wompi_reconciliar(data: WompiReconcileIn, user: dict = Depends(_admin)):
    """Concilia MANUALMENTE un pago Wompi con su carrito abandonado y crea el
    pedido pagado en Shopify (misma lógica que el webhook, disparable a mano).
    Sirve para: (1) recuperar un pago que el webhook no atrapó, y (2) PROBAR el
    pipeline en `dry=true` (reporta cuántos carritos ve por GraphQL vs REST y si
    hay match, SIN crear nada). Admin. Idempotente por wompi_tx_done::<tx>."""
    email = (data.email or "").strip().lower()
    amount = round(float(data.amount or 0), 2)
    if not email or amount <= 0:
        raise HTTPException(400, "email y amount (monto en COP) son obligatorios")
    txid = ((data.tx or "").strip()
            or "manual-%s" % datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"))
    diag = []
    result = {"ok": True, "tx": txid, "dry": data.dry,
              "email": email, "amount": amount, "matched": None,
              "order": None, "shops": diag}
    if not data.force and db.get_setting("wompi_tx_done::%s" % txid, ""):
        result["skipped"] = ("ya procesado (candado wompi_tx_done::%s = %s)"
                             % (txid, db.get_setting("wompi_tx_done::%s" % txid, "")))
        return result
    shops = list(_SHOPIFY_SHOPS.items())
    if data.tienda:
        key = "shopify_%s" % data.tienda.strip().lower()
        shops = [(key, _SHOPIFY_SHOPS[key])] if key in _SHOPIFY_SHOPS else []
    for ckey, shop in shops:
        tok = db.get_setting("shopify_token::%s" % shop, "")
        if not tok:
            diag.append({"shop": shop, "err": "sin token"})
            continue
        try:
            gql_n = len(_shopify_abandoned_checkouts_gql(shop, tok))
        except Exception as e:
            gql_n = "err:%s" % str(e)[:80]
        try:
            rest_n = len(_shopify_abandoned_checkouts_rest(shop, tok))
        except Exception as e:
            rest_n = "err:%s" % str(e)[:80]
        try:
            chks = _shopify_abandoned_checkouts(shop, tok)
        except Exception as e:
            diag.append({"shop": shop, "gql": gql_n, "rest": rest_n,
                         "err": str(e)[:120]})
            continue
        m = _wompi_match_checkout(chks, email, amount)
        diag.append({"shop": shop, "gql": gql_n, "rest": rest_n,
                     "checkouts_vistos": len(chks), "match": bool(m)})
        if not m:
            continue
        result["matched"] = {
            "shop": shop, "token": m.get("token"), "email": m.get("email"),
            "total": m.get("total_price"), "line_items": m.get("line_items"),
            "shipping_address": m.get("shipping_address"),
        }
        if data.dry:
            result["would_create"] = True
            return result
        order = _shopify_create_paid_order(shop, tok, m, amount, txid,
                                           data.tx or "manual")
        if order.get("id"):
            db.set_setting("wompi_tx_done::%s" % txid,
                           str(order.get("name") or order.get("id")))
            # La venta ya está recuperada: retirar la alerta 🔴 de Cerebro,
            # o queda un pendiente falso arrastrándose días.
            _wompi_alerta_quitar(txid)
            result["order"] = {"id": order.get("id"), "name": order.get("name")}
            return result
        result["ok"] = False
        result["err"] = "no se pudo crear la orden en Shopify"
        return result
    if not result.get("matched"):
        result["ok"] = False
        result["err"] = "sin carrito abandonado que coincida por email+monto"
    return result


# ── Poller Falabella (cada SYNC_FALABELLA_POLL_SEC) ──────────────────────────

def _falabella_poll_once():
    """Procesa órdenes Falabella desde la activación, RE-ESCANEANDO los últimos
    días en cada ciclo para no perder ninguna por un 503 puntual o una orden que
    llega tarde/desordenada. La idempotencia (evento_venta=procesado) evita
    descontar dos veces. `sync_falabella_since` es solo el PISO (no se reprocesa
    lo anterior a la activación); ya NO avanza saltando órdenes. Las órdenes que
    aún no mapean a un código no se marcan → se reintentan solas al corregir el SKU."""
    import falabella as fb
    import sync as _sync
    if not _sync_enabled() or not fb.is_connected():
        return
    co = timezone(timedelta(hours=-5))
    floor = db.get_setting("sync_falabella_since", "")
    if not floor:
        # primera activación: marca "desde ahora", no reprocesa el histórico
        db.set_setting("sync_falabella_since",
                       datetime.now(co).strftime("%Y-%m-%d %H:%M:%S"))
        return
    _norm = lambda s: str(s or "").replace("T", " ")[:19]  # formatos comparables
    floor_n = _norm(floor)
    # Ventana acotada de re-escaneo: últimos N días (>= piso de activación).
    dias = int(os.environ.get("SYNC_FALABELLA_LOOKBACK_DAYS", "3") or 3)
    lookback = (datetime.now(co) - timedelta(days=max(1, dias))).isoformat()
    orders = fb.get_orders(lookback)
    pend = []
    for o in orders:
        oid = str(o.get("OrderId") or "")
        if not oid or _norm(o.get("CreatedAt", "")) < floor_n:
            continue                       # sin id o anterior a la activación
        ev = db._sb_get("evento_venta?canal=eq.falabella&order_id=eq.%s&"
                        "select=estado" % _q_(oid)) or []
        if ev and ev[0].get("estado") == "procesado":
            continue                       # idempotencia: ya descontada
        pend.append(o)
    if not pend:
        return
    items_map = fb._items_by_order([str(o["OrderId"]) for o in pend])
    for o in pend:
        oid = str(o["OrderId"]); ca = o.get("CreatedAt", "")
        agg = {}
        for nm, sku in items_map.get(oid, []):
            code = _sync.FAL_SKU_TO_BOUN.get(sku)
            if code:
                agg[code] = agg.get(code, 0) + 1
        if agg:
            _safe(_process_sale, "falabella", oid, list(agg.items()),
                  {"poller": "falabella", "created": ca})


def _falabella_poller():
    sec = int(os.environ.get("SYNC_FALABELLA_POLL_SEC", "180") or 180)
    while True:
        _safe(_falabella_poll_once)
        time.sleep(max(60, sec))


def _ml_poll_once():
    """Procesa SOLO órdenes ML nuevas (posteriores al watermark). Reemplaza al
    webhook (que requiere configurar callback tras 2FA en el panel ML)."""
    import sync as _sync
    if not _sync_enabled():
        return
    from ml_scraper import _ml_session_auth, ML_API
    s, uid = _ml_session_auth()
    if not s:
        return
    co = timezone(timedelta(hours=-5))
    fmt = "%Y-%m-%dT%H:%M:%S.000-05:00"
    wm = db.get_setting("sync_ml_since", "")
    if not wm:
        db.set_setting("sync_ml_since", datetime.now(co).strftime(fmt))
        return
    try:
        base = (datetime.strptime(wm[:19], "%Y-%m-%dT%H:%M:%S")
                .replace(tzinfo=co) - timedelta(hours=2))
    except Exception:
        base = datetime.now(co) - timedelta(hours=2)
    since = base.strftime(fmt)
    until = datetime.now(co).strftime(fmt)
    newest = wm
    offset = 0
    while True:
        r = s.get("%s/orders/search?seller=%s&order.date_created.from=%s"
                  "&order.date_created.to=%s&sort=date_desc&limit=50&offset=%d"
                  % (ML_API, uid, since, until, offset), timeout=20)
        if r.status_code != 200:
            break
        d = r.json()
        results = d.get("results", [])
        for od in results:
            dc = od.get("date_created", "")
            if dc <= wm:
                continue
            newest = max(newest, dc)
            oid = str(od.get("id"))
            ev = db._sb_get("evento_venta?canal=eq.ml&order_id=eq.%s&"
                            "select=estado" % _q_(oid)) or []
            if ev and ev[0].get("estado") in ("procesado", "procesando"):
                continue
            of, es_flex = _ml_order_flags(od)   # nivel orden (envío real)
            agg = {}
            for oi in od.get("order_items", []):
                iid = (oi.get("item") or {}).get("id")
                qty = int(oi.get("quantity") or 0)
                code = _ml_code_for_item(iid) if iid else ""
                if code and qty:
                    k = (code, _ml_venta_full(of, iid))
                    agg[k] = agg.get(k, 0) + qty
            if agg:
                items = [(c, q, f, es_flex) for (c, f), q in agg.items()]
                _safe(_process_sale, "ml", oid, items,
                      {"poller": "ml", "created": dc})
        total = d.get("paging", {}).get("total", 0)
        offset += 50
        if offset >= total or not results:
            break
    if newest > wm:
        db.set_setting("sync_ml_since", newest)


def _ml_kat_poll_once():
    """Órdenes nuevas de la SEGUNDA cuenta ML (KAT). Espejo de _ml_poll_once:
    watermark propio (sync_ml_kat_since), canal evento 'ml_kat', mapeo por
    inventory_links channel=mercadolibre_kat. es_full/es_flex se leen a nivel
    ORDEN (logistic_type del envío)."""
    if not _sync_enabled():
        return
    from ml_scraper import _ml_kat_session_auth, ML_API
    s, uid = _ml_kat_session_auth()
    if not s:
        return
    co = timezone(timedelta(hours=-5))
    fmt = "%Y-%m-%dT%H:%M:%S.000-05:00"
    wm = db.get_setting("sync_ml_kat_since", "")
    if not wm:
        db.set_setting("sync_ml_kat_since", datetime.now(co).strftime(fmt))
        return
    try:
        base = (datetime.strptime(wm[:19], "%Y-%m-%dT%H:%M:%S")
                .replace(tzinfo=co) - timedelta(hours=2))
    except Exception:
        base = datetime.now(co) - timedelta(hours=2)
    since = base.strftime(fmt)
    until = datetime.now(co).strftime(fmt)
    newest = wm
    offset = 0
    while True:
        r = s.get("%s/orders/search?seller=%s&order.date_created.from=%s"
                  "&order.date_created.to=%s&sort=date_desc&limit=50&offset=%d"
                  % (ML_API, uid, since, until, offset), timeout=20)
        if r.status_code != 200:
            break
        d = r.json()
        results = d.get("results", [])
        for od in results:
            dc = od.get("date_created", "")
            if dc <= wm:
                continue
            newest = max(newest, dc)
            oid = str(od.get("id"))
            ev = db._sb_get("evento_venta?canal=eq.ml_kat&order_id=eq.%s&"
                            "select=estado" % _q_(oid)) or []
            if ev and ev[0].get("estado") in ("procesado", "procesando"):
                continue
            es_full, es_flex = _ml_kat_order_flags(od)
            agg = {}
            for oi in od.get("order_items", []):
                iid = (oi.get("item") or {}).get("id")
                qty = int(oi.get("quantity") or 0)
                code = _ml_kat_code_for_item(iid) if iid else ""
                if code and qty:
                    k = (code, es_full)
                    agg[k] = agg.get(k, 0) + qty
            if agg:
                items = [(c, q, f, es_flex) for (c, f), q in agg.items()]
                _safe(_process_sale, "ml_kat", oid, items,
                      {"poller": "ml_kat", "created": dc})
        total = d.get("paging", {}).get("total", 0)
        offset += 50
        if offset >= total or not results:
            break
    if newest > wm:
        db.set_setting("sync_ml_kat_since", newest)


def _poller_loop():
    sec = int(os.environ.get("SYNC_FALABELLA_POLL_SEC", "180") or 180)
    sec = max(60, sec)
    while True:
        _safe(_falabella_poll_once)
        _safe(_ml_poll_once)
        _safe(_ml_kat_poll_once)
        time.sleep(sec)


@app.on_event("startup")
def _start_poller():
    threading.Thread(target=_poller_loop, daemon=True).start()


@app.post("/api/sync/falabella/reprocess")
def falabella_reprocess(order_id: str = "", dias: int = 30,
                        user: dict = Depends(_admin)):
    """Sana UNA orden Falabella puntual (p.ej. saltada por el piso/ventana del
    poller) reprocesándola por el MISMO camino que el poller (_process_sale).
    Acepta el OrderId interno O el OrderNumber visible al cliente: busca la
    orden en los últimos `dias` días y usa su OrderId canónico.
    Es idempotente: si ya está en evento_venta=procesado NO descuenta de nuevo,
    y al marcarla el poller jamás la volverá a tocar (cero doble descuento).
    Devuelve diagnóstico: piso, conexión, estado previo, orden hallada e items."""
    import falabella as fb
    import sync as _sync
    q = str(order_id or "").strip()
    out = {"buscado": q,
           "floor": db.get_setting("sync_falabella_since", ""),
           "connected": bool(fb.is_connected())}
    if not q:
        out["ok"] = False
        out["error"] = "order_id requerido"
        return out
    # 1) Ubicar la orden por OrderId o por OrderNumber en la ventana dada.
    co = timezone(timedelta(hours=-5))
    after = (datetime.now(co) - timedelta(days=max(1, int(dias)))).isoformat()
    canonical = q
    created = ""
    try:
        orders = fb.get_orders(after)
    except Exception as e:
        orders = []
        out["warn_get_orders"] = str(e)[:160]
    match = None
    for o in orders:
        if str(o.get("OrderId") or "") == q or \
           str(o.get("OrderNumber") or "") == q:
            match = o
            break
    if match:
        canonical = str(match.get("OrderId") or q)
        created = str(match.get("CreatedAt") or "")
        out["hallada"] = {"order_id": canonical,
                          "order_number": str(match.get("OrderNumber") or ""),
                          "created": created,
                          "status": str(match.get("Status") or "")}
    else:
        out["hallada"] = None
        out["nota"] = ("no aparece en los últimos %d días; puede ser más "
                       "antigua o un id distinto" % int(dias))
    out["order_id"] = canonical
    # 2) Idempotencia sobre el OrderId canónico.
    ev = db._sb_get("evento_venta?canal=eq.falabella&order_id=eq.%s&"
                    "select=estado" % _q_(canonical)) or []
    out["evento_previo"] = ev[0].get("estado") if ev else None
    if ev and ev[0].get("estado") == "procesado":
        out["ok"] = True
        out["ya_procesada"] = True
        return out
    # 3) Traer items de la orden canónica.
    try:
        items_map = fb._items_by_order([canonical])
    except Exception as e:
        out["ok"] = False
        out["error"] = "items: " + str(e)[:200]
        return out
    raw = items_map.get(canonical, [])
    out["items_raw"] = raw
    agg = {}
    for _nm, sku in raw:
        code = _sync.FAL_SKU_TO_BOUN.get(sku)
        if code:
            agg[code] = agg.get(code, 0) + 1
    out["agg"] = [[k, v] for k, v in agg.items()]
    if not agg:
        out["ok"] = False
        out["error"] = "sin items mapeables (revisar SKU/orden)"
        return out
    _process_sale("falabella", canonical, list(agg.items()),
                  {"poller": "reprocess-manual", "created": created})
    out["ok"] = True
    out["reprocesada"] = True
    return out


@app.get("/api/sync/falabella/find")
def falabella_find(sku: str = "", dias: int = 30,
                   user: dict = Depends(_admin)):
    """Diagnóstico: escanea las órdenes Falabella de los últimos `dias` días y
    lista las que contienen `sku` (SellerSku), con su OrderId/OrderNumber real,
    fecha, estado y si ya fueron procesadas en evento_venta. Sirve para ubicar
    una venta que no se descontó cuando no se conoce su OrderId interno."""
    import falabella as fb
    import sync as _sync
    sku = str(sku or "").strip()
    co = timezone(timedelta(hours=-5))
    after = (datetime.now(co) - timedelta(days=max(1, int(dias)))).isoformat()
    try:
        orders = fb.get_orders(after)
    except Exception as e:
        return {"ok": False, "error": "get_orders: " + str(e)[:200]}
    ids = [str(o.get("OrderId") or "") for o in orders if o.get("OrderId")]
    try:
        items_map = fb._items_by_order(ids)
    except Exception as e:
        items_map = {}
    rows = []
    for o in orders:
        oid = str(o.get("OrderId") or "")
        its = items_map.get(oid, [])
        skus = [s for _n, s in its]
        if sku and sku not in skus:
            continue
        ev = db._sb_get("evento_venta?canal=eq.falabella&order_id=eq.%s&"
                        "select=estado" % _q_(oid)) or []
        rows.append({"order_id": oid,
                     "order_number": str(o.get("OrderNumber") or ""),
                     "created": str(o.get("CreatedAt") or ""),
                     "status": str(o.get("Status") or ""),
                     "skus": skus,
                     "boun": [_sync.FAL_SKU_TO_BOUN.get(s) for s in skus],
                     "evento": ev[0].get("estado") if ev else None})
    return {"ok": True, "sku": sku, "dias": int(dias),
            "floor": db.get_setting("sync_falabella_since", ""),
            "n_orders_total": len(orders), "n_match": len(rows), "rows": rows}


@app.get("/api/sync/order-trace")
def sync_order_trace(order_id: str = "", canal: str = "",
                     user: dict = Depends(_admin)):
    """Diagnóstico READ-ONLY de una venta: para un OrderId (el interno) devuelve
    su fila de `evento_venta`, todos los `movimiento_stock` y las filas de
    `cola_bodega` asociadas. Sirve para confirmar si una venta descontó bodega
    (busca un movimiento 'asignacion_bodega_*' o una cola 'confirmado'). No
    escribe nada."""
    oid = str(order_id or "").strip()
    if not oid:
        return {"ok": False, "error": "order_id (interno) requerido"}
    fev = "evento_venta?order_id=eq.%s&select=*" % _q_(oid)
    fmv = "movimiento_stock?order_id=eq.%s&select=*&order=id.asc" % _q_(oid)
    fcb = "cola_bodega?order_id=eq.%s&select=*" % _q_(oid)
    if canal:
        fev += "&canal=eq.%s" % _q_(canal)
        fmv += "&canal=eq.%s" % _q_(canal)
        fcb += "&canal=eq.%s" % _q_(canal)
    return {"ok": True, "order_id": oid,
            "evento_venta": db._sb_get(fev) or [],
            "movimiento_stock": db._sb_get(fmv) or [],
            "cola_bodega": db._sb_get(fcb) or []}


@app.get("/api/sync/simular")
def sync_simular(key: str = "", canal: str = "test", order_id: str = "",
                 codigo: str = "", cantidad: int = 1, full: str = "",
                 flex: str = ""):
    """Simula una venta y corre el pipeline (DRY-RUN) para probar end-to-end.
    full=1 marca la venta como Full (no descuenta bodega).
    flex=1 marca la venta como Flex → descuenta de Flex Medellín."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    if not codigo or not order_id:
        return JSONResponse({"error": "bad_request",
                             "hint": "codigo y order_id requeridos"},
                            status_code=400, headers=_EXPORT_CORS)
    try:
        es_full = True if full == "1" else None
        es_flex = (flex == "1")
        res = _process_sale(canal, order_id,
                            [(codigo, int(cantidad), es_full, es_flex)],
                            payload={"simulado": True})
        return JSONResponse(res, headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


# ── Motor de sincronización — PREVIEW de escritura (no envía nada) ────────────

@app.options("/api/sync/apply-preview")
def sync_apply_preview_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/sync/apply-preview")
def sync_apply_preview(key: str = "", codigo: str = "", vendidos: int = 0,
                       canal: str = "mercadolibre"):
    """Muestra EXACTAMENTE lo que el motor escribiría en un canal para `codigo`
    (snapshot actual → objetivo por publicación), SIN enviar nada. Úsalo antes de
    poblar `sync_apply_channels`. Por defecto previsualiza MercadoLibre."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    if not codigo:
        return JSONResponse({"error": "bad_request"}, status_code=400,
                            headers=_EXPORT_CORS)
    try:
        prows = db._sb_get("inventory_products?code=eq.%s&select=qty_bogota,"
                           "qty_yopal" % _q_(codigo)) or []
        if not prows:
            return JSONResponse({"error": "codigo_no_encontrado",
                                 "codigo": codigo}, status_code=404,
                                headers=_EXPORT_CORS)
        if _combo_components(codigo):
            disp = max(0, _combo_disponible(codigo) - int(vendidos or 0))
        elif _ds_disp(codigo) is not None:
            disp = max(0, _ds_disp(codigo) - int(vendidos or 0))
        else:
            bog = int(prows[0].get("qty_bogota") or 0)
            yop = int(prows[0].get("qty_yopal") or 0)
            disp = max(0, bog + yop - _pending_cola(codigo) - int(vendidos or 0))
        plan = _compute_plan(codigo, disp)
        prev = _apply_plan(codigo, plan, dry=True, force={canal})
        return JSONResponse({"ok": True, "codigo": codigo, "disponible": disp,
                             "plan": plan, "preview": prev,
                             "nota": "dry-run: no se escribió nada"},
                            headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


# ── Activación de la escritura real — toggle admin (sin SQL) ─────────────────

_APPLY_CHANNELS_VALIDOS = {"mercadolibre", "mercadolibre_kat", "falabella",
                           "shopify_boun", "shopify_kat"}


@app.get("/api/sync/apply-status")
def sync_apply_status(user: dict = Depends(_admin)):
    """Estado actual de la propagación real: qué canales escriben, el tope de
    salto y si el motor está en DRY-RUN. Solo lectura (admin)."""
    canales = sorted(_sync_apply_channels())
    return {"ok": True, "channels": canales,
            "max_delta": _sync_apply_max_delta(),
            "dry_run": not bool(canales),
            "sync_enabled": _sync_enabled(),
            "scan_daily": _scan_daily_enabled(),
            "scan_daily_hour": _scan_daily_hour(),
            "scan_reactivate": _scan_reactivate_enabled(),
            "ml_solo_bogota": _ml_solo_bogota(),
            "validos": sorted(_APPLY_CHANNELS_VALIDOS)}


class ApplyConfigIn(BaseModel):
    channels: Optional[list] = None       # lista blanca de escritura ([] = kill-switch)
    max_delta: Optional[int] = None       # tope de salto por publicación (0/None = sin tope)
    scan_daily: Optional[bool] = None     # escaneo de reconciliación automático diario
    scan_daily_hour: Optional[int] = None # hora local Colombia (0-23) del escaneo diario
    scan_reactivate: Optional[bool] = None # reactivar publicaciones ML agotadas en el escaneo
    ml_solo_bogota: Optional[bool] = None  # regla temporal: ML solo vende bodega Bogotá


@app.post("/api/sync/apply-config")
def sync_apply_config(data: ApplyConfigIn, user: dict = Depends(_admin)):
    """Prende/apaga la escritura real por canal SIN tocar SQL ni redeploy.
    - channels=[] → DRY-RUN (kill-switch instantáneo).
    - channels=['mercadolibre'] → solo ML escribe.
    Valida contra la lista de canales soportados. Devuelve el estado resultante.
    """
    if data.channels is not None:
        pedidos = {str(c).strip() for c in data.channels if str(c).strip()}
        invalidos = pedidos - _APPLY_CHANNELS_VALIDOS
        if invalidos:
            raise HTTPException(400, "Canales no válidos: %s"
                                % ", ".join(sorted(invalidos)))
        db.set_setting("sync_apply_channels", ",".join(sorted(pedidos)))
    if data.max_delta is not None:
        if data.max_delta < 0:
            raise HTTPException(400, "max_delta no puede ser negativo")
        db.set_setting("sync_apply_max_delta", str(int(data.max_delta)))
    if data.scan_daily is not None:
        db.set_setting("sync_scan_daily", "1" if data.scan_daily else "0")
    if data.scan_daily_hour is not None:
        h = int(data.scan_daily_hour)
        if not (0 <= h <= 23):
            raise HTTPException(400, "hora debe estar entre 0 y 23")
        db.set_setting("sync_scan_daily_hour", str(h))
    if data.scan_reactivate is not None:
        db.set_setting("sync_scan_reactivate", "1" if data.scan_reactivate else "0")
    if data.ml_solo_bogota is not None:
        db.set_setting("ml_solo_bogota", "1" if data.ml_solo_bogota else "0")
    canales = sorted(_sync_apply_channels())
    return {"ok": True, "channels": canales,
            "max_delta": _sync_apply_max_delta(),
            "scan_daily": _scan_daily_enabled(),
            "scan_daily_hour": _scan_daily_hour(),
            "scan_reactivate": _scan_reactivate_enabled(),
            "ml_solo_bogota": _ml_solo_bogota(),
            "dry_run": not bool(canales)}


# ── CEREBRO — mapa de trabajo de la IA ───────────────────────────────────────
# Vista única del trabajo automatizado de BOUN: estado real del motor de
# sincronización (leído de settings), las tareas programadas (definición + el
# último reporte que cada una deja vía heartbeat) y los pendientes/fallas que
# necesitan decisión humana. La página /cerebro consume este JSON.

# Definición de las tareas programadas (corren en Cowork; aquí solo su ficha).
# `cron` es informativo; el front calcula la ventana de ejecución con `hours`/`days`.
_CEREBRO_TASKS = [
    {"id": "mercadolibre-boun-inventario-diario", "canal": "mercadolibre",
     "nombre": "Inventario diario", "icon": "box",
     "cad": "Diario · 8:00 AM", "hours": [8], "days": None,
     "desc": "Revisa publicación por publicación; en las agotadas quita el envío "
             "Full y deja el stock en 0 (primera medida autorizada).",
     "run": "Recorriendo publicaciones activas…",
     "done": "Revisión completa · agotadas marcadas",
     "idle": "Listo hasta mañana 8:00 AM"},
    {"id": "mercadolibre-boun-preguntas-reclamos", "canal": "mercadolibre",
     "nombre": "Preguntas, reclamos y facturación", "icon": "chat",
     "cad": "2× día · 9:00 AM y 4:00 PM", "hours": [9, 16], "days": None,
     "desc": "Responde compradores solo con datos de la ficha, gestiona reclamos "
             "y envía el RUT a Edgar por WhatsApp.",
     "run": "Leyendo preguntas y reclamos nuevos…",
     "done": "Bandeja respondida · facturación al día",
     "idle": "Próxima pasada a las 4:00 PM"},
    {"id": "mercadolibre-boun-promo-mensual", "canal": "mercadolibre",
     "nombre": "Campaña promo mensual (BOUN)", "icon": "tag",
     "cad": "Mensual · día 7, 1:00 PM", "hours": [13], "days": [7],
     "desc": "Crea la BOUN del mes y alinea las promociones a los precios del mes "
             "anterior. No sube ni confirma sin tu aprobación.",
     "run": "Armando la BOUN del mes…",
     "done": "BOUN del mes lista para tu revisión",
     "idle": "Programada para el día 7"},
    {"id": "denuncias-diario", "canal": "mercadolibre",
     "nombre": "Protección de marca (denuncias)", "icon": "alert",
     "cad": "Diario · 8:00 PM", "hours": [20], "days": None,
     "desc": "Busca tu marca en el Brand Protection Program, denuncia a los "
             "vendedores que se cuelgan de tus catálogos BOUN y hace seguimiento "
             "del estado de cada denuncia.",
     "run": "Detectando y denunciando infractores…",
     "done": "Infractores denunciados · estados actualizados",
     "idle": "Próxima corrida a las 8:00 PM"},
    {"id": "reporte-ventas-shopify", "canal": "shopify",
     "nombre": "Reporte de ventas Shopify", "icon": "box",
     "cad": "Diario · 7:00 AM", "hours": [7], "days": None,
     "desc": "Revisa las ventas del día anterior en Shopify (BOUN + KAT) y, si "
             "hubo, las reporta al canal #shopify de Slack con el detalle de "
             "envío para que el equipo despache.",
     "run": "Revisando ventas Shopify de ayer…",
     "done": "Ventas reportadas a #shopify",
     "idle": "Próxima corrida a las 7:00 AM"},
    {"id": "falabella-boun-inventario-diario", "canal": "falabella",
     "nombre": "Corrida diaria de contenido", "icon": "spark",
     "cad": "Diario · 11:00 PM", "hours": [23], "days": None,
     "desc": "Sube el puntaje de contenido a 100, pide reseñas y aplica el playbook "
             "de reseñas 1★. El inventario ya NO lo toca (lo hace el motor).",
     "run": "Optimizando fichas y reseñas…",
     "done": "Catálogo en puntaje 100 · reporte listo",
     "idle": "Próxima corrida a las 11:00 PM"},
    {"id": "falabella-boun-auditoria-quincenal", "canal": "falabella",
     "nombre": "Auditoría quincenal", "icon": "chart",
     "cad": "Días 1 y 15 · 9:00 AM", "hours": [9], "days": [1, 15],
     "desc": "Audita ventas, productos killers y ROAS contra la línea base. Solo "
             "lee y reporta, no modifica nada.",
     "run": "Auditando ventas y ROAS…",
     "done": "Auditoría lista vs. línea base",
     "idle": "Próxima auditoría el día 1"},
    {"id": "falabella-boun-ajuste-pauta-quincenal", "canal": "falabella",
     "nombre": "Ajuste de pauta quincenal", "icon": "target",
     "cad": "Días 1 y 16 · 5:00 PM", "hours": [17], "days": [1, 16],
     "desc": "Optimiza campañas con 15 días de resultados: pausa sin stock, recorta "
             "ACOS alto y escala el ROAS sano.",
     "run": "Recalculando campañas de Retail Media…",
     "done": "Pauta optimizada · sin stock pausado",
     "idle": "Próximo ajuste el día 1"},
]

_CEREBRO_SKILLS = [
    {"nombre": "Optimizador SEO Falabella", "icon": "search", "tag": "Chrome",
     "desc": "Optimiza títulos, descripciones y puntaje de contenido con tendencias "
             "reales de búsqueda en Colombia."},
    {"nombre": "Playbook reseñas 1★", "icon": "star", "tag": "Embebida",
     "desc": "Flujo duplicar → corregir → eliminar para neutralizar reseñas de una "
             "estrella en Falabella."},
    {"nombre": "Reportes (Word · Excel · PDF)", "icon": "file", "tag": "Documentos",
     "desc": "Genera auditorías, resúmenes de ventas y reportes operativos en "
             "formato profesional."},
]

# Pendientes MANUALES extra (opcional): se añaden vía el setting JSON
# `cerebro_alertas` (lista de {sev:'err'|'warn', title, txt}). Por defecto VACÍO:
# los pendientes ya NO se hardcodean. La fuente principal de "Pendientes de la IA"
# son ahora los heartbeats — ver `_cerebro_pendientes()`: cualquier tarea/skill que
# reporte `warn`/`err` aparece como pendiente y, cuando vuelve a correr en `ok`,
# desaparece sola. Así Sebastián solo ve fallas vigentes (regla 16-jun-2026).
_CEREBRO_ALERTAS_DEFAULT = []


def _cerebro_pendientes(tasks: list) -> list:
    """Construye la lista de "Pendientes de la IA" que ve Sebastián.

    Regla (16-jun-2026): toda tarea/skill reporta a Cerebro y los pendientes se
    auto-actualizan. Fuente:
      1) DERIVADOS de los heartbeats: cada tarea cuyo último estado sea `warn` o
         `err` se convierte en pendiente; al reportar `ok`/`run` deja de aparecer
         (auto-limpieza en la siguiente corrida, sin pendientes obsoletos).
      2) MANUALES: lo que haya en el setting `cerebro_alertas` (para pendientes que
         no estén atados a una tarea). Se pueden auto-limpiar si llevan `task_id`
         y esa tarea ya reportó `ok`.
    """
    pend, vistos = [], set()
    # 1) derivados de heartbeats
    for t in tasks:
        hb = t.get("heartbeat") or {}
        st = hb.get("status")
        if st in ("warn", "err"):
            tid = t.get("id")
            vistos.add(tid)
            cuando = hb.get("last_run") or ""
            txt = hb.get("msg") or t.get("desc") or "Sin detalle."
            if cuando:
                txt = f"{txt} · último reporte {cuando}"
            pend.append({"sev": st, "title": t.get("nombre") or tid,
                         "txt": txt, "task_id": tid, "auto": True})
    # 2) manuales del setting (si su task_id ya reportó ok/run, se omite = limpio)
    try:
        raw = db.get_setting("cerebro_alertas", "")
        manuales = json.loads(raw) if raw else []
        if not isinstance(manuales, list):
            manuales = []
    except Exception:
        manuales = []
    estados = {t.get("id"): (t.get("heartbeat") or {}).get("status") for t in tasks}
    for a in manuales:
        if not isinstance(a, dict):
            continue
        tid = a.get("task_id")
        if tid:
            if tid in vistos:        # ya está como derivado
                continue
            if estados.get(tid) in ("ok", "run"):  # resuelto → no mostrar
                continue
        pend.append(a)
    return pend


def _cerebro_estado() -> dict:
    """Heartbeats de las tareas: lo que cada skill reporta tras correr.
    Mapa {task_id: {status, msg, last_run, next_run}} guardado en el setting
    JSON `cerebro_estado`. Vacío si ninguna ha reportado todavía."""
    try:
        raw = db.get_setting("cerebro_estado", "") or "{}"
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


@app.get("/api/cerebro")
def cerebro(user: dict = Depends(_current_user)):
    """Mapa de trabajo de la IA: motor (estado real desde settings), tareas
    programadas (ficha + último heartbeat) y pendientes. Cualquier usuario."""
    canales = sorted(_sync_apply_channels())
    try:
        scan_last = json.loads(db.get_setting("sync_scan_last", "") or "{}")
    except Exception:
        scan_last = {}
    motor = {
        "sync_enabled": _sync_enabled(),
        "apply_channels": canales,
        "dry_run": not bool(canales),
        "max_delta": _sync_apply_max_delta(),
        "scan_daily": _scan_daily_enabled(),
        "scan_daily_hour": _scan_daily_hour(),
        "scan_daily_last": db.get_setting("sync_scan_daily_last", "") or None,
        "scan_reactivate": _scan_reactivate_enabled(),
        "ml_solo_bogota": _ml_solo_bogota(),
        "scan_last": scan_last,
    }
    estado = _cerebro_estado()
    ids_estaticos = {t["id"] for t in _CEREBRO_TASKS}
    tasks = []
    for t in _CEREBRO_TASKS:
        hb = estado.get(t["id"], {}) if isinstance(estado, dict) else {}
        tasks.append({**t, "heartbeat": hb})
    # AUTO-DESCUBRIMIENTO: cualquier proceso que haya reportado un heartbeat y no
    # esté en la ficha estática aparece solo (se auto-registra desde lo que envió).
    for tid, hb in (estado.items() if isinstance(estado, dict) else []):
        if tid in ids_estaticos or not isinstance(hb, dict):
            continue
        tasks.append({
            "id": tid,
            "canal": hb.get("canal") or "sistema",
            "nombre": hb.get("nombre") or tid,
            "icon": hb.get("icon") or "bolt",
            "cad": hb.get("cad") or "proceso dinámico",
            "hours": None, "days": None,
            "desc": hb.get("desc") or "Proceso reportado automáticamente al Cerebro.",
            "auto": True, "heartbeat": hb,
        })
    return {"ok": True,
            "now_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "motor": motor, "tasks": tasks,
            "skills": _CEREBRO_SKILLS, "alertas": _cerebro_pendientes(tasks)}


class HeartbeatIn(BaseModel):
    task_id: str
    status: str = "ok"          # ok | run | warn | err | remove (borra el reporte)
    msg: str = ""               # qué hizo / qué está haciendo
    next_run: Optional[str] = None
    # Auto-registro de procesos NUEVOS (opcionales): si un proceso que no está en
    # la ficha estática manda estos campos, aparece solo en el Cerebro.
    nombre: Optional[str] = None
    canal: Optional[str] = None   # mercadolibre | falabella | shopify | sistema | …
    desc: Optional[str] = None
    cad: Optional[str] = None     # cadencia legible, ej. "Diario · 6:00 AM"
    icon: Optional[str] = None    # box|chat|tag|spark|chart|target|search|star|file|bolt|clock


class AlertaDescartarIn(BaseModel):
    wompi_tx: Optional[str] = None
    task_id: Optional[str] = None
    title: Optional[str] = None


@app.post("/api/cerebro/alertas/descartar")
def cerebro_alerta_descartar(data: AlertaDescartarIn,
                             user: dict = Depends(_admin)):
    """Retira una alerta MANUAL de `cerebro_alertas` ya resuelta.

    Las alertas con `task_id` desaparecen solas cuando esa tarea reporta ok/run,
    pero las que no lo tienen (p. ej. las de Wompi, que se identifican por
    `wompi_tx`) se quedaban pegadas para siempre sin forma de quitarlas: no
    había endpoint ni botón. Filtra por cualquiera de los tres criterios."""
    crit = {k: v for k, v in
            (("wompi_tx", data.wompi_tx), ("task_id", data.task_id),
             ("title", data.title)) if v}
    if not crit:
        raise HTTPException(400, "indica wompi_tx, task_id o title")
    try:
        raw = db.get_setting("cerebro_alertas", "")
        arr = json.loads(raw) if raw else []
        if not isinstance(arr, list):
            arr = []
    except Exception:
        arr = []
    keep = [a for a in arr
            if not (isinstance(a, dict)
                    and any(a.get(k) == v for k, v in crit.items()))]
    quitadas = len(arr) - len(keep)
    if quitadas:
        db.set_setting("cerebro_alertas", json.dumps(keep[-50:]))
    if data.wompi_tx:
        db.set_setting("wompi_error::%s" % data.wompi_tx, "")
    return {"ok": True, "quitadas": quitadas, "quedan": len(keep)}


@app.post("/api/cerebro/heartbeat")
def cerebro_heartbeat(data: HeartbeatIn, key: str = "",
                      authorization: Optional[str] = Header(None)):
    """Las tareas/procesos reportan aquí su estado real tras correr. Acepta DOS
    formas de auth: (1) ?key=<BOUN_EXPORT_TOKEN> para el planificador sin sesión, o
    (2) sesión admin (Authorization: Bearer) para que las tareas que ya operan la
    web logueadas reporten sin manejar el secreto. Un proceso NUEVO que mande
    nombre/canal/desc se auto-registra y aparece solo. status='remove' lo borra."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and key == token)
    if not authed:
        try:
            u = _current_user(authorization)
            authed = bool(u and u.get("role") == "admin")
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    estado = _cerebro_estado()
    if data.status == "remove":
        estado.pop(data.task_id, None)
        db.set_setting("cerebro_estado", json.dumps(estado, ensure_ascii=False))
        return {"ok": True, "task_id": data.task_id, "removed": True}
    entry = dict(estado.get(data.task_id, {}))   # conserva meta previa
    entry.update({
        "status": data.status, "msg": data.msg, "next_run": data.next_run,
        "last_run": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    for k, v in (("nombre", data.nombre), ("canal", data.canal),
                 ("desc", data.desc), ("cad", data.cad), ("icon", data.icon)):
        if v:
            entry[k] = v
    estado[data.task_id] = entry
    db.set_setting("cerebro_estado", json.dumps(estado, ensure_ascii=False))
    return {"ok": True, "task_id": data.task_id}


# ── MAPEO DE SKU — auditoría de sincronización publicación ↔ inventario ───────
# La fuente de verdad del stock es el inventario BOUN (inventory_products). Cada
# publicación viva (ML / Falabella / Shopify) debe estar vinculada
# (inventory_links) al SKU correcto. Aquí se audita por canal y se reporta lo
# que falta mapear o está cruzado.
#
# Visitar la sección /mapeo (o llamar /api/mapeo/scan) dispara la auditoría,
# persiste el snapshot en Supabase (mapeo_pendientes) y reporta a Cerebro
# (heartbeat `mapeo-sku-diario`). La skill diaria "mapeo de sku" la corre a las
# 8:00 PM. Diseñado para extenderse a tiendas futuras: cualquier canal que
# _fetch_channel_items() sepa leer se audita solo.

_MAPEO_TASK_ID = "mapeo-sku-diario"
_MAPEO_CACHE = {"ts": 0, "data": None}
_MAPEO_LOCK = threading.Lock()
_MAPEO_TTL = 5 * 60   # 5 min: varias cargas seguidas no re-escanean los 4 canales
_MAPEO_DESC = ("Audita ML, Falabella y Shopify y verifica que cada publicación "
               "esté vinculada al SKU correcto del inventario BOUN.")


def _mapeo_link(channel: str, ext_id: str, sku: str = "") -> str:
    """Mejor URL disponible hacia la publicación, por canal."""
    ext_id = (ext_id or "").strip()
    if channel == "mercadolibre":
        return _permalink_from_mco(ext_id)
    if channel == "falabella":
        # No tenemos la URL pública; el Seller Center la encuentra por SellerSku.
        return ("https://sellercenter.falabella.com.co/products/manage?search=%s"
                % _q_(sku or ext_id))
    # Shopify: ext_id = gid de la variante; sin handle no hay URL pública directa.
    return ""


def _cerebro_set_heartbeat(task_id, status, msg, *, nombre=None, canal=None,
                           desc=None, cad=None, icon=None, next_run=None):
    """Escribe un heartbeat al Cerebro desde el backend (sin pasar por HTTP)."""
    try:
        estado = _cerebro_estado()
        entry = dict(estado.get(task_id, {}))
        entry.update({"status": status, "msg": msg, "next_run": next_run,
                      "last_run": datetime.now(timezone.utc).strftime(
                          "%Y-%m-%dT%H:%M:%SZ")})
        for k, v in (("nombre", nombre), ("canal", canal), ("desc", desc),
                     ("cad", cad), ("icon", icon)):
            if v:
                entry[k] = v
        estado[task_id] = entry
        db.set_setting("cerebro_estado", json.dumps(estado, ensure_ascii=False))
    except Exception:
        pass


def _mapeo_audit() -> dict:
    """Audita los canales contra inventory_links con DOBLE verificación:

      A) Por publicación viva → detecta `sin_mapear` y `mal_mapeado` (SKU cruzado).
      B) Por vínculo guardado → detecta `huerfano` (el vínculo apunta a una
         publicación que el canal ya NO muestra viva: id cambiado, pausada o
         eliminada). Este es el segundo método independiente.

    Además calcula una RECONCILIACIÓN por canal que debe cuadrar por partida
    doble (vivas = mapeadas + sin_mapear) y un veredicto de COHERENCIA global:
    solo es verde si todos los canales respondieron y sus conteos cuadran sin
    pendientes. Así un "0 pendientes" queda respaldado, no asumido.
    NO escribe nada (eso lo hace _mapeo_persist)."""
    from collections import defaultdict as _dd
    items, ch_status = _fetch_channel_items()
    links = db.inv_get_links()
    prods = db._sb_get("inventory_products?select=id,code,name") or []
    id2code = {p["id"]: (p.get("code") or "") for p in prods}
    code2id = {(p.get("code") or "").strip().upper(): p["id"]
               for p in prods if p.get("code")}

    # Índice de publicaciones vivas por (canal, id externo).
    live, live_by_ch = {}, _dd(int)
    for it in items:
        ch = it.get("channel") or "mercadolibre"
        ext = it.get("item_id") or ""
        if not ext:
            continue
        live[(ch, ext)] = it
        live_by_ch[ch] += 1

    # Índice de vínculos guardados por (canal, id externo).
    linkmap, links_by_ch = {}, _dd(int)
    for l in links:
        ext = l.get("ml_item_id") or ""
        if not ext:
            continue
        ch = l.get("channel") or "mercadolibre"
        linkmap[(ch, ext)] = l
        links_by_ch[ch] += 1

    pend = []

    # ── A) Recorrido por publicación viva ──
    for (ch, ext), it in live.items():
        sku = (it.get("sku") or "").strip()
        motivo, detalle = None, ""
        if (ch, ext) not in linkmap:
            motivo = "sin_mapear"
            detalle = "La publicación no está vinculada a ningún SKU del inventario."
        else:
            linked_code = (id2code.get(linkmap[(ch, ext)].get("product_id"))
                           or "").strip().upper()
            if sku.upper() and sku.upper() in code2id and sku.upper() != linked_code:
                motivo = "mal_mapeado"
                detalle = ("SKU cruzado: la publicación declara «%s» pero está "
                           "vinculada a «%s»." % (sku, linked_code or "—"))
        if not motivo:
            continue
        sugerido = id2code.get(code2id.get(sku.upper())) if sku else ""
        pend.append({
            "channel": ch, "ext_id": ext, "title": it.get("title") or ext,
            "thumb": it.get("thumbnail") or "", "link": _mapeo_link(ch, ext, sku),
            "sku_canal": sku, "qty": int(it.get("inventory") or 0),
            "price": float(it.get("price") or 0), "motivo": motivo,
            "sugerido_code": sugerido or "", "detalle": detalle,
            "_meta": {
                "title": it.get("title") or "", "thumb": it.get("thumbnail") or "",
                "qty": it.get("inventory") or 0, "price": it.get("price") or 0,
                "logistic": it.get("logistic_type") or "",
                "inv_id": it.get("inventory_id") or "", "upid": it.get("upid") or "",
            },
        })

    # ── B) Recorrido por vínculo guardado → huérfanos ──
    # Solo se juzga en canales que respondieron OK (si la API no cargó, no se
    # puede afirmar que la publicación "ya no existe").
    for (ch, ext), l in linkmap.items():
        if not ch_status.get(ch, {}).get("ok"):
            continue
        if (ch, ext) in live:
            continue
        # Listada por el canal pero no se pudo leer → no se afirma huérfano.
        if ext in set(ch_status.get(ch, {}).get("faltantes") or []):
            continue
        linked_code = id2code.get(l.get("product_id")) or ""
        pend.append({
            "channel": ch, "ext_id": ext,
            "title": l.get("ml_title") or ext,
            "thumb": l.get("ml_thumb") or "", "link": _mapeo_link(ch, ext, linked_code),
            "sku_canal": "", "qty": 0, "price": 0, "motivo": "huerfano",
            "sugerido_code": linked_code,
            "detalle": ("Vínculo huérfano: el inventario lo cree vinculado al SKU "
                        "«%s», pero el canal ya no muestra esa publicación viva "
                        "(id cambiado, pausada o eliminada)." % (linked_code or "—")),
            "_meta": {"title": l.get("ml_title") or "", "thumb": l.get("ml_thumb") or ""},
        })

    _orden = {"sin_mapear": 0, "mal_mapeado": 1, "huerfano": 2}
    pend.sort(key=lambda x: (x["channel"], _orden.get(x["motivo"], 9),
                             x["title"].lower()))

    # ── Reconciliación por canal (partida doble) ──
    recon = {}
    canales = set(list(live_by_ch) + list(links_by_ch) + list(ch_status))
    for ch in canales:
        st = ch_status.get(ch, {})
        respondio = bool(st.get("ok"))
        n_sin = sum(1 for p in pend if p["channel"] == ch and p["motivo"] == "sin_mapear")
        n_cru = sum(1 for p in pend if p["channel"] == ch and p["motivo"] == "mal_mapeado")
        n_hue = sum(1 for p in pend if p["channel"] == ch and p["motivo"] == "huerfano")
        vivas = live_by_ch.get(ch, 0)
        mapeadas = sum(1 for (c, e) in linkmap if c == ch and (c, e) in live)
        nlinks = links_by_ch.get(ch, 0)
        _falt = set(st.get("faltantes") or [])
        n_nole = sum(1 for (c, e) in linkmap if c == ch and e in _falt
                     and (c, e) not in live)
        # Cuadre por partida doble cruzando las DOS fuentes:
        #   · feed vivo:  vivas == mapeadas + sin_mapear        (toda viva está o no mapeada)
        #   · tabla links: links == mapeadas + huérfanos         (todo vínculo apunta o no a una viva)
        # La 2ª es la no trivial: si no cuadra, hay vínculos duplicados o basura.
        cuadra = (vivas == mapeadas + n_sin) and (
            not respondio or nlinks == mapeadas + n_hue + n_nole)
        ok_ch = (respondio and cuadra and n_sin == 0 and n_cru == 0
                 and n_hue == 0 and not _falt)
        recon[ch] = {
            "respondio": respondio, "error": st.get("error") or "",
            "vivas": vivas, "mapeadas": mapeadas, "links": links_by_ch.get(ch, 0),
            "sin_mapear": n_sin, "cruzados": n_cru, "huerfanos": n_hue,
            "no_leidas": len(_falt), "cuadra": cuadra, "ok": ok_ch,
        }

    coherencia = bool(recon) and all(r["ok"] for r in recon.values())
    return {
        "pendientes": pend, "channels": ch_status, "reconciliacion": recon,
        "coherencia": coherencia,
        "n_sin_mapear": sum(1 for p in pend if p["motivo"] == "sin_mapear"),
        "n_mal_mapeado": sum(1 for p in pend if p["motivo"] == "mal_mapeado"),
        "n_huerfano": sum(1 for p in pend if p["motivo"] == "huerfano"),
        "generado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def _mapeo_persist(audit: dict):
    """Upsert del snapshot en mapeo_pendientes (por channel+ext_id) y marca como
    resueltas las que ya no aparecen. Best-effort (si la tabla no existe, no
    rompe: la sección sigue funcionando con la auditoría en vivo)."""
    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        vivos = set()
        for p in audit.get("pendientes", []):
            vivos.add((p["channel"], p["ext_id"]))
            db._sb_post("mapeo_pendientes?on_conflict=channel,ext_id", {
                "channel": p["channel"], "ext_id": p["ext_id"],
                "title": p["title"], "thumb": p["thumb"], "link": p["link"],
                "sku_canal": p["sku_canal"], "qty": p["qty"], "price": p["price"],
                "motivo": p["motivo"], "sugerido_code": p["sugerido_code"],
                "detalle": p["detalle"], "visto_at": now, "resuelto": False,
                "resuelto_at": None, "resuelto_code": None}, upsert=True)
        prev = db._sb_get("mapeo_pendientes?resuelto=eq.false&"
                          "select=id,channel,ext_id") or []
        for r in prev:
            if (r.get("channel"), r.get("ext_id")) not in vivos:
                db._sb_patch("mapeo_pendientes", "id=eq.%d" % r["id"],
                             {"resuelto": True, "resuelto_at": now,
                              "resuelto_code": "(auto: ya mapeada)"})
    except Exception:
        pass


def _mapeo_run(force=False, report=True) -> dict:
    """Corre la auditoría (caché de 5 min), persiste y reporta a Cerebro."""
    with _MAPEO_LOCK:
        if (not force and _MAPEO_CACHE["data"]
                and (time.time() - _MAPEO_CACHE["ts"]) < _MAPEO_TTL):
            return _MAPEO_CACHE["data"]
        audit = _mapeo_audit()
        _mapeo_persist(audit)
        _MAPEO_CACHE["ts"] = time.time()
        _MAPEO_CACHE["data"] = audit
    if report:
        recon = audit.get("reconciliacion") or {}
        caidos = [c for c, r in recon.items() if not r.get("respondio")]
        # Resumen de cuadre por canal para el mensaje de Cerebro.
        ok_ch = sorted(c for c, r in recon.items() if r.get("ok"))
        if audit.get("coherencia"):
            _cerebro_set_heartbeat(
                _MAPEO_TASK_ID, "ok",
                "Coherencia verificada: cada publicación viva cuadra con su SKU "
                "(0 sin mapear · 0 cruzados · 0 huérfanos) en %s." % (
                    ", ".join(ok_ch) or "los canales activos"),
                nombre="Mapeo de SKU", canal="sistema", icon="bolt",
                cad="Diario · 8:00 PM", desc=_MAPEO_DESC)
        elif caidos:
            # No es verde porque un canal no respondió → verificación PARCIAL.
            _cerebro_set_heartbeat(
                _MAPEO_TASK_ID, "warn",
                "Verificación parcial: no respondió %s. %d pendiente(s) en lo "
                "auditado (%d sin mapear · %d cruzado · %d huérfano). Reintentar." % (
                    ", ".join(sorted(caidos)), len(audit["pendientes"]),
                    audit["n_sin_mapear"], audit["n_mal_mapeado"],
                    audit["n_huerfano"]),
                nombre="Mapeo de SKU", canal="sistema", icon="bolt",
                cad="Diario · 8:00 PM", desc=_MAPEO_DESC)
        else:
            _cerebro_set_heartbeat(
                _MAPEO_TASK_ID, "warn",
                "%d publicación(es) por resolver: %d sin mapear · %d SKU cruzado · "
                "%d huérfano. Revisa la sección Mapeo." % (
                    len(audit["pendientes"]), audit["n_sin_mapear"],
                    audit["n_mal_mapeado"], audit["n_huerfano"]),
                nombre="Mapeo de SKU", canal="sistema", icon="bolt",
                cad="Diario · 8:00 PM", desc=_MAPEO_DESC)
    return audit


_MAPEO_BG = {"running": False}


def _mapeo_bg_refresh():
    """Lanza la auditoría en segundo plano (una a la vez)."""
    if _MAPEO_BG["running"]:
        return
    _MAPEO_BG["running"] = True

    def _job():
        try:
            _mapeo_run(force=True)
        except Exception:
            pass
        finally:
            _MAPEO_BG["running"] = False
    threading.Thread(target=_job, daemon=True).start()


def _mapeo_snapshot_db() -> dict:
    """Último snapshot persistido (mapeo_pendientes sin resolver), para mostrar
    algo al instante tras un reinicio mientras corre la auditoría."""
    rows = db._sb_get("mapeo_pendientes?resuelto=eq.false&select=channel,ext_id,"
                      "title,thumb,link,sku_canal,qty,price,motivo,sugerido_code,"
                      "detalle,visto_at&order=channel.asc") or []
    pend = []
    for r in rows:
        r = dict(r)
        r["_meta"] = {"title": r.get("title") or "", "thumb": r.get("thumb") or "",
                      "qty": r.get("qty") or 0, "price": r.get("price") or 0}
        pend.append(r)
    gen = max([r.get("visto_at") or "" for r in rows] or [""])
    return {"pendientes": pend, "channels": {}, "reconciliacion": {},
            "coherencia": False, "generado": gen,
            "n_sin_mapear": sum(1 for p in pend if p.get("motivo") == "sin_mapear"),
            "n_mal_mapeado": sum(1 for p in pend if p.get("motivo") == "mal_mapeado"),
            "n_huerfano": sum(1 for p in pend if p.get("motivo") == "huerfano")}


def _mapeo_quitar_de_cache(ch: str, ext: str):
    """Saca una publicación ya resuelta del snapshot en memoria (sin re-escanear)."""
    d = _MAPEO_CACHE.get("data")
    if not d:
        return
    d["pendientes"] = [p for p in d.get("pendientes", [])
                       if not (p.get("channel") == ch and p.get("ext_id") == ext)]
    for k, m in (("n_sin_mapear", "sin_mapear"), ("n_mal_mapeado", "mal_mapeado"),
                 ("n_huerfano", "huerfano")):
        d[k] = sum(1 for p in d["pendientes"] if p.get("motivo") == m)


@app.get("/api/mapeo")
def mapeo_get(force: int = 0, user: dict = Depends(_current_user)):
    """Reporte de publicaciones pendientes de mapear + productos para el
    desplegable. Responde AL INSTANTE con el último snapshot y, si está viejo
    o se pide re-escanear, audita los canales en segundo plano (la lectura de
    ML con reintentos tarda 1–2 min y el proxy cortaba la petición)."""
    data = _MAPEO_CACHE.get("data")
    viejo = (not data) or (time.time() - _MAPEO_CACHE["ts"]) >= _MAPEO_TTL
    if force or viejo:
        _mapeo_bg_refresh()
    audit = data or _mapeo_snapshot_db()
    prods = db._sb_get("inventory_products?select=id,code,name&order=code.asc") or []
    # Foto por producto: la miniatura de su publicacion mas vendida (para el
    # selector con imagenes de la seccion Mapeo).
    thumb_by_pid = {}
    try:
        for l in (db._sb_get("inventory_links?select=product_id,ml_thumb,ml_sold") or []):
            th = l.get("ml_thumb") or ""
            if not th:
                continue
            pid = l.get("product_id"); sold = float(l.get("ml_sold") or 0)
            cur = thumb_by_pid.get(pid)
            if cur is None or sold > cur[0]:
                thumb_by_pid[pid] = (sold, th)
    except Exception:
        thumb_by_pid = {}
    productos = [{"id": p["id"], "code": p.get("code") or "",
                  "name": p.get("name") or "",
                  "thumb": (thumb_by_pid.get(p["id"]) or (0, ""))[1]} for p in prods]
    return {"ok": True, "generado": audit["generado"],
            "actualizando": bool(_MAPEO_BG["running"]),
            "desde_snapshot": not bool(data),
            "channels": audit["channels"], "reconciliacion": audit["reconciliacion"],
            "coherencia": audit["coherencia"], "n_sin_mapear": audit["n_sin_mapear"],
            "n_mal_mapeado": audit["n_mal_mapeado"], "n_huerfano": audit["n_huerfano"],
            "pendientes": audit["pendientes"], "productos": productos}


@app.get("/api/mapeo/count")
def mapeo_count(user: dict = Depends(_current_user)):
    """Pendientes sin resolver (badge del menú). Lee la tabla persistida; si no
    existe aún, devuelve 0."""
    try:
        rows = db._sb_get("mapeo_pendientes?resuelto=eq.false&select=id") or []
        return {"count": len(rows)}
    except Exception:
        return {"count": 0}


@app.post("/api/mapeo/scan")
def mapeo_scan(key: str = "", authorization: Optional[str] = Header(None)):
    """Fuerza la auditoría, persiste y reporta a Cerebro. Auth: ?key=
    BOUN_EXPORT_TOKEN (planificador sin sesión) o sesión admin. La usa la skill
    diaria de mapeo si corre sin abrir la web."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and key == token)
    if not authed:
        try:
            u = _current_user(authorization)
            authed = bool(u and u.get("role") == "admin")
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    audit = _mapeo_run(force=True)
    return {"ok": True, "generado": audit["generado"], "coherencia": audit["coherencia"],
            "total": len(audit["pendientes"]), "n_sin_mapear": audit["n_sin_mapear"],
            "n_mal_mapeado": audit["n_mal_mapeado"], "n_huerfano": audit["n_huerfano"],
            "reconciliacion": audit["reconciliacion"], "channels": audit["channels"]}


def _ordenes_build(d, skip_enviados):
    """Construye el payload de órdenes Shopify (BOUN+KAT) del día `d`
    (datetime.date). Salta canceladas y, si skip_enviados, las ya
    despachadas. Reutilizado por /api/shopify/ordenes-dia y /api/despachos."""
    import datetime as _dt
    co = _dt.timezone(_dt.timedelta(hours=-5))
    since = _dt.datetime.combine(d, _dt.time(0, 0, 0), co).isoformat()
    until = _dt.datetime.combine(d, _dt.time(23, 59, 59), co).isoformat()
    fields = ("id,name,created_at,total_price,subtotal_price,total_tax,"
              "currency,financial_status,fulfillment_status,line_items,"
              "shipping_address,customer,email,phone,note,cancelled_at,"
              "gateway,payment_gateway_names,shipping_lines,"
              "total_discounts,discount_codes,taxes_included")
    tiendas = {"BOUN": _SHOPIFY_SHOPS["shopify_boun"],
               "KAT": _SHOPIFY_SHOPS["shopify_kat"]}
    out = {"ok": True, "fecha": d.isoformat(), "tiendas": {}}
    tot_ord = tot_uni = 0
    tot_ing = 0.0
    for marca, shop in tiendas.items():
        tok = db.get_setting("shopify_token::%s" % shop, "")
        info = {"shop": shop, "ordenes": [], "error": None}
        if not tok:
            info["error"] = "sin token"
            out["tiendas"][marca] = info
            continue
        try:
            raw = _shopify_orders_full(shop, tok, since, until, fields)
        except Exception as e:
            info["error"] = str(e)[:120]
            out["tiendas"][marca] = info
            continue
        # Las órdenes no traen la foto del producto → mapear product_id → imagen.
        pids = []
        for o in raw:
            for li in (o.get("line_items") or []):
                if li.get("product_id"):
                    pids.append(li.get("product_id"))
        try:
            prod_img, var_img = _shopify_variant_images(shop, tok, pids)
        except Exception:
            prod_img, var_img = {}, {}
        for o in raw:
            if o.get("cancelled_at"):
                continue
            # En modo despacho, saltar las órdenes YA ENVIADAS para no
            # re-listarlas entre cortes (evita duplicados de pedidos enviados).
            if skip_enviados and (o.get("fulfillment_status")
                                  or "").lower() == "fulfilled":
                continue
            sa = o.get("shipping_address") or {}
            cust = o.get("customer") or {}
            items = []
            uni = 0
            for li in (o.get("line_items") or []):
                q = int(li.get("quantity") or 0)
                uni += q
                items.append({
                    "titulo": li.get("title") or "",
                    "variante": li.get("variant_title") or "",
                    "sku": li.get("sku") or "",
                    "cantidad": q,
                    "precio_unit": li.get("price") or "",
                    "imagen": (var_img.get(str(li.get("variant_id")))
                               or prod_img.get(str(li.get("product_id")), ""))})
            tel = (sa.get("phone") or cust.get("phone")
                   or o.get("phone") or "")
            nombre = (sa.get("name")
                      or (((cust.get("first_name") or "") + " "
                           + (cust.get("last_name") or "")).strip())
                      or "—")
            gws = [g for g in (o.get("payment_gateway_names") or []) if g]
            pago_metodo = ", ".join(gws) if gws else (o.get("gateway") or "")
            shls = o.get("shipping_lines") or []
            envio_metodo = (shls[0].get("title") if shls else "") or ""
            # Desglose de cobros al cliente (para facturar desde la ficha):
            # subtotal productos, descuentos (con código), envío cobrado e
            # impuestos. taxes_included=True → el IVA va DENTRO del total.
            def _f(x):
                try:
                    return float(x or 0)
                except Exception:
                    return 0.0
            envio_cobrado = sum(_f(s.get("discounted_price") or s.get("price"))
                                for s in shls)
            dcodes = ", ".join([str(dc.get("code") or "").strip()
                                for dc in (o.get("discount_codes") or [])
                                if dc.get("code")])
            cobros = {"subtotal": _f(o.get("subtotal_price")),
                      "descuento": _f(o.get("total_discounts")),
                      "descuento_codigo": dcodes,
                      "envio": envio_cobrado,
                      "impuestos": _f(o.get("total_tax")),
                      "impuestos_incluidos": bool(o.get("taxes_included")),
                      "total": _f(o.get("total_price"))}
            info["ordenes"].append({
                "id": o.get("id"),
                "numero": o.get("name") or "",
                "creado": o.get("created_at") or "",
                "cliente": nombre,
                "telefono": tel,
                "email": (cust.get("email") or o.get("email") or ""),
                "direccion": {
                    "linea1": sa.get("address1") or "",
                    "linea2": sa.get("address2") or "",
                    "ciudad": sa.get("city") or "",
                    "provincia": sa.get("province") or "",
                    "zip": sa.get("zip") or "",
                    "pais": sa.get("country") or ""},
                "items": items,
                "unidades": uni,
                "total": o.get("total_price") or "",
                "moneda": o.get("currency") or "COP",
                "pago": o.get("financial_status") or "",
                "pago_metodo": pago_metodo,
                "cobros": cobros,
                "envio": o.get("fulfillment_status") or "unfulfilled",
                "envio_metodo": envio_metodo,
                "nota": o.get("note") or ""})
            tot_ord += 1
            tot_uni += uni
            try:
                tot_ing += float(o.get("total_price") or 0)
            except Exception:
                pass
        out["tiendas"][marca] = info
    out["resumen"] = {"ordenes": tot_ord, "unidades": tot_uni,
                      "ingresos": tot_ing}
    return out

@app.get("/api/shopify/ordenes-dia")
def shopify_ordenes_dia(date: str = "", key: str = "", pendientes: str = "",
                        authorization: Optional[str] = Header(None)):
    """Órdenes Shopify de un día (BOUN + KAT) con detalle de envío para que el
    equipo pueda despachar. Auth: ?key=BOUN_EXPORT_TOKEN (planificador sin
    sesión) o sesión admin. `date`=YYYY-MM-DD en zona Colombia; por defecto
    AYER. La consume la skill diaria 'reporte-ventas-shopify'.
    `pendientes=1` → excluye las órdenes YA ENVIADAS (fulfillment_status
    'fulfilled') para que un pedido despachado no se vuelva a listar en el
    reporte de despacho (evita duplicados entre cortes)."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and key == token)
    if not authed:
        try:
            u = _current_user(authorization)
            authed = bool(u and u.get("role") == "admin")
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    skip_enviados = str(pendientes).strip().lower() in ("1", "true", "yes", "si", "sí")
    import datetime as _dt
    co = _dt.timezone(_dt.timedelta(hours=-5))
    try:
        if date:
            d = _dt.date.fromisoformat(date[:10])
        else:
            d = (_dt.datetime.now(co) - _dt.timedelta(days=1)).date()
    except Exception:
        return JSONResponse({"error": "fecha inválida"}, status_code=400)
    return _ordenes_build(d, skip_enviados)


# ── Tablero de DESPACHOS (compartible al equipo) ─────────────────────────────
# Token de SOLO LECTURA propio (distinto del BOUN_EXPORT_TOKEN maestro). Se
# guarda como setting 'despachos_token'; solo permite ver el tablero y marcar
# pedidos como despachados — nunca escribe inventario ni toca otros canales.
_DESPACHOS_CACHE = {"ts": 0.0, "data": None}
_DESPACHOS_TTL = 45  # seg: aunque varios del equipo tengan el tablero abierto,
# Shopify se consulta a lo sumo 1 vez cada 45s (auto-refresh liviano).


def _despachos_token():
    return (os.environ.get("BOUN_DESPACHOS_TOKEN", "")
            or db.get_setting("despachos_token", ""))


def _despachos_authed(t, authorization=None):
    want = _despachos_token()
    if want and t and t == want:
        return True
    try:
        u = _current_user(authorization)
        return bool(u and u.get("role") == "admin")
    except Exception:
        return False


def _despachos_marcas():
    try:
        return json.loads(db.get_setting("despachos_marcas", "{}") or "{}")
    except Exception:
        return {}


def _despachos_snapshot(days=10):
    """Lista plana de pedidos SIN despachar (unfulfilled) de los últimos
    `days` días, BOUN+KAT, deduplicada por (tienda,numero). 10 días para que
    un pendiente viejo NO se caiga de la ventana mientras siga sin despachar
    (con 3 días se perdían: caso #1016-#1018 del 31-jul visto el 3-ago).
    Excluye reembolsadas/anuladas. Cacheada 45s para no golpear Shopify en
    cada refresco de cada miembro del equipo."""
    now = time.time()
    c = _DESPACHOS_CACHE
    if c["data"] is not None and (now - c["ts"]) < _DESPACHOS_TTL:
        return c["data"]
    import datetime as _dt
    co = _dt.timezone(_dt.timedelta(hours=-5))
    hoy = _dt.datetime.now(co).date()
    vistos = set()
    ordenes = []
    tot_uni = 0
    tot_ing = 0.0
    for i in range(days):
        d = hoy - _dt.timedelta(days=i)
        try:
            # skip_enviados=False: los ya enviados TAMBIÉN se listan — el
            # tablero los muestra como "despachados" con su guía adjunta.
            payload = _ordenes_build(d, False)
        except Exception:
            continue
        for marca, info in (payload.get("tiendas") or {}).items():
            for o in (info.get("ordenes") or []):
                key = (marca, o.get("numero"))
                if key in vistos:
                    continue
                # Regla de Sebastián (3-ago): "Reembolsado" o preparación
                # "No se requiere" = cancelada, NO se envía ni se lista.
                # (ej. #1001 refunded/test). Parcialmente reembolsada SÍ se
                # lista (puede tener items pendientes por despachar).
                if (o.get("pago") or "").lower() in ("refunded", "voided"):
                    continue
                if (o.get("envio") or "").lower() == "restocked":
                    continue
                vistos.add(key)
                o = dict(o)
                o["tienda"] = marca
                ordenes.append(o)
                tot_uni += int(o.get("unidades") or 0)
                try:
                    tot_ing += float(o.get("total") or 0)
                except Exception:
                    pass
    data = {"ok": True, "ordenes": ordenes,
            "resumen": {"ordenes": len(ordenes), "unidades": tot_uni,
                        "ingresos": tot_ing}}
    c["ts"] = now
    c["data"] = data
    return data


_TRACKING_URLS = {
    # Transportadoras Colombia → URL de rastreo con la guía. Shopify pone el
    # link en el correo de envío del cliente.
    # OJO (11-oct-2026): interrapidisimo.com/sigue-tu-envio/?guia= ya da 404.
    # No existe enlace directo por guía: el rastreador es un buscador donde
    # el cliente escribe el número (que va en el mismo correo de envío).
    "interrapidisimo": "https://siguetuenvio.interrapidisimo.com/",
    "servientrega": ("https://mobile.servientrega.com/WebSitePortal/"
                     "RastreoEnvioDetalle.aspx?Guia={n}"),
    "coordinadora": ("https://coordinadora.com/rastreo/"
                     "rastreo-de-guia/detalle-de-rastreo-de-guia/?guia={n}"),
    "envia": "https://envia.co/#rastrear|{n}",
    "tcc": "https://tcc.com.co/rastrear-envio/?guia={n}",
    "deprisa": "https://www.deprisa.com/Tracking/?track={n}",
    "99minutos": "https://tracking.99minutos.com/search/{n}",
    # Unilogix (Flex Bogotá, mismo día): buscador, el cliente escribe la guía.
    "unilogix": "https://unilogix.com.co/rastrear-envio/",
}


def _tracking_info(guia_numero, transportadora):
    """Arma el tracking_info del fulfillment (número + empresa + URL de
    rastreo si la transportadora es conocida)."""
    num = (guia_numero or "").strip()
    if not num:
        return None
    comp = (transportadora or "").strip()
    info = {"number": num}
    if comp:
        info["company"] = comp
    key = (comp.lower().replace(" ", "").replace("í", "i")
           .replace("é", "e").replace("á", "a"))
    for k, tpl in _TRACKING_URLS.items():
        if k in key:
            info["url"] = tpl.format(n=num)
            break
    return info


def _shopify_fulfill_order(shop, tok, order_id, tracking=None):
    """Marca una orden Shopify como ENVIADA (fulfilled) notificando al
    cliente, con número de guía/transportadora si se pasan (tracking =
    dict de _tracking_info). Flujo moderno: fulfillment_orders abiertas →
    POST fulfillment con notify_customer=true. Devuelve (ok, detalle)."""
    import requests as _rq
    hd = {"X-Shopify-Access-Token": tok, "Content-Type": "application/json"}
    base = "https://%s/admin/api/2025-01" % shop
    try:
        r = _rq.get("%s/orders/%s/fulfillment_orders.json" % (base, order_id),
                    headers=hd, timeout=20)
        if r.status_code != 200:
            return False, "fulfillment_orders HTTP %d" % r.status_code
        fos = [fo for fo in (r.json().get("fulfillment_orders") or [])
               if fo.get("status") in ("open", "in_progress", "scheduled")]
        if not fos:
            return False, "sin fulfillment_orders abiertas (¿ya enviada?)"
        oks = 0
        errs = []
        for fo in fos:
            body = {"fulfillment": {
                "line_items_by_fulfillment_order": [
                    {"fulfillment_order_id": fo.get("id")}],
                "notify_customer": True}}
            if tracking:
                body["fulfillment"]["tracking_info"] = tracking
            r2 = _rq.post("%s/fulfillments.json" % base, json=body,
                          headers=hd, timeout=20)
            if r2.status_code in (200, 201):
                oks += 1
            else:
                errs.append("HTTP %d %s" % (r2.status_code, r2.text[:120]))
        if oks and not errs:
            return True, "fulfilled (%d)" % oks
        if oks:
            return True, "parcial: %s" % "; ".join(errs)[:160]
        return False, "; ".join(errs)[:200] or "sin respuesta"
    except Exception as e:
        return False, str(e)[:160]


@app.get("/api/despachos/data")
def despachos_data(t: str = "", authorization: Optional[str] = Header(None)):
    if not _despachos_authed(t, authorization):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    snap = dict(_despachos_snapshot())
    snap["marcas"] = _despachos_marcas()
    return snap


class DespachoMarcaIn(BaseModel):
    numero: str
    tienda: str = ""
    despachado: bool = True
    foto: Optional[str] = ""  # dataURL JPEG de la guía de envío (comprobante)
    order_id: Optional[str] = ""  # id Shopify → fulfill + notificar cliente
    guia_numero: Optional[str] = ""  # nº de guía → tracking en Shopify
    transportadora: Optional[str] = ""  # empresa de mensajería del envío


@app.post("/api/despachos/marcar")
def despachos_marcar(body: DespachoMarcaIn, t: str = "",
                     authorization: Optional[str] = Header(None)):
    if not _despachos_authed(t, authorization):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    import datetime as _dt
    co = _dt.timezone(_dt.timedelta(hours=-5))
    now = _dt.datetime.now(co)
    marcas = _despachos_marcas()
    # Poda: descartar marcas de más de 21 días para que el setting no crezca.
    for k in list(marcas.keys()):
        try:
            ts = _dt.datetime.fromisoformat(marcas[k].get("ts"))
            if (now - ts).days > 21:
                marcas.pop(k, None)
                db.set_setting("despachos_guia::" + k, "")
        except Exception:
            pass
    key = "%s|%s" % (body.tienda or "", body.numero or "")
    gkey = "despachos_guia::" + key
    if body.despachado:
        foto = (body.foto or "").strip()
        tiene_guia = bool(foto) or bool(marcas.get(key, {}).get("guia"))
        if foto:
            if len(foto) > 2_800_000:  # ~2.8MB dataURL: el front comprime a menos
                return JSONResponse({"error": "foto muy grande"}, status_code=413)
            if not foto.startswith("data:image/"):
                return JSONResponse({"error": "formato de foto inválido"},
                                    status_code=400)
            db.set_setting(gkey, foto)
        elif not tiene_guia:
            # La foto de la guía ES el comprobante del despacho: sin ella no
            # se marca (el equipo la toma con el celular al momento de enviar).
            return JSONResponse({"error": "falta la foto de la guía"},
                                status_code=400)
        marcas[key] = {"despachado": True, "ts": now.isoformat(),
                       "guia": tiene_guia}
        if (body.guia_numero or "").strip():
            marcas[key]["guia_num"] = (body.guia_numero or "").strip()[:40]
        if (body.transportadora or "").strip():
            marcas[key]["transp"] = (body.transportadora or "").strip()[:40]
        # Con la guía adjunta, marcar ENVIADA en Shopify → el cliente recibe
        # la notificación de envío de la tienda (la guía es el disparador).
        fulfill_ok, fulfill_msg = None, ""
        shop_key = {"BOUN": "shopify_boun", "KAT": "shopify_kat"}.get(
            (body.tienda or "").upper())
        tracking = _tracking_info(body.guia_numero, body.transportadora)
        if body.order_id and shop_key:
            shop = _SHOPIFY_SHOPS[shop_key]
            tok = db.get_setting("shopify_token::%s" % shop, "")
            if tok:
                fulfill_ok, fulfill_msg = _shopify_fulfill_order(
                    shop, tok, body.order_id, tracking)
            else:
                fulfill_ok, fulfill_msg = False, "sin token de tienda"
        marcas[key]["fulfill"] = bool(fulfill_ok)
        if not fulfill_ok and fulfill_msg:
            marcas[key]["fulfill_err"] = fulfill_msg
        _DESPACHOS_CACHE["ts"] = 0.0  # refrescar: la orden ya salió en Shopify
        db.set_setting("despachos_marcas", json.dumps(marcas))
        return {"ok": True, "marcas": marcas,
                "fulfill": fulfill_ok, "fulfill_msg": fulfill_msg}
    marcas.pop(key, None)
    db.set_setting(gkey, "")  # al reabrir, se descarta el comprobante
    _DESPACHOS_CACHE["ts"] = 0.0
    db.set_setting("despachos_marcas", json.dumps(marcas))
    return {"ok": True, "marcas": marcas}


@app.get("/api/despachos/guia")
def despachos_guia(numero: str = "", tienda: str = "", t: str = "",
                   authorization: Optional[str] = Header(None)):
    """Devuelve la foto de la guía (comprobante) de un pedido despachado."""
    if not _despachos_authed(t, authorization):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    key = "%s|%s" % (tienda or "", numero or "")
    data = db.get_setting("despachos_guia::" + key, "")
    if not data or not data.startswith("data:image/"):
        return JSONResponse({"error": "sin guía"}, status_code=404)
    try:
        head, b64 = data.split(",", 1)
        mime = head.split(":", 1)[1].split(";", 1)[0] or "image/jpeg"
        return Response(content=base64.b64decode(b64), media_type=mime,
                        headers={"Cache-Control": "private, max-age=300"})
    except Exception:
        return JSONResponse({"error": "guía corrupta"}, status_code=500)


@app.get("/api/despachos/token")
def despachos_token_get(user: dict = Depends(_admin)):
    """Token actual del tablero (admin) para armar el enlace compartible."""
    return {"token": _despachos_token(),
            "from_env": bool(os.environ.get("BOUN_DESPACHOS_TOKEN", ""))}


@app.post("/api/despachos/token")
def despachos_token_rotate(user: dict = Depends(_admin)):
    """Genera/rota el token del tablero (admin). Invalida enlaces viejos."""
    tk = secrets.token_urlsafe(15)
    db.set_setting("despachos_token", tk)
    return {"token": tk}



class MapeoAsociarIn(BaseModel):
    channel: str
    ext_id: str
    product_id: int
    title: Optional[str] = ""
    thumb: Optional[str] = ""
    qty: Optional[float] = 0
    price: Optional[float] = 0
    logistic: Optional[str] = ""
    inv_id: Optional[str] = ""
    upid: Optional[str] = ""


@app.post("/api/mapeo/asociar")
def mapeo_asociar(data: MapeoAsociarIn, user: dict = Depends(_current_user)):
    """Asocia UNA publicación pendiente al SKU elegido y la marca como resuelta."""
    ch = (data.channel or "").strip()
    ext = (data.ext_id or "").strip()
    if not ext or not data.product_id:
        raise HTTPException(400, "Faltan channel/ext_id/product_id")
    prows = db._sb_get("inventory_products?id=eq.%d&select=id,code"
                       % data.product_id) or []
    if not prows:
        raise HTTPException(404, "Producto no existe")
    ok = db.inv_link_add(data.product_id, ch, ext, {
        "title": data.title, "thumb": data.thumb, "qty": data.qty,
        "price": data.price, "logistic": data.logistic,
        "inv_id": data.inv_id, "upid": data.upid})
    if not ok:
        raise HTTPException(400, "No se pudo crear el vínculo")
    code = prows[0].get("code") or ""
    try:
        db._sb_patch("mapeo_pendientes",
                     "channel=eq.%s&ext_id=eq.%s" % (_q_(ch), _q_(ext)),
                     {"resuelto": True, "resuelto_code": code,
                      "resuelto_at": datetime.now(timezone.utc).strftime(
                          "%Y-%m-%dT%H:%M:%SZ")})
    except Exception:
        pass
    _mapeo_quitar_de_cache(ch, ext)   # refleja el cambio sin re-escanear
    return {"ok": True, "channel": ch, "ext_id": ext, "code": code}


class MapeoDesvincularIn(BaseModel):
    channel: str
    ext_id: str


@app.post("/api/mapeo/desvincular")
def mapeo_desvincular(data: MapeoDesvincularIn, user: dict = Depends(_admin)):
    """Quita un vínculo huérfano (apunta a una publicación que el canal ya no
    muestra viva). Solo admin: borra la fila de inventory_links."""
    ch = (data.channel or "").strip()
    ext = (data.ext_id or "").strip()
    if not ext:
        raise HTTPException(400, "Falta ext_id")
    ok = db.inv_link_delete(ch, ext)
    if not ok:
        raise HTTPException(400, "No se pudo quitar el vínculo")
    try:
        db._sb_patch("mapeo_pendientes",
                     "channel=eq.%s&ext_id=eq.%s" % (_q_(ch), _q_(ext)),
                     {"resuelto": True, "resuelto_code": "(huérfano quitado)",
                      "resuelto_at": datetime.now(timezone.utc).strftime(
                          "%Y-%m-%dT%H:%M:%SZ")})
    except Exception:
        pass
    _mapeo_quitar_de_cache(ch, ext)
    return {"ok": True, "channel": ch, "ext_id": ext}


# ── DENUNCIAS — Brand Protection Program (protección de marca BOUN) ───────────
# La skill diaria "detectar-denunciar-marca" (8:00 PM) busca "boun" en el BPP,
# detecta catálogos Marca:BOUN donde participa un vendedor ≠ BOUN COLOMBIA, los
# denuncia (marca registrada → producto falsificado) y los envía; luego revisa
# el estado de las denuncias de días anteriores. Cada corrida hace POST a
# /api/denuncias/report con el snapshot; esta sección lo persiste en `denuncias`
# (upsert por seller_nick+catalog_id), arma la traza en `historial`, y reporta a
# Cerebro. La sección /denuncias de la web lo muestra.

_DENUNCIAS_TASK_ID = "denuncias-diario"
_DENUNCIAS_DESC = ("Protege la marca registrada BOUN: detecta vendedores que se "
                   "cuelgan de tus catálogos y los denuncia en el Brand Protection "
                   "Program de MercadoLibre, y hace seguimiento del estado.")
# Estados que cierran el caso (la publicación cayó o ML resolvió).
_DENUNCIA_ESTADOS_RESUELTO = {"procedente", "rechazada", "publicacion_inactiva"}


def _denuncia_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DenunciaIn(BaseModel):
    seller_nick: str
    catalog_id: str
    seller_link: Optional[str] = ""
    pub_id: Optional[str] = ""
    pub_title: Optional[str] = ""
    pub_link: Optional[str] = ""
    pub_price: Optional[float] = 0
    thumb: Optional[str] = ""
    catalog_title: Optional[str] = ""
    catalog_link: Optional[str] = ""
    motivo: Optional[str] = "marca_registrada"
    tipo_infraccion: Optional[str] = "Es un producto falsificado"
    texto: Optional[str] = ""
    estado: Optional[str] = "en_proceso"
    nota: Optional[str] = ""           # nota libre para el historial de esta corrida


class DenunciasReportIn(BaseModel):
    denuncias: List[DenunciaIn] = []   # snapshot de la corrida (nuevas + revisadas)
    resumen: Optional[dict] = None     # {nuevas, en_proceso, procedentes, ...} opcional


def _denuncia_upsert(d: dict) -> dict:
    """Upsert de UNA denuncia por (seller_nick, catalog_id). Si ya existe y cambió
    el estado, agrega una entrada al historial. Best-effort."""
    nick = (d.get("seller_nick") or "").strip()
    cat = (d.get("catalog_id") or "").strip()
    if not nick or not cat:
        return {"ok": False, "error": "faltan seller_nick/catalog_id"}
    now = _denuncia_now()
    estado = (d.get("estado") or "en_proceso").strip()
    pub_link = (d.get("pub_link") or "").strip() or _permalink_from_mco(d.get("pub_id") or "")
    cat_link = (d.get("catalog_link") or "").strip() or _permalink_from_mco(cat)
    try:
        prev = db._sb_get("denuncias?seller_nick=eq.%s&catalog_id=eq.%s&select=*"
                          % (_q_(nick), _q_(cat))) or []
    except Exception:
        prev = []
    hist_nota = (d.get("nota") or "").strip()
    if prev:
        row = prev[0]
        hist = row.get("historial") or []
        if not isinstance(hist, list):
            hist = []
        cambio_estado = (row.get("estado") != estado)
        if cambio_estado or hist_nota:
            hist.append({"fecha": now, "estado": estado,
                         "nota": hist_nota or ("Estado: %s" % estado)})
        patch = {
            "seller_link": d.get("seller_link") or row.get("seller_link"),
            "pub_id": d.get("pub_id") or row.get("pub_id"),
            "pub_title": d.get("pub_title") or row.get("pub_title"),
            "pub_link": pub_link or row.get("pub_link"),
            "pub_price": d.get("pub_price") or row.get("pub_price") or 0,
            "thumb": d.get("thumb") or row.get("thumb"),
            "catalog_title": d.get("catalog_title") or row.get("catalog_title"),
            "catalog_link": cat_link or row.get("catalog_link"),
            "motivo": d.get("motivo") or row.get("motivo") or "marca_registrada",
            "tipo_infraccion": d.get("tipo_infraccion") or row.get("tipo_infraccion"),
            "texto": d.get("texto") or row.get("texto"),
            "estado": estado, "revisado_at": now, "historial": hist,
            "resuelto": estado in _DENUNCIA_ESTADOS_RESUELTO,
            "resuelto_at": now if estado in _DENUNCIA_ESTADOS_RESUELTO else row.get("resuelto_at"),
        }
        db._sb_patch("denuncias", "id=eq.%d" % row["id"], patch)
        return {"ok": True, "id": row["id"], "nuevo": False, "cambio_estado": cambio_estado}
    # Nueva denuncia
    hist = [{"fecha": now, "estado": estado,
             "nota": hist_nota or "Denuncia presentada en el BPP."}]
    db._sb_post("denuncias", {
        "seller_nick": nick, "seller_link": d.get("seller_link") or "",
        "pub_id": d.get("pub_id") or "", "pub_title": d.get("pub_title") or "",
        "pub_link": pub_link, "pub_price": d.get("pub_price") or 0,
        "thumb": d.get("thumb") or "", "catalog_id": cat,
        "catalog_title": d.get("catalog_title") or "", "catalog_link": cat_link,
        "motivo": d.get("motivo") or "marca_registrada",
        "tipo_infraccion": d.get("tipo_infraccion") or "Es un producto falsificado",
        "texto": d.get("texto") or "", "estado": estado,
        "denunciado_at": now, "revisado_at": now,
        "resuelto": estado in _DENUNCIA_ESTADOS_RESUELTO,
        "resuelto_at": now if estado in _DENUNCIA_ESTADOS_RESUELTO else None,
        "historial": hist})
    return {"ok": True, "nuevo": True}


def _denuncias_counts() -> dict:
    try:
        rows = db._sb_get("denuncias?select=estado,resuelto") or []
    except Exception:
        rows = []
    c = {"total": len(rows), "activas": 0, "en_proceso": 0, "pendiente": 0,
         "procedente": 0, "rechazada": 0, "publicacion_inactiva": 0}
    for r in rows:
        e = r.get("estado") or ""
        c[e] = c.get(e, 0) + 1
        if not r.get("resuelto"):
            c["activas"] += 1
    return c


@app.get("/api/denuncias")
def denuncias_get(user: dict = Depends(_current_user)):
    """Lista de denuncias para la sección /denuncias (más recientes primero)."""
    try:
        rows = db._sb_get("denuncias?select=*&order=denunciado_at.desc") or []
    except Exception:
        rows = []
    return {"ok": True, "generado": _denuncia_now(),
            "counts": _denuncias_counts(), "denuncias": rows}


@app.get("/api/denuncias/count")
def denuncias_count(user: dict = Depends(_current_user)):
    """Denuncias activas (en proceso / pendientes) para el badge del menú."""
    try:
        return {"count": _denuncias_counts().get("activas", 0)}
    except Exception:
        return {"count": 0}


@app.post("/api/denuncias/report")
def denuncias_report(data: DenunciasReportIn, key: str = "",
                     authorization: Optional[str] = Header(None)):
    """Recibe el snapshot diario de la skill y persiste cada denuncia (upsert por
    seller_nick+catalog_id, con traza en historial). Reporta a Cerebro.
    Auth: ?key=BOUN_EXPORT_TOKEN (planificador sin sesión) o sesión admin."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and key == token)
    if not authed:
        try:
            u = _current_user(authorization)
            authed = bool(u and u.get("role") == "admin")
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    nuevas = cambios = 0
    errores = []
    for d in (data.denuncias or []):
        try:
            r = _denuncia_upsert(d.dict())
            if r.get("ok"):
                if r.get("nuevo"):
                    nuevas += 1
                elif r.get("cambio_estado"):
                    cambios += 1
            else:
                errores.append(r.get("error"))
        except Exception as e:
            errores.append(str(e)[:120])
    c = _denuncias_counts()
    # Heartbeat a Cerebro: resumen del día y seguimiento de las activas.
    msg = ("%d denuncia(s) presentada(s) hoy · %d con cambio de estado · "
           "%d activa(s) en seguimiento (%d en proceso · %d procedentes · "
           "%d publicaciones caídas)." % (
               nuevas, cambios, c.get("activas", 0), c.get("en_proceso", 0),
               c.get("procedente", 0), c.get("publicacion_inactiva", 0)))
    _cerebro_set_heartbeat(_DENUNCIAS_TASK_ID, "ok", msg,
                           nombre="Protección de marca (denuncias)",
                           canal="mercadolibre", icon="alert",
                           cad="Diario · 8:00 PM", desc=_DENUNCIAS_DESC)
    return {"ok": True, "nuevas": nuevas, "cambios": cambios,
            "counts": c, "errores": [e for e in errores if e]}


# ── MARÍA JOSÉ — Liquidación de productos propios ────────────────────────────
# Separa de las ventas totales lo que corresponde a los productos propios de
# María José (inventory_products.owner = 'MARIA_JOSE'), descuenta los costos
# reales de venta (comisión real + retención, envío y publicidad real por ítem)
# y lleva el SALDO que se le debe menos los abonos ya pagados, además de CUÁNDO
# libera cada plataforma el dinero.  Persiste en mj_ventas / mj_abonos.

_MJ_TASK_ID = "maria-jose-liquidacion"
_MJ_DESC = ("Liquidación de los productos propios de María José: separa sus "
            "ventas de cada plataforma, descuenta los costos reales (comisión, "
            "envío y publicidad) y lleva el saldo a pagar y la liberación del "
            "dinero por plataforma.")
_MJ_CACHE = {"ts": 0.0}
_MJ_TTL = 10 * 60
_MJ_LOCK = threading.Lock()


def _mj_setting_f(key, default):
    try:
        return float(db.get_setting(key, "") or default)
    except Exception:
        return float(default)


def _mj_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Tramos de cupo de María José ────────────────────────────────────────────
# Un producto con cupo (mj_qty) puede recibir mercancía de ella en VARIOS
# embarques. Cada llegada es un TRAMO {qty, anchor}: sus unidades solo pueden
# consumirse con ventas hechas DESDE la fecha de arribo de ese embarque. Antes
# el cupo se sumaba al único mj_anchor (viejo) y las unidades nuevas se
# "llenaban" con ventas de BOUN de meses atrás (3-nov-2026: 8 ventas KAT ASTRO
# de jul/ago, +$8,87M falsos). Se guardan en app_settings "mj_tramos" como
# {"<product_id>": [{"qty": n, "anchor": "YYYY-MM-DD"}, ...]}.
_MJ_TRAMOS_KEY = "mj_tramos"
# Corrección del 3-nov-2026 (embarque #2 "kat areneros 100" arribado ese día):
# ASTRO = 4 u. desde 1-jul + 8 u. nuevas desde 3-nov; COSMOS = 2 u. desde 3-nov.
_MJ_TRAMOS_SEED = {"36": [{"qty": 4, "anchor": "2026-07-01"},
                          {"qty": 8, "anchor": "2026-11-03"}],
                   "35": [{"qty": 2, "anchor": "2026-11-03"}]}


def _mj_tramos_get() -> dict:
    try:
        raw = db.get_setting(_MJ_TRAMOS_KEY, "")
    except Exception:
        raw = ""
    if not raw:
        try:
            db.set_setting(_MJ_TRAMOS_KEY, json.dumps(_MJ_TRAMOS_SEED))
        except Exception:
            pass
        return json.loads(json.dumps(_MJ_TRAMOS_SEED))
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _mj_tramos_set(d: dict):
    try:
        db.set_setting(_MJ_TRAMOS_KEY, json.dumps(d))
    except Exception:
        pass


def _mj_tramos_for(pid, qty, anchor, tramos: dict) -> list:
    """Tramos válidos de un producto, cuadrados contra su cupo total."""
    tr = []
    for t in (tramos.get(str(pid)) or []):
        try:
            tq = float(t.get("qty") or 0)
        except (TypeError, ValueError):
            tq = 0.0
        if tq > 0:
            tr.append({"qty": tq, "anchor": (str(t.get("anchor") or "")[:10]
                                             or None)})
    if not tr:
        return [{"qty": float(qty), "anchor": anchor}]
    tr.sort(key=lambda t: t["anchor"] or "")
    diff = float(qty) - sum(t["qty"] for t in tr)
    if abs(diff) > 1e-9:                 # cupo editado a mano → el 1er tramo absorbe
        tr[0]["qty"] = max(0.0, tr[0]["qty"] + diff)
    return [t for t in tr if t["qty"] > 0] or [{"qty": float(qty),
                                                "anchor": anchor}]


def _mj_targets() -> dict:
    """Objetivos de María José: publicaciones e identificadores por canal.

    Devuelve {ml:{item_id:info}, fa:{sku:info}, codes:{CODIGO:info}, has:bool}
    donde info = {product_id, code, name, thumb}.  Las ventas se atribuyen a MJ
    por item_id (ML), por SellerSku (Falabella) o por SKU/código BOUN (Shopify).
    """
    try:
        prods = db._sb_get("inventory_products?owner=eq.MARIA_JOSE"
                           "&select=id,code,name,mj_qty,mj_anchor") or []
    except Exception:
        prods = []
    by_id = {p["id"]: p for p in prods}
    codes, ml, fa, meta = {}, {}, {}, {}
    ml_kat = {}   # publicaciones de María en la 2ª cuenta ML (KATNOLOGY)
    for p in prods:
        # mj_qty <= 0 o null = "todas las unidades" (sin tope).
        try:
            q = float(p.get("mj_qty")) if p.get("mj_qty") is not None else None
        except (TypeError, ValueError):
            q = None
        meta[p["id"]] = {"qty": (q if (q is not None and q > 0) else None),
                         "anchor": (str(p.get("mj_anchor"))[:10]
                                    if p.get("mj_anchor") else None),
                         "code": p.get("code", ""), "name": p.get("name", "")}
        c = str(p.get("code") or "").strip().upper()
        if c:
            codes[c] = {"product_id": p["id"], "code": p.get("code", ""),
                        "name": p.get("name", ""), "thumb": ""}
    try:
        links = db.inv_get_links() or []
    except Exception:
        links = []
    for l in links:
        pid = l.get("product_id")
        if pid not in by_id:
            continue
        ext = str(l.get("ml_item_id") or "")
        if not ext:
            continue
        ch = l.get("channel") or "mercadolibre"
        info = {"product_id": pid, "code": by_id[pid].get("code", ""),
                "name": l.get("ml_title") or by_id[pid].get("name", ""),
                "thumb": l.get("ml_thumb") or ""}
        if ch == "mercadolibre":
            ml[ext] = info
        elif ch == "mercadolibre_kat":
            ml_kat[ext] = info
        elif ch == "falabella":
            fa[ext] = info
        c = str(by_id[pid].get("code") or "").strip().upper()
        if c in codes and not codes[c]["thumb"] and info["thumb"]:
            codes[c]["thumb"] = info["thumb"]

    # ── COMBOS con componentes de María José ────────────────────────────
    # Un combo (p. ej. ASTROKRONCHFLOW) suele ser un producto de BOUN, pero
    # sus componentes pueden ser de María.  Aquí se indexan las publicaciones
    # de esos combos para que _mj_sync DESPIECE la venta: a María se le
    # atribuye la parte de SUS componentes, prorrateando el bruto y los
    # costos por el peso de cada componente (precio individual publicado ×
    # cantidad; respaldo: costo landed).  La parte de componentes BOUN no
    # se atribuye.  El cupo (mj_qty) de cada componente aplica igual.
    ml_combo, fa_combo, code_combo = {}, {}, {}
    ml_kat_combo = {}
    try:
        cdefs = _combos_def() or {}
    except Exception:
        cdefs = {}
    if cdefs and prods:
        try:
            allp = db._sb_get("inventory_products?select=id,code,name,"
                              "cost_product,cost_shipping") or []
        except Exception:
            allp = []
        p_by_code = {str(p.get("code") or "").strip().upper(): p
                     for p in allp}
        # Precio individual por producto = MENOR precio ML publicado (>0):
        # la publicación suelta es más barata que las de combo/multipack.
        minpr, thumb_by_pid = {}, {}
        for l in links:
            pid = l.get("product_id")
            try:
                pr = float(l.get("ml_price") or 0)
            except (TypeError, ValueError):
                pr = 0.0
            if pr > 0 and (pid not in minpr or pr < minpr[pid]):
                minpr[pid] = pr
            if l.get("ml_thumb") and pid not in thumb_by_pid:
                thumb_by_pid[pid] = l["ml_thumb"]
        for ccode, comps in cdefs.items():
            cu = str(ccode).strip().upper()
            cp_rows, any_mj = [], False
            for cdef in (comps or []):
                pr_row = p_by_code.get(
                    str(cdef.get("codigo") or "").strip().upper())
                if not pr_row:
                    cp_rows = []
                    break
                pid = pr_row["id"]
                mj = pid in by_id
                any_mj = any_mj or mj
                price = minpr.get(pid) or (
                    float(pr_row.get("cost_product") or 0)
                    + float(pr_row.get("cost_shipping") or 0))
                cant = int(cdef.get("cant") or 1)
                cp_rows.append({
                    "product_id": pid, "code": pr_row.get("code", ""),
                    "name": pr_row.get("name", ""),
                    "thumb": thumb_by_pid.get(pid, ""), "cant": cant,
                    "mj": mj, "w": max(float(price or 0), 0.0) * cant})
            if not cp_rows or not any_mj:
                continue
            tw = sum(x["w"] for x in cp_rows)
            tc = sum(x["cant"] for x in cp_rows) or 1
            for x in cp_rows:
                x["wshare"] = (x["w"] / tw) if tw > 0 else (x["cant"] / tc)
            cinfo = {"code": ccode, "comps": cp_rows}
            code_combo[cu] = cinfo
            combo_prod = p_by_code.get(cu)
            if not combo_prod:
                continue
            for l in links:
                if l.get("product_id") != combo_prod["id"]:
                    continue
                ext = str(l.get("ml_item_id") or "")
                if not ext:
                    continue
                ch = l.get("channel") or "mercadolibre"
                if ch == "mercadolibre":
                    ml_combo[ext] = cinfo
                elif ch == "mercadolibre_kat":
                    ml_kat_combo[ext] = cinfo
                elif ch == "falabella":
                    fa_combo[ext] = cinfo
    return {"ml": ml, "fa": fa, "codes": codes, "meta": meta,
            "ml_kat": ml_kat, "ml_kat_combo": ml_kat_combo,
            "ml_combo": ml_combo, "fa_combo": fa_combo,
            "code_combo": code_combo, "has": bool(prods)}


def _mj_ml_ad_cost(s, item_ids, since_d, until_d) -> dict:
    """{item_id → gasto REAL de Product Ads (Product Ads) en el rango}.

    Usa el reporte de ítems del anunciante:
      /advertising/advertisers/{adv}/product_ads/items?metrics=cost  (paginado).
    Devuelve el costo de TODOS los ítems anunciados (no solo los links de MJ),
    porque la publicación vendida puede diferir del link actual. La API de Ads
    sólo admite rangos <= 90 días, así que se capa.  Header Api-Version:1 SOLO
    en estas peticiones (no contaminar orders/search ni el detalle de orden)."""
    out = {}
    try:
        from ml_scraper import ML_API
        import datetime as _dt
        _adh = {"Api-Version": "1"}
        a = s.get(f"{ML_API}/advertising/advertisers?product_id=PADS",
                  headers=_adh, timeout=12)
        adv_id = None
        if a.status_code == 200:
            arr = a.json().get("advertisers", [])
            if arr:
                adv_id = arr[0].get("advertiser_id")
        if not adv_id:
            return out
        # Rango <= 90 días (la API rechaza más).
        try:
            d2 = _dt.date.fromisoformat(until_d)
            d1 = _dt.date.fromisoformat(since_d)
        except Exception:
            d2 = _dt.date.today(); d1 = d2 - _dt.timedelta(days=89)
        if (d2 - d1).days > 89:
            d1 = d2 - _dt.timedelta(days=89)
        df, dtt = d1.isoformat(), d2.isoformat()
        offset = 0
        while True:
            r = s.get(f"{ML_API}/advertising/advertisers/{adv_id}/product_ads/"
                      f"items?date_from={df}&date_to={dtt}&metrics=cost"
                      f"&limit=50&offset={offset}", headers=_adh, timeout=25)
            if r.status_code != 200:
                break
            j = r.json()
            res = j.get("results", []) or []
            for it in res:
                iid = it.get("item_id")
                c = float((it.get("metrics") or {}).get("cost") or 0)
                if iid and c:
                    out[str(iid)] = out.get(str(iid), 0.0) + c
            total = j.get("paging", {}).get("total", 0)
            offset += 50
            if offset >= total or not res:
                break
    except Exception:
        pass
    return out


def _mj_ml_release(s, oid, od, co):
    """Fecha de liberación, estado y CARGOS REALES de una orden de ML.

    OJO: ni /orders ni /orders/{id} traen money_release_date.  El dato vive en
    el pago.  El endpoint de MercadoPago (/v1/payments/{id}) devuelve la fecha
    Y el estado real `money_release_status` ('released' = ya disponible); el de
    ML /collections/{id} da la fecha pero deja el estado en null.  Se usa MP
    primero (fecha + estado) y /collections como respaldo de fecha.

    De paso, ese mismo pago trae `charges_details`, que es la ÚNICA fuente de
    verdad de lo que ML realmente le descuenta al vendedor (verificado contra
    el panel "Venta en Mercado Libre" el 8-jul-2026, orden 2000017325719020):

        coupon_fee                     type=coupon    → "Descuento a tu
                                                        contraparte" (cupón
                                                        financiado por BOUN)
        tax_withholding-fuente         type=tax       → ReteFuente
        tax_withholding-iva            type=tax       → ReteIVA
        tax_withholding-inscription_iva type=tax      → ⚠️ NO se descuenta del
                                                        neto: es el IVA que el
                                                        vendedor declara. Si se
                                                        suma, el neto se hunde.
        meli_fee                       type=fee       → "Cargo por venta"
        shp_fulfillment                type=shipping  → "Cargo por envío"

    y `amounts.collector.net_received` es literalmente el "Total a recibir".

    Devuelve (fecha|None, liberado_bool, cargos_dict).  `cargos["ok"]` indica
    si se pudieron leer; si es False el llamador debe usar sus estimaciones."""
    import datetime as _dt
    from ml_scraper import ML_API
    pids = [p.get("id") for p in (od.get("payments") or []) if p.get("id")]
    if not pids:
        try:
            r = s.get(f"{ML_API}/orders/{oid}", timeout=12)
            if r.status_code == 200:
                pids = [p.get("id") for p in (r.json().get("payments") or [])
                        if p.get("id")]
        except Exception:
            pass
    best, released = None, False
    cg = {"ok": False, "descuento": 0.0, "retencion": 0.0,
          "comision": 0.0, "envio": 0.0, "neto": 0.0, "refunded": 0.0,
          "cubierto": 0.0}
    for pid in pids:
        mr, st = "", ""
        try:
            r = s.get(f"https://api.mercadopago.com/v1/payments/{pid}",
                      timeout=12)
            if r.status_code == 200:
                b = r.json()
                mr = b.get("money_release_date") or ""
                st = b.get("money_release_status") or ""
                # Un pago CANCELADO o RECHAZADO (p. ej. el comprador reintento
                # con otro cupon) nunca se le cobro al vendedor: sus cargos no
                # cuentan. Sumarlos duplicaba el descuento por cupon.
                if (b.get("status") or "") not in ("cancelled", "rejected"):
                    _mj_ml_charges(b, cg)
                # Devolución: monto reembolsado al comprador (COP). El pago de
                # MercadoPago trae el acumulado en transaction_amount_refunded;
                # respaldo: sumar los reembolsos del arreglo `refunds`.
                #
                # Reembolso CUBIERTO por MercadoLibre (Compra Protegida /
                # BPP): status_detail "bpp_covered". ML le devuelve el dinero
                # al comprador con plata PROPIA y el vendedor conserva su neto
                # (el panel dice "Descartamos el producto. Te acreditamos el
                # dinero" y el total de la venta sigue igual). Eso NO es una
                # devolucion para Maria: no se descuenta. Verificado 21-oct-2026
                # en la orden 2000018744823108 (net_received 149.033,93 intacto).
                # OJO: "bpp_refunded" es distinto: el reembolso pasa por el flujo
                # BPP pero se le cobra al vendedor (total $0) -> SI es devolucion.
                try:
                    _ref, _cub = 0.0, 0.0
                    _pd = str(b.get("status_detail") or "")
                    _rl = b.get("refunds") if isinstance(
                        b.get("refunds"), list) else []
                    for x in _rl:
                        _a = float(x.get("amount") or 0)
                        _sd = str(((x.get("metadata") or {})
                                   .get("status_detail")) or _pd)
                        if _sd == "bpp_covered":
                            _cub += _a
                        else:
                            _ref += _a
                    if not _rl:
                        _ref = float(b.get("transaction_amount_refunded") or 0)
                        if _pd == "bpp_covered":
                            _cub, _ref = _ref, 0.0
                    cg["refunded"] += _ref
                    cg["cubierto"] += _cub
                except Exception:
                    pass
        except Exception:
            pass
        if not mr:
            try:
                r = s.get(f"{ML_API}/collections/{pid}", timeout=12)
                if r.status_code == 200:
                    b = r.json()
                    mr = b.get("money_release_date") or ""
                    st = st or (b.get("money_release_status") or "")
            except Exception:
                pass
        if st == "released":
            released = True
        if mr:
            try:
                # Fecha TAL CUAL la reporta ML/MP (su propia zona, -04:00), sin
                # convertir a Colombia: convertir corría la fecha 1 día (una
                # liberación a las 00:02 -04:00 caía el día anterior en -05:00),
                # haciéndola no coincidir con lo que ML le muestra al vendedor.
                d = _dt.date.fromisoformat(mr[:10])
                if best is None or d > best:
                    best = d
            except Exception:
                pass
    return best, released, cg


def _mj_ml_charges(pago: dict, cg: dict) -> None:
    """Acumula en `cg` los cargos reales de un pago de MercadoPago.
    Ver la tabla de nombres en el docstring de _mj_ml_release."""
    det = pago.get("charges_details") or []
    if not det:
        return
    for c in det:
        name = str(c.get("name") or "")
        typ = str(c.get("type") or "")
        am = c.get("amounts") or {}
        try:
            monto = float(am.get("original") or 0) - float(am.get("refunded") or 0)
        except Exception:
            continue
        if monto <= 0:
            continue
        if typ == "coupon":
            # SOLO `coupon_fee` es el "Descuento a tu contraparte": lo que ML le
            # cobra al vendedor por el cupón que BOUN financia. Los otros cargos
            # type=coupon NO son costo del vendedor y NO deben restarse:
            #   • coupon_code   → el valor del cupón que ve el comprador.
            #   • coupon_rebate → la parte que subsidia MercadoLibre (va a favor
            #                     del vendedor, no en contra).
            # Sumarlos todos inflaba el descuento (p.ej. mostraba −$56.260 en vez
            # de −$19.400, o −$4.321 cuando el costo real era $0) y hundía el
            # neto de María. Verificado contra transaction_details.net_received_amount
            # de MercadoPago en 3 órdenes (ago-2026): solo coupon_fee cuadra.
            if name != "coupon_fee":
                continue
            cg["descuento"] += monto
        elif typ == "tax":
            # inscription_iva NO lo descuenta ML del neto (es el IVA a declarar).
            if "inscription_iva" in name:
                continue
            cg["retencion"] += monto
        elif typ == "fee":
            cg["comision"] += monto
        elif typ == "shipping":
            cg["envio"] += monto
        else:
            continue
        cg["ok"] = True
    try:
        cg["neto"] += float(((pago.get("amounts") or {})
                             .get("collector") or {}).get("net_received") or 0)
    except Exception:
        pass


def _mj_ml_shipping(s, shipment_id) -> float:
    """Costo de envío que asume el vendedor para un envío de ML (best-effort)."""
    if not shipment_id:
        return 0.0
    try:
        from ml_scraper import ML_API
        r = s.get(f"{ML_API}/shipments/{shipment_id}/costs", timeout=12)
        if r.status_code == 200:
            j = r.json()
            tot = 0.0
            for sd in (j.get("senders") or []):
                tot += float(sd.get("cost") or 0)
                tot -= float(sd.get("compensation") or 0)
            return round(max(tot, 0.0), 2)
    except Exception:
        pass
    return 0.0


# Costos de un envio ML: {shipment_id: (costo_vendedor, pago_comprador)}. Los
# costos de un envio ya despachado no cambian, asi que se cachean en memoria
# para no repetir la consulta en cada corrida (solo respuestas 200).
_MJ_SHIP_CACHE = {}


def _mj_ml_ship_costs(s, shipment_id):
    """(costo_vendedor, pago_comprador) de un envio ML, o None si no se pudo
    leer. /shipments/{id}/costs trae `senders[].cost` (lo que asume el
    vendedor) y `receiver.cost` (lo que pago el comprador por el envio)."""
    if not shipment_id:
        return None
    key = str(shipment_id)
    if key in _MJ_SHIP_CACHE:
        return _MJ_SHIP_CACHE[key]
    try:
        from ml_scraper import ML_API
        r = s.get(f"{ML_API}/shipments/{shipment_id}/costs", timeout=12)
        if r.status_code != 200:
            return None
        j = r.json() or {}
        sc = 0.0
        for sd in (j.get("senders") or []):
            sc += float(sd.get("cost") or 0)
            sc -= float(sd.get("compensation") or 0)
        rc = float((j.get("receiver") or {}).get("cost") or 0)
        out = (round(max(sc, 0.0), 2), round(max(rc, 0.0), 2))
        if len(_MJ_SHIP_CACHE) > 5000:
            _MJ_SHIP_CACHE.clear()
        _MJ_SHIP_CACHE[key] = out
        return out
    except Exception:
        return None


def _mj_env_real(cg_ok, cg_envio, costs):
    """Costo de envio que REALMENTE asume el vendedor en una orden ML.
    Devuelve (envio, fuente) con fuente 'cg' (cargo de MercadoPago) o 'api'.

    MercadoPago cobra en `shp_fulfillment` el envio COMPLETO (parte del
    vendedor + parte del comprador) y ML abona aparte el "Pago de Mercado
    Envios a cargo del comprador". Si se resta el cargo completo, al vendedor
    se le descuenta tambien lo que pago el comprador (p. ej. cobro $28.380,
    comprador $17.880 -> el costo real es $10.500). Por eso al cargo de MP se
    le resta lo que pago el comprador, sin bajar nunca del costo del vendedor
    que reporta ML (asi se conservan otros cargos de envio reales, como el de
    una devolucion)."""
    cg_envio = float(cg_envio or 0)
    if cg_ok and cg_envio:
        env = cg_envio
        if costs:
            sc, rc = costs
            if rc > 0 and env > sc + 0.5:
                env = max(env - rc, sc)
        return round(env, 2), "cg"
    return (float(costs[0]) if costs else 0.0), "api"


def _mj_upsert_row(row: dict) -> bool:
    """Upsert idempotente de una fila de mj_ventas por (plataforma, orden, ítem)."""
    flt = ("mj_ventas?plataforma=eq.%s&order_id=eq.%s&item_id=eq.%s&select=id"
           % (_q_(row["plataforma"]), _q_(str(row["order_id"])),
              _q_(str(row.get("item_id") or ""))))
    try:
        prev = db._sb_get(flt) or []
    except Exception:
        prev = []
    payload = dict(row)
    payload["updated_at"] = _mj_now()
    if prev:
        return db._sb_patch("mj_ventas", "id=eq.%d" % prev[0]["id"], payload)
    return bool(db._sb_post("mj_ventas", payload))


def _mj_sync(window_days=None) -> dict:
    """Recolecta las ventas de los productos de María José en los 3 canales,
    calcula los costos reales y hace upsert en mj_ventas.  Devuelve resumen."""
    from config import RETENCION_FUENTE
    import datetime as _dt
    tg = _mj_targets()
    # Purga de huérfanas: borra de la liquidación las ventas de productos que YA
    # no están marcados como de María José (p. ej. se desmarcaron). Así la
    # sección refleja exactamente los productos marcados ahora.
    try:
        mj_pids = [int(p) for p in (tg.get("meta", {}) or {}).keys()]
        if mj_pids:
            db._sb_delete("mj_ventas", "product_id=not.in.(%s)"
                          % ",".join(str(p) for p in mj_pids))
        else:
            db._sb_delete("mj_ventas", "id=gte.0")   # ninguno marcado → limpiar todo
    except Exception:
        pass
    if not tg["has"]:
        return {"ok": True, "n": 0,
                "note": "Aún no hay productos marcados como de María José."}
    co = _dt.timezone(_dt.timedelta(hours=-5))
    # Costos de envio ya consultados (persisten entre reinicios del proceso).
    if not _MJ_SHIP_CACHE:
        try:
            for _k, _v in (json.loads(
                    db.get_setting("mj_ship_costs", "") or "{}") or {}).items():
                _MJ_SHIP_CACHE[str(_k)] = (float(_v[0]), float(_v[1]))
        except Exception:
            pass
    _ship_n0 = len(_MJ_SHIP_CACHE)
    wd = int(window_days or _mj_setting_f("mj_window_days", 120))
    # Extender la ventana para cubrir desde la marca (anchor) más antigua de un
    # producto con cupo, así no se subcuenta lo vendido desde que se asignó.
    try:
        anchors = [m["anchor"] for m in tg.get("meta", {}).values()
                   if m.get("qty") and m.get("anchor")]
        if anchors:
            old = min(anchors)
            days_since = (_dt.date.today() - _dt.date.fromisoformat(old)).days
            wd = min(max(wd, days_since + 2), 400)
    except Exception:
        pass
    to_d = _dt.datetime.now(co)
    from_d = (to_d - _dt.timedelta(days=wd)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    since = from_d.strftime("%Y-%m-%dT%H:%M:%S.000-05:00")
    until = to_d.strftime("%Y-%m-%dT%H:%M:%S.000-05:00")
    since_d, until_d = from_d.date().isoformat(), to_d.date().isoformat()
    today = to_d.date()
    rows, errores = [], []
    # Devoluciones ML por orden: {order_id: fracción_reembolsada (0..1)}.
    ml_refund = {}
    # Completitud POR CANAL: la limpieza de filas obsoletas (más abajo) SOLO
    # puede borrar las ventas de un canal si ese canal devolvió un corte
    # COMPLETO y sin errores en esta corrida. Si un canal falla o pagina
    # parcial (token vencido, 5xx, rate-limit), su historial NO se toca; así un
    # fallo transitorio deja de borrar ventas y hundir el saldo. Por defecto
    # cada canal es "incompleto" y solo se marca completo al terminar OK.
    ml_complete = False
    fa_complete = False
    shopify_ok = set()

    # ── MercadoLibre (comisión real = sale_fee · liberación = money_release_date) ──
    # Se leen las DOS cuentas de MercadoLibre: BOUN COLOMBIA (token principal) y
    # KATNOLOGY (2ª cuenta, token ml_kat_*). Las publicaciones de María en KAT
    # vienen de inventory_links channel=mercadolibre_kat y sus ventas se guardan
    # con plataforma 'mercadolibre_kat' (mismos costos reales, cupo y limpieza
    # por canal: si KAT falla, su historial NO se toca).
    ml_complete_by = {}
    _ML_ACCTS = []
    try:
        from ml_scraper import _ml_session_auth as _auth_boun
        _ML_ACCTS.append(("mercadolibre", "ML", _auth_boun,
                          tg["ml"], tg.get("ml_combo", {})))
    except Exception as e:
        errores.append("ML: %s" % str(e)[:90])
    try:
        from ml_scraper import _ml_kat_session_auth as _auth_kat
        _ML_ACCTS.append(("mercadolibre_kat", "ML KAT", _auth_kat,
                          tg.get("ml_kat", {}), tg.get("ml_kat_combo", {})))
    except Exception:
        pass
    for _plat, _lbl, _auth, ml_set, ml_combo in _ML_ACCTS:
        if not (ml_set or ml_combo):
            continue
        try:
            from ml_scraper import ML_API as _MLAPI
            s, uid = _auth()
            if not s:
                errores.append("%s sin conexión" % _lbl)
            else:
                # Asegurar versión por defecto (otras secciones pueden dejar
                # "Api-Version: 1" pegado y eso oculta money_release_date).
                try:
                    s.headers.pop("Api-Version", None)
                except Exception:
                    pass
                ad_cost = _mj_ml_ad_cost(s, list(ml_set.keys()),
                                         since_d, until_d)
                # 'cancelled' NO va aquí: una orden cancelada puede traer un
                # reembolso (devolución) que hay que reflejar como línea
                # negativa. Se filtra más abajo solo si además NO hubo dinero.
                _NO = {"invalid", "payment_required", "payment_in_process"}
                tmp, units_by_item = [], {}
                offset, seen = 0, set()
                ml_paged_ok = True   # se vuelve False si una página falla
                while True:
                    r = s.get(f"{_MLAPI}/orders/search?seller={uid}"
                              f"&order.date_created.from={since}"
                              f"&order.date_created.to={until}"
                              f"&sort=date_desc&limit=50&offset={offset}",
                              timeout=20)
                    if r.status_code != 200:
                        # ML tope duro: offset máx 10.000 (offset+limit>10000 →
                        # 400). Es el FIN de resultados legibles, NO un fallo:
                        # las órdenes de María caen dentro del rango leído (van
                        # date_desc), así que se considera COMPLETO y la limpieza
                        # de filas obsoletas SÍ debe correr. Solo un no-200 ANTES
                        # del tope es un error real que bloquea la limpieza.
                        if offset >= 10000:
                            break                 # ml_paged_ok queda True
                        errores.append("%s orders HTTP %d (offset %d)"
                                       % (_lbl, r.status_code, offset))
                        ml_paged_ok = False
                        break
                    d = r.json()
                    res = d.get("results", [])
                    for od in res:
                        oid = str(od.get("id") or "")
                        if not oid or oid in seen:
                            continue
                        seen.add(oid)
                        if (od.get("status") or "") in _NO:
                            continue
                        oi_mj = [oi for oi in od.get("order_items", [])
                                 if str((oi.get("item") or {}).get("id")
                                        or "") in ml_set
                                 or str((oi.get("item") or {}).get("id")
                                        or "") in ml_combo]
                        if not oi_mj:
                            continue
                        dc = od.get("date_created") or ""
                        try:
                            fecha = _dt.datetime.fromisoformat(
                                dc.replace("Z", "+00:00")).astimezone(
                                co).date()
                        except Exception:
                            fecha = today
                        rel, rel_done, cg = _mj_ml_release(s, oid, od, co)
                        ship_id = (od.get("shipping") or {}).get("id")
                        # Los cargos de MP son de la ORDEN completa. Se reparten
                        # entre los ítems de MJ en proporción a su bruto sobre
                        # el bruto total de la orden (que puede traer ítems que
                        # NO son de María José).
                        gross_ord = sum(
                            float(x.get("unit_price") or 0)
                            * int(x.get("quantity") or 0)
                            for x in (od.get("order_items") or [])) or 0.0
                        # ── Devolución ──────────────────────────────────────
                        # Fracción reembolsada del bruto de la orden. Si la
                        # orden está CANCELADA y no hubo reembolso (nunca se
                        # pagó), se ignora como antes. Si hubo reembolso, la
                        # venta se procesa igual y más abajo se le agrega una
                        # línea negativa de devolución.
                        refunded = float(cg.get("refunded") or 0)
                        frac_ref = (max(0.0, min(refunded / gross_ord, 1.0))
                                    if gross_ord else 0.0)
                        # ── Reemisión por DIVISIÓN DE PACK (NO es devolución) ──
                        # Cuando el comprador divide el pack, ML CANCELA esta
                        # orden y REEMITE la venta con OTRO order_id. El pago
                        # queda con transaction_amount_refunded > 0 aunque el
                        # cliente NUNCA devolvió nada (el cobro se mueve a la
                        # orden nueva). Antes esto se contaba como una devolución
                        # FALSA (línea #DEV) sobre una venta que en realidad se
                        # recreó con id nuevo. Se DESCARTA la orden entera: la
                        # venta real ya entra por el order_id reemitido.
                        # Detección: cancelada + motivo con "split" en
                        # cancel_detail (p.ej. "Purchases has splitted the pack").
                        # OJO: /orders/search NO trae cancel_detail; si la orden
                        # está cancelada y el campo no viene, se pide el detalle
                        # /orders/{id} (solo para canceladas, que son pocas).
                        if (od.get("status") or "") == "cancelled":
                            # OJO: /orders/search devuelve cancel_detail vacío o
                            # reducido, así que se pide SIEMPRE el detalle
                            # /orders/{id} (cancel_detail.code = "pack_splitted").
                            _cd = od.get("cancel_detail") or {}
                            _cd_txt = " ".join(
                                str(_cd.get(k) or "") for k in
                                ("code", "description", "group", "reason")).lower()
                            if "split" not in _cd_txt:
                                try:
                                    _ro = s.get("%s/orders/%s" % (_MLAPI, oid),
                                                timeout=12)
                                    if _ro.status_code == 200:
                                        _cd2 = (_ro.json().get("cancel_detail")
                                                or {})
                                        _cd_txt += " " + " ".join(
                                            str(_cd2.get(k) or "") for k in
                                            ("code", "description",
                                             "group", "reason")).lower()
                                except Exception:
                                    pass
                            if "split" in _cd_txt:
                                continue          # reemisión de pack, no venta
                            if refunded <= 0 and not cg.get("cubierto"):
                                continue          # cancelada sin cobro
                            # Cancelada pero con reembolso cubierto por ML: la
                            # venta se le paga igual al vendedor -> sigue contando.
                        if frac_ref > 0:
                            ml_refund[oid] = frac_ref
                        env, env_src = _mj_env_real(
                            cg["ok"], cg["envio"],
                            _mj_ml_ship_costs(s, ship_id))
                        tot_u = sum(int(oi.get("quantity") or 0)
                                    for oi in oi_mj) or 1
                        for oi in oi_mj:
                            it = oi.get("item") or {}
                            iid = str(it.get("id"))
                            q = int(oi.get("quantity") or 0)
                            unit = float(oi.get("unit_price") or 0)
                            gross = unit * q
                            fee = float(oi.get("sale_fee") or 0) * q
                            share = (gross / gross_ord) if gross_ord else (
                                q / tot_u)
                            if cg["ok"]:
                                # Retención y descuento REALES que cobra ML.
                                ret = cg["retencion"] * share
                                desc = cg["descuento"] * share
                                if cg["comision"]:
                                    fee = cg["comision"] * share
                                env_i = env * share
                            else:
                                # Respaldo: estimación por porcentaje (lo viejo).
                                ret = gross * RETENCION_FUENTE
                                desc = 0.0
                                env_i = env * (q / tot_u)
                            units_by_item[iid] = units_by_item.get(iid, 0) + q
                            base = {"oid": oid, "fecha": fecha, "rel": rel,
                                    "rel_done": rel_done, "iid_ad": iid,
                                    "qad": q, "ship": ship_id,
                                    "envsrc": env_src}
                            cb = (None if iid in ml_set
                                  else ml_combo.get(iid))
                            if cb:
                                # COMBO → despiece: una fila por componente de
                                # María José; bruto y costos reales prorrateados
                                # por wshare (precio individual × cantidad). La
                                # parte de componentes BOUN no se atribuye.
                                for cp in cb["comps"]:
                                    if not cp.get("mj"):
                                        continue
                                    w = float(cp.get("wshare") or 0)
                                    if w <= 0:
                                        continue
                                    tmp.append(dict(base, **{
                                        "iid": "%s#%s" % (iid, cp["code"]),
                                        "q": q * int(cp.get("cant") or 1),
                                        "gross": gross * w, "fee": fee * w,
                                        "ret": ret * w, "desc": desc * w,
                                        "env": env_i * w, "adw": w,
                                        "info": {
                                            "product_id": cp["product_id"],
                                            "code": cp.get("code", ""),
                                            "thumb": cp.get("thumb", "")},
                                        "nombre": "%s (combo %s)" % (
                                            cp.get("name") or cp.get("code"),
                                            cb.get("code", ""))}))
                            else:
                                tmp.append(dict(base, **{
                                    "iid": iid, "q": q, "gross": gross,
                                    "fee": fee, "ret": ret, "desc": desc,
                                    "env": env_i, "adw": 1.0,
                                    "info": ml_set.get(iid, {}),
                                    "nombre": (it.get("title")
                                               or ml_set.get(iid, {}).get(
                                                   "name", ""))}))
                    total = d.get("paging", {}).get("total", 0)
                    offset += 50
                    if offset >= total or not res:
                        break
                # Packs: varias ordenes comparten UN envio. MercadoPago carga
                # el envio en el pago de una sola; las demas no traen cargo y
                # caian al respaldo de la API, que devuelve el costo del envio
                # completo otra vez (se descontaba dos veces). Si alguna orden
                # del envio ya trae el cargo de MP, las de respaldo van en 0;
                # si ninguna lo trae, el respaldo se cobra en una sola orden.
                _by_ship = {}
                for t in tmp:
                    if t.get("ship"):
                        _by_ship.setdefault(str(t["ship"]), []).append(t)
                for _ts in _by_ship.values():
                    if len(set(x["oid"] for x in _ts)) < 2:
                        continue
                    _hay_cg = any(x.get("envsrc") == "cg" for x in _ts)
                    _api_oid = None
                    for x in _ts:
                        if x.get("envsrc") != "api":
                            continue
                        if _hay_cg:
                            x["env"] = 0.0
                        elif _api_oid is None:
                            _api_oid = x["oid"]
                        elif x["oid"] != _api_oid:
                            x["env"] = 0.0
                for t in tmp:
                    iid = t.get("iid_ad") or t["iid"]
                    pub = 0.0
                    tot_ad = ad_cost.get(iid, 0.0)
                    if tot_ad and units_by_item.get(iid):
                        pub = (tot_ad * (t.get("qad", t["q"])
                                         / units_by_item[iid])
                               * float(t.get("adw", 1.0)))
                    desc = t.get("desc", 0.0)
                    neto = (t["gross"] - desc - t["fee"] - t["ret"]
                            - t["env"] - pub)
                    rel = t["rel"]
                    libre = bool(t.get("rel_done") or (rel and rel <= today))
                    rows.append({
                        "plataforma": _plat, "order_id": t["oid"],
                        "item_id": t["iid"],
                        "product_id": t["info"].get("product_id"),
                        "codigo": t["info"].get("code", ""),
                        "nombre": t["nombre"], "thumb": t["info"].get("thumb", ""),
                        "unidades": t["q"],
                        "fecha_venta": t["fecha"].isoformat(),
                        "precio_venta": round(t["gross"], 2),
                        "descuentos": round(desc, 2),
                        "comision": round(t["fee"], 2),
                        "retencion": round(t["ret"], 2),
                        "costo_envio": round(t["env"], 2),
                        "costo_publicidad": round(pub, 2),
                        "neto_mj": round(neto, 2),
                        "release_date": (rel.isoformat() if rel else None),
                        "liberado": libre,
                        "estado_pago": "liberado" if libre else "pendiente"})
                # ML solo se considera COMPLETO si la sesión existía y todas
                # las páginas se leyeron OK. Un corte parcial deja ml_complete
                # en False y la limpieza no borrará su historial.
                ml_complete_by[_plat] = ml_paged_ok
        except Exception as e:
            errores.append("%s: %s" % (_lbl, str(e)[:90]))

    # ── Falabella (comisión y liberación estimadas por configuración) ──
    fa_set = tg["fa"]
    fa_combo = tg.get("fa_combo", {})
    code_combo = tg.get("code_combo", {})
    if fa_set or tg["codes"] or fa_combo or code_combo:
        try:
            import falabella as fb
            fee_pct = _mj_setting_f("mj_falabella_fee_pct", 0.18)
            rel_days = int(_mj_setting_f("mj_falabella_release_days", 30))
            # OJO: GetOrders de Falabella es INCONSISTENTE con ventanas grandes
            # (probado jul-2026: 400d→0 órdenes; 120d devuelve 164 pero pierde
            # las más recientes). Por eso MJ, que mira ~400 días desde el anchor,
            # nunca recibía ninguna venta Falabella. Se consulta por tramos de
            # 30 días (CreatedAfter+CreatedBefore) y se deduplica por OrderId.
            orders, _seen_o = [], set()
            fa_chunk_err = False   # algún tramo de fechas falló → corte parcial
            _cur, _step = from_d, _dt.timedelta(days=30)
            while _cur < to_d:
                _nxt = min(_cur + _step, to_d)
                try:
                    _chunk = fb.get_orders(_cur.isoformat(), _nxt.isoformat())
                except Exception:
                    _chunk = []
                    fa_chunk_err = True
                for _o in _chunk:
                    _oid = str(_o.get("OrderId") or "")
                    if _oid and _oid not in _seen_o:
                        _seen_o.add(_oid)
                        orders.append(_o)
                _cur = _nxt
            # Más nuevas primero: si Falabella limita por rate al traer ítems,
            # que se pierdan las viejas (menos relevantes) y no las recientes.
            orders.sort(key=lambda o: str(o.get("CreatedAt") or ""), reverse=True)
            oids = [str(o.get("OrderId")) for o in orders if o.get("OrderId")]
            items = fb._all_order_items(oids) if oids else []
            # _all_order_items se traga los errores (rate-limit) y devuelve
            # menos ordenes de las pedidas. Si falta alguna, el corte es
            # PARCIAL: no se puede usar para borrar ventas ya acreditadas.
            try:
                _con_items = set(str(it.get("OrderId") or "") for it in items)
                if any(o not in _con_items for o in set(oids)):
                    fa_chunk_err = True
            except Exception:
                fa_chunk_err = True
            agg = {}
            for it in items:
                # Falabella devuelve el SKU del vendedor unas veces en 'Sku' y
                # otras en 'SellerSku' (y el otro campo trae el id interno de
                # Falabella). El poller de stock y el reporte diario mapean por
                # 'Sku'; aquí probamos AMBOS contra los links (fa_set) y los
                # códigos para no perder ventas de María José según qué campo
                # traiga el SKU vendedor. (Fix jul-2026: la venta del arenero
                # KAT ASTRO no entraba porque solo se miraba 'SellerSku'.)
                info, sku, cb = None, "", None
                for _cand in (it.get("Sku"), it.get("SellerSku")):
                    _c = str(_cand or "").strip()
                    if not _c:
                        continue
                    info = fa_set.get(_c) or tg["codes"].get(_c.upper())
                    if info:
                        sku = _c
                        break
                    # COMBO: la pub/SKU vendida es un combo con componentes
                    # de María José → se despieza al armar las filas.
                    if cb is None:
                        _cb = (fa_combo.get(_c)
                               or code_combo.get(_c.upper()))
                        if _cb:
                            cb, sku = _cb, _c
                if not info and not cb:
                    continue
                oid = str(it.get("OrderId") or "")
                cre = it.get("CreatedAt") or ""
                key = (oid, sku)
                a = agg.setdefault(key, {"oid": oid, "sku": sku, "q": 0,
                                         "gross": 0.0, "cre": cre,
                                         "info": info or {},
                                         "combo": (None if info else cb),
                                         "name": it.get("Name", "")})
                a["q"] += 1
                try:
                    a["gross"] += float(it.get("PaidPrice")
                                        or it.get("ItemPrice") or 0)
                except (TypeError, ValueError):
                    pass
            for (oid, sku), a in agg.items():
                try:
                    fv = _dt.datetime.fromisoformat(
                        a["cre"].replace("Z", "+00:00")).astimezone(co).date()
                except Exception:
                    fv = today
                rel = fv + _dt.timedelta(days=rel_days)
                libre = rel <= today
                cb = a.get("combo")
                if cb:
                    # COMBO → una fila por componente de María José, con el
                    # bruto prorrateado por wshare (los % de comisión y
                    # retención aplican igual sobre la parte de cada uno).
                    for cp in cb["comps"]:
                        if not cp.get("mj"):
                            continue
                        w = float(cp.get("wshare") or 0)
                        if w <= 0:
                            continue
                        g = a["gross"] * w
                        fee_c = g * fee_pct
                        ret_c = g * RETENCION_FUENTE
                        rows.append({
                            "plataforma": "falabella", "order_id": oid,
                            "item_id": "%s#%s" % (sku, cp["code"]),
                            "product_id": cp["product_id"],
                            "codigo": cp.get("code", ""),
                            "nombre": "%s (combo %s)" % (
                                cp.get("name") or cp.get("code"),
                                cb.get("code", "")),
                            "thumb": cp.get("thumb", ""),
                            "unidades": a["q"] * int(cp.get("cant") or 1),
                            "fecha_venta": fv.isoformat(),
                            "precio_venta": round(g, 2), "descuentos": 0,
                            "comision": round(fee_c, 2),
                            "retencion": round(ret_c, 2),
                            "costo_envio": 0, "costo_publicidad": 0,
                            "neto_mj": round(g - fee_c - ret_c, 2),
                            "release_date": rel.isoformat(),
                            "liberado": libre,
                            "estado_pago": ("liberado" if libre
                                            else "pendiente")})
                    continue
                fee = a["gross"] * fee_pct
                ret = a["gross"] * RETENCION_FUENTE
                neto = a["gross"] - fee - ret
                rows.append({
                    "plataforma": "falabella", "order_id": oid,
                    "item_id": sku, "product_id": a["info"].get("product_id"),
                    "codigo": a["info"].get("code", ""),
                    "nombre": a["name"] or a["info"].get("name", ""),
                    "thumb": a["info"].get("thumb", ""), "unidades": a["q"],
                    "fecha_venta": fv.isoformat(),
                    "precio_venta": round(a["gross"], 2), "descuentos": 0,
                    "comision": round(fee, 2), "retencion": round(ret, 2),
                    "costo_envio": 0, "costo_publicidad": 0,
                    "neto_mj": round(neto, 2), "release_date": rel.isoformat(),
                    "liberado": libre,
                    "estado_pago": "liberado" if libre else "pendiente"})
            # Falabella completo solo si ningún tramo de fechas falló (su API es
            # inconsistente; ante duda NO se borra su historial).
            fa_complete = not fa_chunk_err
        except Exception as e:
            errores.append("Falabella: %s" % str(e)[:90])

    # ── Shopify (tienda propia: se atribuye por SKU = código BOUN) ──
    if tg["codes"] or code_combo:
        fee_pct = _mj_setting_f("mj_shopify_fee_pct", 0.0)
        rel_days = int(_mj_setting_f("mj_shopify_release_days", 0))
        for ch, shop in _SHOPIFY_SHOPS.items():
            tok = db.get_setting("shopify_token::%s" % shop, "")
            if not tok:
                continue
            try:
                orders = _shopify_orders(shop, tok, from_d.isoformat(),
                                         to_d.isoformat())
            except Exception as e:
                errores.append("%s: %s" % (ch, str(e)[:70]))
                continue
            # Este canal Shopify sí devolvió su corte → se puede limpiar.
            shopify_ok.add(ch)
            for od in orders:
                ca = od.get("created_at") or ""
                try:
                    fv = _dt.datetime.fromisoformat(
                        ca.replace("Z", "+00:00")).astimezone(co).date()
                except Exception:
                    fv = today
                for li in od.get("line_items", []):
                    sku = str(li.get("sku") or "").strip().upper()
                    info = tg["codes"].get(sku)
                    cb = None if info else code_combo.get(sku)
                    if not info and not cb:
                        continue
                    q = int(li.get("quantity") or 0)
                    gross = float(li.get("price") or 0) * q
                    rel = fv + _dt.timedelta(days=rel_days)
                    libre = rel <= today
                    if cb:
                        # COMBO → despiece por componente de María José.
                        for cp in cb["comps"]:
                            if not cp.get("mj"):
                                continue
                            w = float(cp.get("wshare") or 0)
                            if w <= 0:
                                continue
                            g = gross * w
                            fee_c = g * fee_pct
                            rows.append({
                                "plataforma": ch,
                                "order_id": str(od.get("id")),
                                "item_id": "%s#%s" % (str(li.get("id")),
                                                      cp["code"]),
                                "product_id": cp["product_id"],
                                "codigo": cp.get("code", ""),
                                "nombre": "%s (combo %s)" % (
                                    cp.get("name") or cp.get("code"),
                                    cb.get("code", "")),
                                "thumb": cp.get("thumb", ""),
                                "unidades": q * int(cp.get("cant") or 1),
                                "fecha_venta": fv.isoformat(),
                                "precio_venta": round(g, 2),
                                "descuentos": 0,
                                "comision": round(fee_c, 2), "retencion": 0,
                                "costo_envio": 0, "costo_publicidad": 0,
                                "neto_mj": round(g - fee_c, 2),
                                "release_date": rel.isoformat(),
                                "liberado": libre,
                                "estado_pago": ("liberado" if libre
                                                else "pendiente")})
                        continue
                    fee = gross * fee_pct
                    neto = gross - fee
                    rows.append({
                        "plataforma": ch, "order_id": str(od.get("id")),
                        "item_id": str(li.get("id")),
                        "product_id": info.get("product_id"),
                        "codigo": info.get("code", ""),
                        "nombre": li.get("title") or info.get("name", ""),
                        "thumb": info.get("thumb", ""), "unidades": q,
                        "fecha_venta": fv.isoformat(),
                        "precio_venta": round(gross, 2), "descuentos": 0,
                        "comision": round(fee, 2), "retencion": 0,
                        "costo_envio": 0, "costo_publicidad": 0,
                        "neto_mj": round(neto, 2), "release_date": rel.isoformat(),
                        "liberado": libre,
                        "estado_pago": "liberado" if libre else "pendiente"})

    # ── Shopify: conservar las ventas que la API ya no alcanza a devolver ──
    # La API de pedidos de Shopify solo entrega los ultimos ~60 dias. Sin esto,
    # cada venta Shopify de Maria desaparecia de su liquidacion al cumplir 60
    # dias (la limpieza de filas obsoletas la borraba) y el saldo bajaba solo.
    # Las filas Shopify mas viejas que ese alcance se releen de mj_ventas y
    # vuelven a entrar al corte tal cual, para que sigan contando (y ocupando
    # su lugar en el cupo). Solo de los canales Shopify que respondieron y de
    # productos que siguen marcados como de Maria Jose.
    try:
        _sh_cut = (to_d - _dt.timedelta(days=50)).date().isoformat()
        _mjp = [int(p) for p in (tg.get("meta", {}) or {}).keys()]
        if _mjp and shopify_ok:
            _viejas = db._sb_get(
                "mj_ventas?plataforma=in.(%s)&fecha_venta=lt.%s"
                "&product_id=in.(%s)&select=*"
                % (",".join(sorted(shopify_ok)), _sh_cut,
                   ",".join(str(p) for p in _mjp))) or []
            _ya = set((r.get("plataforma"), str(r.get("order_id") or ""),
                       str(r.get("item_id") or "")) for r in rows)
            for _v in _viejas:
                _k = (_v.get("plataforma"), str(_v.get("order_id") or ""),
                      str(_v.get("item_id") or ""))
                if _k in _ya:
                    continue
                _v = dict(_v)
                for _kk in ("id", "created_at", "updated_at"):
                    _v.pop(_kk, None)
                rows.append(_v)
                _ya.add(_k)
    except Exception:
        pass

    # ── Asignación por cupo (productos compartidos María José / BOUN) ──
    # María vende PRIMERO sus unidades; cuando se agotan, las siguientes ventas
    # son de BOUN.  Para los productos con cupo (mj_qty) se ordenan sus ventas
    # desde la marca (anchor) de más antigua a más nueva y se le asignan hasta
    # completar el cupo; la venta que cruza el tope se reparte proporcional.
    # Al consumir el cupo, el producto se DESMARCA solo (owner → BOUN).
    meta = tg.get("meta", {})
    from collections import defaultdict as _dd
    by_prod = _dd(list)
    for r in rows:
        by_prod[r.get("product_id")].append(r)
    final_rows, consumed_map, clear_pids = [], {}, []
    _tramos_all = _mj_tramos_get()
    _MONEY_K = ("precio_venta", "descuentos", "comision", "retencion",
                "costo_envio", "costo_publicidad", "neto_mj")
    for pid, rs in by_prod.items():
        m = meta.get(pid, {})
        qty = m.get("qty")
        if not qty:                      # "todas las unidades" (sin tope)
            consumed_map[pid] = sum(float(x.get("unidades") or 0) for x in rs)
            final_rows.extend(rs)
            continue
        # Tramos: cada llegada de mercancía de María solo consume ventas desde
        # SU fecha de arribo. Se recorren en orden; cada venta (o fracción) se
        # usa una sola vez.
        tramos = _mj_tramos_for(pid, qty, m.get("anchor"), _tramos_all)
        srt = sorted(rs, key=lambda x: (x.get("fecha_venta", ""),
                                         str(x.get("order_id"))))
        left = [float(x.get("unidades") or 0) for x in srt]
        consumed = 0.0
        for t in tramos:
            anchor, rem = t["anchor"], float(t["qty"])
            for i, x in enumerate(srt):
                if rem <= 0:
                    break
                if anchor and x.get("fecha_venta", "") < anchor:
                    continue
                u_tot = float(x.get("unidades") or 0)
                u = left[i]
                if u <= 0 or u_tot <= 0:
                    continue
                take = min(u, rem)
                left[i] -= take
                rem -= take
                consumed += take
        for i, x in enumerate(srt):
            u_tot = float(x.get("unidades") or 0)
            if u_tot <= 0:
                continue
            got = u_tot - left[i]
            if got <= 1e-9:
                continue
            if abs(got - u_tot) <= 1e-9:
                final_rows.append(x)
            else:                         # venta que cruza el tope → repartir
                frac = got / u_tot
                xx = dict(x)
                xx["unidades"] = round(got, 2)
                for kk in _MONEY_K:
                    xx[kk] = round(float(x.get(kk) or 0) * frac, 2)
                final_rows.append(xx)
        consumed_map[pid] = consumed
        if consumed >= float(qty):
            clear_pids.append(pid)

    # ── Devoluciones (ML) ───────────────────────────────────────────────────
    # Por cada venta atribuida a María cuyo pago fue reembolsado, se agrega una
    # línea NEGATIVA (item_id …#DEV) que revierte la parte reembolsada de sus
    # cifras. Así el saldo deja de sobre-acreditar ventas devueltas y la
    # devolución queda visible y auditable en la tabla. Se genera DESPUÉS del
    # reparto por cupo para revertir solo la porción realmente atribuida a ella.
    _NEG_K = ("unidades", "precio_venta", "descuentos", "comision",
              "retencion", "costo_envio", "costo_publicidad", "neto_mj")
    dev_rows = []
    for r in final_rows:
        if r.get("plataforma") not in ("mercadolibre", "mercadolibre_kat"):
            continue
        fr = ml_refund.get(str(r.get("order_id") or ""), 0.0)
        if fr <= 0:
            continue
        iid = str(r.get("item_id") or "")
        if iid.endswith("#DEV"):
            continue
        dv = {
            "plataforma": r.get("plataforma"), "order_id": r.get("order_id"),
            "item_id": iid + "#DEV", "product_id": r.get("product_id"),
            "codigo": r.get("codigo", ""),
            "nombre": "Devolución · " + (r.get("nombre") or ""),
            "thumb": r.get("thumb", ""),
            "fecha_venta": r.get("fecha_venta"),
            "release_date": r.get("release_date"),
            "liberado": bool(r.get("liberado")),
            "estado_pago": "devuelto"}
        for kk in _NEG_K:
            dv[kk] = -round(float(r.get(kk) or 0) * fr, 2)
        dev_rows.append(dv)
    final_rows.extend(dev_rows)

    # ── Ajustes manuales (settings) ──────────────────────────────────────────
    # 1) mj_excluir_ordenes: order_ids (coma-separados) que NO le corresponden a
    #    María aunque el canal los devuelva (p. ej. una 3ª venta cuando ella
    #    solo puso 2 unidades). Se filtran ANTES del upsert, así la limpieza de
    #    filas obsoletas los borra de mj_ventas y desaparecen de la tabla.
    # 2) mj_manual_rows: JSON con filas que el sync NO puede ver (órdenes fuera
    #    del alcance de la API, reembolsos excepcionales reconocidos por ML,
    #    etc.). Se agregan al corte en cada corrida con su fecha real, de modo
    #    que el upsert las mantenga y la limpieza no las toque.
    try:
        _exc = set(x.strip() for x in
                   (db.get_setting("mj_excluir_ordenes", "") or "").split(",")
                   if x.strip())
        if _exc:
            final_rows = [r for r in final_rows
                          if str(r.get("order_id") or "") not in _exc]
        _man_raw = db.get_setting("mj_manual_rows", "") or "[]"
        for _m in (json.loads(_man_raw) or []):
            if isinstance(_m, dict) and _m.get("order_id"):
                final_rows.append(dict(_m))
    except Exception:
        pass

    n = 0
    for row in final_rows:
        try:
            if _mj_upsert_row(row):
                n += 1
        except Exception:
            pass

    # Limpieza de filas obsoletas: borra de mj_ventas las ventas de productos de
    # María que YA NO están en el corte actual — órdenes canceladas o REEMITIDAS
    # por ML (p. ej. packs que cambian de order_id al confirmarse el pago, lo que
    # duplicaba la venta), o ventas que quedaron fuera del anchor/cupo. Sin esto,
    # las filas viejas se quedaban pegadas e inflaban el total.
    try:
        # SOLO se limpian las ventas de los canales que devolvieron un corte
        # COMPLETO en esta corrida. Si ML/Falabella/Shopify falló o paginó
        # parcial, su plataforma NO entra en ok_plats y su historial se
        # conserva intacto (antes, un fallo transitorio borraba esas ventas y
        # el saldo se hundía a negativo hasta la próxima corrida completa).
        ok_plats = set(p for p, ok in ml_complete_by.items() if ok)
        if fa_complete:
            ok_plats.add("falabella")
        ok_plats |= shopify_ok
        keep = set((r.get("plataforma"), str(r.get("order_id") or ""),
                    str(r.get("item_id") or "")) for r in final_rows)
        _mj_pids = [int(p) for p in meta.keys()]
        if _mj_pids and ok_plats:
            _existing = db._sb_get(
                "mj_ventas?product_id=in.(%s)"
                "&select=id,plataforma,order_id,item_id"
                % ",".join(str(p) for p in _mj_pids)) or []
            for e in _existing:
                if (e.get("plataforma") or "") not in ok_plats:
                    continue   # canal sin corte completo → no tocar
                key = (e.get("plataforma"), str(e.get("order_id") or ""),
                       str(e.get("item_id") or ""))
                if key not in keep:
                    db._sb_delete("mj_ventas", "id=eq.%d" % int(e["id"]))
    except Exception:
        pass

    # Guardar lo consumido por producto. IMPORTANTE: cuando se agota el cupo NO
    # se cambia el dueño a BOUN. El producto sigue marcado como de María José
    # (queda "agotado", 0 restantes) por dos motivos:
    #   1) sus ventas pasadas YA contadas siguen siendo de ella (se le deben), y
    #      si lo desmarcáramos la limpieza de huérfanas borraría esas ventas;
    #   2) como el cupo está lleno, las ventas NUEVAS ya no se le atribuyen y
    #      pasan a BOUN automáticamente. El desmarcado real lo hace Sebastián a
    #      mano con el botón «MJ» (eso sí borra sus ventas de la liquidación).
    for pid, cons in consumed_map.items():
        try:
            db._sb_patch("inventory_products", "id=eq.%s" % pid,
                         {"mj_consumed": round(cons, 2)})
        except Exception:
            pass

    if len(_MJ_SHIP_CACHE) != _ship_n0:
        try:
            db.set_setting("mj_ship_costs", json.dumps(
                {k: list(v) for k, v in _MJ_SHIP_CACHE.items()}))
        except Exception:
            pass
    _MJ_CACHE["ts"] = time.time()
    return {"ok": True, "n": n, "filas": len(final_rows),
            "agotados": len(clear_pids),
            "errores": [e for e in errores if e]}


def _mj_summary(date_from: str = None, date_to: str = None) -> dict:
    """KPIs + ventas + abonos para la sección /maria-jose (lee de Supabase).

    Los KPIs de deuda (saldo, abonos) son SIEMPRE globales (toda la historia).
    Si se pasa date_from/date_to, la TABLA de ventas, el resumen por plataforma
    y el subtotal `periodo` se filtran por fecha_venta; los costos/neto del
    encabezado también reflejan el periodo filtrado."""
    try:
        ventas = db._sb_get("mj_ventas?select=*&order=fecha_venta.desc") or []
    except Exception:
        ventas = []
    try:
        abonos = db._sb_get("mj_abonos?select=*&order=fecha.desc") or []
    except Exception:
        abonos = []
    df = (date_from or "")[:10] or None
    dt = (date_to or "")[:10] or None
    if df and dt and dt < df:
        df, dt = dt, df

    def _in_range(v):
        f = (v.get("fecha_venta") or "")[:10]
        if df and f < df:
            return False
        if dt and f > dt:
            return False
        return True

    vfilt = [v for v in ventas if _in_range(v)] if (df or dt) else ventas

    # Deuda GLOBAL (no depende del filtro).
    g_neto = sum(float(v.get("neto_mj") or 0) for v in ventas)
    g_libre = sum(float(v.get("neto_mj") or 0) for v in ventas
                  if v.get("liberado"))
    tot_abonos = sum(float(a.get("monto") or 0) for a in abonos)
    # Saldo inicial reconciliado: lo que se le debía a María en un corte
    # verificado a mano (incluye pagos previos a la web que no están cargados).
    # Se SUMA al saldo global; de ahí en adelante las ventas/abonos nuevos se
    # mueven solos. Configurable por /api/mj/saldo-inicial.
    try:
        saldo_ini = float(db.get_setting("mj_saldo_inicial", "") or 0)
    except Exception:
        saldo_ini = 0.0

    # Costos/neto del PERIODO mostrado (todo si no hay filtro).
    p_bruto = sum(float(v.get("precio_venta") or 0) for v in vfilt)
    p_desc = sum(float(v.get("descuentos") or 0) for v in vfilt)
    p_com = sum(float(v.get("comision") or 0) for v in vfilt)
    p_ret = sum(float(v.get("retencion") or 0) for v in vfilt)
    p_env = sum(float(v.get("costo_envio") or 0) for v in vfilt)
    p_pub = sum(float(v.get("costo_publicidad") or 0) for v in vfilt)
    p_neto = sum(float(v.get("neto_mj") or 0) for v in vfilt)
    p_libre = sum(float(v.get("neto_mj") or 0) for v in vfilt
                  if v.get("liberado"))

    por_plat = {}
    for v in vfilt:
        p = v.get("plataforma") or "?"
        b = por_plat.setdefault(p, {"unidades": 0, "bruto": 0.0, "neto": 0.0})
        b["unidades"] += int(v.get("unidades") or 0)
        b["bruto"] += float(v.get("precio_venta") or 0)
        b["neto"] += float(v.get("neto_mj") or 0)
    return {
        "ok": True, "generado": _mj_now(),
        "filtro": {"date_from": df or "", "date_to": dt or "",
                   "activo": bool(df or dt)},
        "kpis": {
            "bruto": round(p_bruto, 2), "descuentos": round(p_desc, 2),
            "comision": round(p_com, 2),
            "retencion": round(p_ret, 2), "envio": round(p_env, 2),
            "publicidad": round(p_pub, 2), "neto": round(p_neto, 2),
            "neto_liberado": round(p_libre, 2),
            "neto_pendiente": round(p_neto - p_libre, 2),
            "abonos": round(tot_abonos, 2),
            "saldo_inicial": round(saldo_ini, 2),
            "neto_global": round(g_neto, 2),
            "saldo": round(g_neto + saldo_ini - tot_abonos, 2),
            "saldo_liberado": round(g_libre + saldo_ini - tot_abonos, 2),
            "ventas": len(vfilt), "ventas_global": len(ventas)},
        "por_plataforma": por_plat, "ventas": vfilt, "abonos": abonos}


@app.get("/api/mj")
def mj_get(force: bool = False, date_from: str = "", date_to: str = "",
           user: dict = Depends(_current_user)):
    """Liquidación de María José.  Refresca desde las plataformas si el caché
    venció (10 min) o si force=1, y devuelve KPIs + ventas + abonos.
    Filtro opcional por fecha: ?date_from=YYYY-MM-DD&date_to=YYYY-MM-DD."""
    if force or (time.time() - _MJ_CACHE["ts"]) > _MJ_TTL:
        if _MJ_LOCK.acquire(blocking=False):
            try:
                _mj_sync()
            except Exception:
                pass
            finally:
                _MJ_LOCK.release()
    out = _mj_summary(date_from or None, date_to or None)
    out["cache_age_min"] = int((time.time() - _MJ_CACHE["ts"]) / 60)
    return out


@app.get("/api/mj/debug-orden")
def mj_debug_orden(oid: str = "", user: dict = Depends(_admin)):
    """Diagnóstico (solo admin, solo lectura): orden ML cruda + pago de
    MercadoPago.  Útil para auditar de dónde salen el "Descuento a tu
    contraparte" (charges_details → coupon_fee) y las retenciones reales
    (tax_withholding-fuente + tax_withholding-iva)."""
    if not oid:
        return {"ok": False, "error": "falta oid"}
    try:
        from ml_scraper import _ml_session_auth, ML_API
        s, _uid = _ml_session_auth()
        if not s:
            return {"ok": False, "error": "ML sin conexión"}
        try:
            s.headers.pop("Api-Version", None)
        except Exception:
            pass
        out = {"ok": True, "oid": oid}
        r = s.get("%s/orders/%s" % (ML_API, oid), timeout=20)
        out["orden_status"] = r.status_code
        od = r.json() if r.status_code == 200 else {}
        out["orden"] = od
        pagos = []
        for p in (od.get("payments") or []):
            pid = p.get("id")
            if not pid:
                continue
            ent = {"id": pid, "orden_payment": p}
            try:
                rp = s.get("https://api.mercadopago.com/v1/payments/%s" % pid,
                           timeout=20)
                ent["mp_status"] = rp.status_code
                ent["mp"] = rp.json() if rp.status_code == 200 else rp.text[:400]
            except Exception as e:
                ent["mp_error"] = str(e)[:200]
            pagos.append(ent)
        out["pagos"] = pagos
        return out
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


@app.get("/api/mj/count")
def mj_count(user: dict = Depends(_current_user)):
    """Saldo pendiente de pago a María José (para el badge del menú)."""
    try:
        s = _mj_summary()["kpis"]
        return {"count": 1 if s.get("saldo", 0) > 0 else 0,
                "saldo": s.get("saldo", 0)}
    except Exception:
        return {"count": 0, "saldo": 0}


@app.post("/api/mj/sync")
def mj_sync_post(key: str = "", authorization: Optional[str] = Header(None)):
    """Fuerza una resincronización de las ventas de María José.
    Auth: ?key=BOUN_EXPORT_TOKEN (planificador) o sesión de usuario."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and key == token)
    if not authed:
        try:
            authed = bool(_current_user(authorization))
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    r = {}
    with _MJ_LOCK:
        r = _mj_sync()
    s = _mj_summary()["kpis"]
    _cerebro_set_heartbeat(
        _MJ_TASK_ID, "ok",
        "Liquidación María José: %d venta(s) · saldo a pagar %s "
        "(liberado %s · pendiente de liberación %s)." % (
            s.get("ventas", 0), _money(s.get("saldo", 0)),
            _money(s.get("saldo_liberado", 0)), _money(s.get("neto_pendiente", 0))),
        nombre="Liquidación María José", canal="mercadolibre", icon="chart",
        cad="Diario", desc=_MJ_DESC)
    return {"ok": True, "sync": r, "kpis": s}




class MJAbonoIn(BaseModel):
    monto: float
    fecha: Optional[str] = None
    metodo: Optional[str] = ""
    nota: Optional[str] = ""


@app.post("/api/mj/abono")
def mj_abono_add(data: MJAbonoIn, user: dict = Depends(_current_user)):
    """Registra un abono (pago) hecho a María José.  Resta del saldo."""
    if not data.monto or data.monto <= 0:
        raise HTTPException(400, "El monto debe ser mayor a 0.")
    payload = {"monto": round(float(data.monto), 2),
               "metodo": (data.metodo or "").strip(),
               "nota": (data.nota or "").strip(),
               "created_by": user.get("username", "")}
    if data.fecha:
        payload["fecha"] = data.fecha[:10]
    row = db._sb_post("mj_abonos", payload)
    if row is None:
        raise HTTPException(400, "No se pudo registrar el abono.")
    return {"ok": True, "id": row.get("id")}


@app.delete("/api/mj/abono/{aid}")
def mj_abono_del(aid: int, user: dict = Depends(_current_user)):
    """Elimina un abono (corrige un registro)."""
    return {"ok": db._sb_delete("mj_abonos", "id=eq.%d" % aid)}


class MJSaldoIniIn(BaseModel):
    monto: float
    nota: Optional[str] = ""


@app.get("/api/mj/saldo-inicial")
def mj_saldo_inicial_get(user: dict = Depends(_current_user)):
    """Lee el saldo inicial reconciliado de María (0 si no está seteado)."""
    try:
        v = float(db.get_setting("mj_saldo_inicial", "") or 0)
    except Exception:
        v = 0.0
    return {"ok": True, "monto": round(v, 2),
            "nota": db.get_setting("mj_saldo_inicial_nota", "")}


@app.post("/api/mj/saldo-inicial")
def mj_saldo_inicial_set(data: MJSaldoIniIn, user: dict = Depends(_admin)):
    """Fija el saldo inicial reconciliado de María (un corte verificado a mano,
    p. ej. lo que se le debía antes de que existiera la web). Se SUMA al saldo;
    de ahí en adelante las ventas y abonos nuevos se mueven solos. Solo admin."""
    db.set_setting("mj_saldo_inicial", str(round(float(data.monto), 2)))
    if data.nota is not None:
        db.set_setting("mj_saldo_inicial_nota", (data.nota or "").strip())
    _MJ_CACHE["ts"] = 0
    return {"ok": True, "monto": round(float(data.monto), 2)}


class MJAjustesIn(BaseModel):
    excluir: Optional[str] = None      # order_ids coma-separados
    manual: Optional[List[dict]] = None  # filas manuales completas


@app.get("/api/mj/ajustes")
def mj_ajustes_get(user: dict = Depends(_admin)):
    """Lee los ajustes manuales de la liquidación: órdenes excluidas y filas
    manuales que el sync agrega en cada corrida (solo admin)."""
    try:
        man = json.loads(db.get_setting("mj_manual_rows", "") or "[]")
    except Exception:
        man = []
    return {"ok": True,
            "excluir": db.get_setting("mj_excluir_ordenes", ""),
            "manual": man}


@app.post("/api/mj/ajustes")
def mj_ajustes_set(data: MJAjustesIn, user: dict = Depends(_admin)):
    """Fija los ajustes manuales (solo admin). `excluir`: order_ids
    coma-separados que se sacan de la liquidación (la limpieza del sync borra
    sus filas). `manual`: lista de filas de mj_ventas que el sync no puede ver
    (se upsertean en cada corrida con su fecha real). Cada campo que venga
    None se deja como está; para limpiar, mandar "" o []."""
    if data.excluir is not None:
        db.set_setting("mj_excluir_ordenes", (data.excluir or "").strip())
    if data.manual is not None:
        db.set_setting("mj_manual_rows", json.dumps(data.manual))
    _MJ_CACHE["ts"] = 0
    return {"ok": True}


def _money(v) -> str:
    try:
        return "$%s" % format(int(round(float(v))), ",d")
    except Exception:
        return "$0"


# ── COMBOS (kits) — definición vía UI ────────────────────────────────────────

@app.get("/api/combos")
def combos_get(user: dict = Depends(_current_user)):
    """Devuelve el mapa de combos: {codigo_combo: [{codigo, cant}, …]}.
    Lectura para cualquier usuario (para marcar combos en Inventario)."""
    return {"ok": True, "combos": _combos_def()}


class CombosIn(BaseModel):
    combos: dict = {}     # {codigo_combo: [{codigo, cant}, …]} — reemplaza todo


@app.post("/api/combos")
def combos_set(data: CombosIn, user: dict = Depends(_admin)):
    """Reemplaza el mapa completo de combos (valida y limpia la entrada)."""
    clean = {}
    for combo, comps in (data.combos or {}).items():
        combo = str(combo).strip()
        if not combo or not isinstance(comps, list):
            continue
        lst = []
        for c in comps:
            cc = str((c or {}).get("codigo") or "").strip()
            rc = (c or {}).get("cant")
            try:
                cant = int(rc) if rc not in (None, "") else 1
            except Exception:
                cant = 1
            if cc and cant > 0:    # cant<=0 (p.ej. 0) → componente inválido, se omite
                lst.append({"codigo": cc, "cant": cant})
        if lst:
            clean[combo] = lst
    db.set_setting("combos_def", json.dumps(clean, ensure_ascii=False))
    return {"ok": True, "combos": clean}


# ── Motor de sincronización — ESCANEO de reconciliación (Web → canales) ───────
# Recorre TODO el inventario central y alinea cada publicación de los canales
# elegidos al disponible vendible (Bogotá+Yopal−pendientes) de la web BOUN, que
# es la fuente de verdad. Salta Full y catálogo (guardas del escritor). Sin tope
# de salto (ignore_delta) para poder rellenar agotadas grandes 0→N. Corre en
# segundo plano (thread) para no chocar con timeouts del proxy; el avance y el
# resultado se consultan con /api/sync/scan-status.

_SCAN_STATE = {"status": "idle"}        # idle | running | done | error
_SCAN_LOCK = threading.Lock()


def _scan_row(canal: str, r: dict, dry: bool) -> dict:
    """Normaliza el resultado de un escritor (ML/Falabella/Shopify) a una fila
    legible: actual → objetivo + acción."""
    ref = (r.get("item_id") or r.get("sku") or r.get("ref")
           or r.get("inv_item") or "")
    actual, objetivo = r.get("actual"), r.get("set")
    if r.get("skip"):
        accion = "saltado:%s" % (r.get("reason") or "")
    elif not r.get("ok"):
        accion = "error"
    elif r.get("reactivar"):
        accion = "reactivaria" if dry else "reactivada"
    elif actual is not None and objetivo is not None:
        accion = "sin_cambio" if int(actual) == int(objetivo) else \
                 ("cambiaria" if dry else "escrito")
    else:
        # Falabella no expone snapshot del stock actual → escribe el absoluto.
        accion = "escribiria" if dry else "escrito"
    return {"canal": canal, "ref": str(ref), "actual": actual,
            "objetivo": objetivo, "accion": accion,
            "detalle": str(r.get("error") or r.get("detail") or "")[:160]}


def _scan_reconcile(channels: set, dry: bool, tag: str = "scan"):
    """Núcleo del escaneo. Recorre todos los productos del inventario central,
    calcula el disponible y alinea las publicaciones de `channels`. Va volcando
    progreso y filas en `_SCAN_STATE`. No relanza: deja el error en el estado."""
    prods = db._sb_get("inventory_products?select=code,qty_bogota,qty_yopal"
                       "&order=code") or []
    total = len(prods)
    reactivate = _scan_reactivate_enabled()
    counts = {"cambios": 0, "sin_cambio": 0, "saltados": 0,
              "errores": 0, "escritos": 0, "reactivadas": 0}
    rows = []
    _SCAN_STATE.clear()
    _SCAN_STATE.update({
        "status": "running", "mode": "preview" if dry else "apply",
        "channels": sorted(channels), "done": 0, "total": total,
        "counts": counts, "rows": rows,
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    for i, p in enumerate(prods, 1):
        codigo = p.get("code") or ""
        if _ds_sin_control(codigo):
            counts["saltados"] += 1
            rows.append({"codigo": codigo, "canal": "-", "ref": "",
                         "actual": None, "objetivo": None, "accion": "saltado",
                         "detalle": "dropshipping sin control de stock",
                         "disponible": None})
            _SCAN_STATE["done"] = i
            continue
        if _combo_components(codigo):
            # Combo: disponible = cuántos se pueden armar de los componentes.
            disp = _combo_disponible(codigo)
        elif _ds_disp(codigo) is not None:
            # Dropshipping: stock del proveedor − colchón (no hay bodega BOUN).
            disp = _ds_disp(codigo)
        else:
            bog = int(p.get("qty_bogota") or 0)
            yop = int(p.get("qty_yopal") or 0)
            disp = max(0, bog + yop - _pending_cola(codigo))
        try:
            plan = _compute_plan(codigo, disp, reactivate=reactivate)
            res = _apply_plan(codigo, plan, order_id=tag, dry=dry,
                              force=channels, ignore_delta=True,
                              reactivate=reactivate)
        except Exception as e:
            counts["errores"] += 1
            rows.append({"codigo": codigo, "canal": "-", "ref": "", "actual": None,
                         "objetivo": None, "accion": "error",
                         "detalle": str(e)[:160], "disponible": disp})
            _SCAN_STATE["done"] = i
            continue
        for canal, lst in (res.get("canales") or {}).items():
            for r in (lst or []):
                row = _scan_row(canal, r, dry)
                row["codigo"] = codigo
                row["disponible"] = disp
                rows.append(row)
                a = row["accion"]
                if a == "escrito":
                    counts["cambios"] += 1
                    counts["escritos"] += 1
                elif a == "reactivada":
                    counts["cambios"] += 1; counts["escritos"] += 1
                    counts["reactivadas"] += 1
                elif a == "reactivaria":
                    counts["cambios"] += 1; counts["reactivadas"] += 1
                elif a in ("cambiaria", "escribiria"):
                    counts["cambios"] += 1
                elif a == "sin_cambio":
                    counts["sin_cambio"] += 1
                elif a.startswith("saltado"):
                    counts["saltados"] += 1
                else:
                    counts["errores"] += 1
        _SCAN_STATE["done"] = i
    _SCAN_STATE["status"] = "done"
    _SCAN_STATE["finished_at"] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    _safe(db.set_setting, "sync_scan_last", json.dumps({
        "mode": _SCAN_STATE["mode"], "channels": _SCAN_STATE["channels"],
        "counts": counts, "total": total,
        "finished_at": _SCAN_STATE["finished_at"]}))


def _scan_run_bg(channels: set, dry: bool):
    try:
        _scan_reconcile(channels, dry)
    except Exception as e:
        _SCAN_STATE.update({"status": "error", "error": str(e)[:200]})
    finally:
        if _SCAN_LOCK.locked():
            _SCAN_LOCK.release()


class ScanStartIn(BaseModel):
    mode: str = "preview"                 # "preview" (no escribe) | "apply"
    channels: Optional[list] = None       # default: los 4 canales


@app.post("/api/sync/scan-start")
def sync_scan_start(data: ScanStartIn, user: dict = Depends(_admin)):
    """Inicia un escaneo de reconciliación en segundo plano. mode='preview' no
    escribe nada (solo calcula actual→objetivo); mode='apply' escribe el
    disponible real en cada publicación de los canales elegidos (salta Full y
    catálogo, sin tope de salto). Avanza con /api/sync/scan-status."""
    dry = (data.mode or "preview") != "apply"
    chans = ({str(c).strip() for c in (data.channels or []) if str(c).strip()}
             or set(_APPLY_CHANNELS_VALIDOS))
    invalidos = chans - _APPLY_CHANNELS_VALIDOS
    if invalidos:
        raise HTTPException(400, "Canales no válidos: %s"
                            % ", ".join(sorted(invalidos)))
    if not _SCAN_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Ya hay un escaneo en curso")
    threading.Thread(target=_scan_run_bg, args=(chans, dry),
                     daemon=True).start()
    return {"ok": True, "started": True, "mode": "preview" if dry else "apply",
            "channels": sorted(chans)}


@app.get("/api/sync/scan-status")
def sync_scan_status(user: dict = Depends(_admin)):
    """Estado y avance del último escaneo (admin). Para no inflar la respuesta,
    devuelve solo las filas con cambio o incidencia (omite las 'sin_cambio').

    Mientras el escaneo está corriendo NO se devuelven las filas: el front solo
    pinta la barra de progreso (done/total/mode), y copiar/serializar la lista
    de filas —que crece— en cada sondeo dispara picos de memoria justo en la
    ventana del escaneo diario (causa de los OOM >512MB). Las filas se entregan
    solo cuando el escaneo termina (done/error)."""
    s = dict(_SCAN_STATE)
    status = s.get("status")
    if status == "running":
        # Respuesta liviana: solo lo que necesita la barra de progreso.
        return {"status": "running", "mode": s.get("mode"),
                "channels": s.get("channels"), "done": s.get("done", 0),
                "total": s.get("total", 0), "counts": s.get("counts"),
                "started_at": s.get("started_at")}
    # snapshot defensivo: el thread sigue haciendo append a la misma lista, y
    # copiar una lista que crece puede lanzar RuntimeError en CPython → reintenta.
    src = s.get("rows") or []
    for _ in range(3):
        try:
            rows = list(src)
            break
        except RuntimeError:
            time.sleep(0.05)
    else:
        rows = []
    s["rows"] = [r for r in rows if r.get("accion") != "sin_cambio"]
    s["rows_total"] = len(rows)
    return s


# ── Escaneo de reconciliación — AUTOMÁTICO diario (servidor) ─────────────────
# Corre el escaneo en modo Aplicar una vez al día a la hora configurada (hora
# Colombia, UTC-5). Idempotente por fecha (setting sync_scan_daily_last) para no
# repetir aunque el proceso reinicie por un cold-start. Respeta _SCAN_LOCK.

def _scan_daily_enabled() -> bool:
    return (db.get_setting("sync_scan_daily", "") == "1"
            or os.environ.get("SYNC_SCAN_DAILY", "") == "1")


def _scan_reactivate_enabled() -> bool:
    """Si el escaneo reactiva las publicaciones ML pausadas por falta de stock.
    Default ON (solo se desactiva poniendo el setting en '0')."""
    return db.get_setting("sync_scan_reactivate", "1") != "0"


def _ml_solo_bogota() -> bool:
    """Regla TEMPORAL: si está activa, MercadoLibre solo vende/refleja el stock de
    la bodega Bogotá (Yopal no cuenta para ML). Los demás canales usan ambas."""
    return db.get_setting("ml_solo_bogota", "") == "1"


def _scan_daily_hour() -> int:
    try:
        h = int(db.get_setting("sync_scan_daily_hour", "") or "4")
        return h if 0 <= h <= 23 else 4
    except Exception:
        return 4


def _scan_daily_loop():
    import datetime as _dt
    while True:
        try:
            if _scan_daily_enabled():
                # Hora local Colombia (UTC-5, sin horario de verano).
                now_co = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=5)
                hoy = now_co.strftime("%Y-%m-%d")
                if (now_co.hour == _scan_daily_hour()
                        and db.get_setting("sync_scan_daily_last", "") != hoy):
                    # Marca la fecha ANTES de correr → si reinicia a media corrida
                    # no la repite hoy. El escaneo es idempotente igual.
                    db.set_setting("sync_scan_daily_last", hoy)
                    if _SCAN_LOCK.acquire(blocking=False):
                        try:
                            _scan_reconcile(set(_APPLY_CHANNELS_VALIDOS),
                                            dry=False, tag="scan-auto")
                        finally:
                            if _SCAN_LOCK.locked():
                                _SCAN_LOCK.release()
        except Exception:
            pass
        time.sleep(60)   # revisa cada minuto


@app.on_event("startup")
def _start_scan_daily():
    threading.Thread(target=_scan_daily_loop, daemon=True).start()


# ── Stock REAL de ML Full por producto (meli_facility) ───────────────────────
# Antes, "ML Full" salía de ml_qty/ml_logistic guardados en cada vínculo: solo
# se refrescaban al abrir Mis Productos y solo contaban si la publicación
# ENTERA era fulfillment (las mixtas Flex+Full quedaban en 0). Ahora se lee
# GET /user-products/{upid}/stock → location "meli_facility" (= unidades en
# Full) para cada user_product vinculado (cuentas BOUN y KAT), cada 30 min en
# segundo plano. Caché persistente en el setting "inv_full_cache".
_FULL_LOCK = threading.Lock()
_FULL_STATE = {"ts": 0.0, "running": False, "up": None, "items": None,
               "err": "", "n_ok": 0, "n_err": 0, "dur": 0.0}
_FULL_TTL = 30 * 60


def _full_acct(channel) -> str:
    return "kat" if (channel or "") == "mercadolibre_kat" else "boun"


def _full_load():
    if _FULL_STATE["up"] is None:
        try:
            raw = db.get_setting("inv_full_cache", "") or ""
            d = json.loads(raw) if raw else {}
        except Exception:
            d = {}
        _FULL_STATE["up"] = d.get("up") or {}
        _FULL_STATE["items"] = d.get("items") or {}
        _FULL_STATE["ts"] = float(d.get("ts") or 0)
    return _FULL_STATE["up"], _FULL_STATE["items"]


def _full_keys_for_links(links):
    """Claves 'acct|upid' (únicas) de los vínculos ML de un producto, o None
    si algún vínculo ML no se pudo resolver a user_product."""
    _up, items = _full_load()
    keys, pending = set(), False
    for l in links or []:
        ch = l.get("channel") or "mercadolibre"
        if ch not in ("mercadolibre", "mercadolibre_kat"):
            continue
        acct = _full_acct(ch)
        upid = l.get("ml_upid") or ""
        if upid:
            keys.add(acct + "|" + upid)
            continue
        ups = items.get(acct + "|" + (l.get("ml_item_id") or ""))
        if ups is None:
            pending = True
            continue
        for u in ups:
            keys.add(acct + "|" + u)
    return keys, pending


def _full_qty_for_links(links):
    """Proveedor para db.inv_list_products: stock real en Full o None."""
    up, _items = _full_load()
    if not up:
        return None
    keys, pending = _full_keys_for_links(links)
    if pending:
        # Algún vínculo ML aún sin resolver: no dar un número a medias.
        return None
    if not keys:
        return None if pending else (0 if any(
            (l.get("channel") or "mercadolibre") in
            ("mercadolibre", "mercadolibre_kat") for l in links or []) else None)
    if any(k not in up for k in keys):
        return None
    return sum(int(up[k] or 0) for k in keys)


def _full_refresh():
    """Lee de ML el stock en Full de todos los user_products vinculados."""
    with _FULL_LOCK:
        if _FULL_STATE["running"]:
            return {"ok": False, "error": "ya_en_curso"}
        _FULL_STATE["running"] = True
    t0 = time.time()
    try:
        old_up, old_items = _full_load()
        _ch = "channel," if db.channel_supported() else ""
        links = db._sb_get("inventory_links?select=%sml_item_id,ml_upid" % _ch) or []
        need_items = {"boun": set(), "kat": set()}
        ups = set()
        for l in links:
            ch = l.get("channel") or "mercadolibre"
            if ch not in ("mercadolibre", "mercadolibre_kat"):
                continue
            acct = _full_acct(ch)
            if l.get("ml_upid"):
                ups.add((acct, l["ml_upid"]))
            elif l.get("ml_item_id"):
                need_items[acct].add(l["ml_item_id"])
        items = dict(old_items or {})
        # Vínculos sin user_product guardado: resolver por el item (incluye
        # las variaciones, cada una con su propio user_product).
        for acct, ids in need_items.items():
            ids = sorted(ids)
            for i in range(0, len(ids), 20):
                batch = ids[i:i + 20]
                r = _ml_request("GET", "/items?ids=%s&attributes=id,"
                                "user_product_id,variations" % ",".join(batch),
                                acct=acct)
                bodies = []
                if r is not None and r.status_code == 200:
                    try:
                        for e in (r.json() or []):
                            if isinstance(e, dict) and "body" in e:
                                if e.get("code") in (200, None):
                                    bodies.append(e.get("body") or {})
                            elif isinstance(e, dict):
                                bodies.append(e)
                    except Exception:
                        bodies = []
                got = {b.get("id") for b in bodies if b.get("id")}
                # Lo que el lote no resolvió se consulta de una en una.
                for iid in batch:
                    if iid in got:
                        continue
                    r1 = _ml_request("GET", "/items/%s?attributes=id,"
                                     "user_product_id,variations" % iid,
                                     acct=acct)
                    if r1 is not None and r1.status_code == 200:
                        try:
                            bodies.append(r1.json() or {})
                        except Exception:
                            pass
                for b in bodies:
                    iid = b.get("id")
                    if not iid:
                        continue
                    lst = []
                    if b.get("user_product_id"):
                        lst.append(b["user_product_id"])
                    for v in (b.get("variations") or []):
                        if isinstance(v, dict) and v.get("user_product_id"):
                            lst.append(v["user_product_id"])
                    lst = sorted(set(lst))
                    items[acct + "|" + iid] = lst
                    for u in lst:
                        ups.add((acct, u))
        up = dict(old_up or {})
        n_ok = n_err = 0
        for acct, u in sorted(ups):
            r = _ml_request("GET", "/user-products/%s/stock" % u, acct=acct)
            if r is None or r.status_code >= 500 or r.status_code == 429:
                n_err += 1      # se conserva el último valor conocido
                continue
            if r.status_code != 200:
                up[acct + "|" + u] = 0   # 404 = sin stock registrado
                n_ok += 1
                continue
            try:
                d = r.json() or {}
            except Exception:
                n_err += 1
                continue
            q = 0
            for loc in (d.get("locations") or []):
                if loc.get("type") == "meli_facility":
                    q += int(loc.get("quantity") or 0)
            up[acct + "|" + u] = q
            n_ok += 1
        ts = time.time()
        _FULL_STATE.update({"up": up, "items": items, "ts": ts, "n_ok": n_ok,
                            "n_err": n_err, "err": "", "dur": ts - t0})
        try:
            db.set_setting("inv_full_cache", json.dumps(
                {"ts": ts, "up": up, "items": items}, separators=(",", ":")))
        except Exception:
            pass
        return {"ok": True, "user_products": len(ups), "ok_n": n_ok,
                "errores": n_err, "segundos": round(ts - t0, 1)}
    except Exception as e:
        _FULL_STATE["err"] = str(e)[:200]
        return {"ok": False, "error": str(e)[:200]}
    finally:
        _FULL_STATE["running"] = False


def _full_loop():
    time.sleep(20)
    while True:
        try:
            _full_load()
            if time.time() - float(_FULL_STATE["ts"] or 0) >= _FULL_TTL:
                _full_refresh()
        except Exception:
            pass
        time.sleep(60)


@app.on_event("startup")
def _start_full_loop():
    db.FULL_PROVIDER = _full_qty_for_links
    threading.Thread(target=_full_loop, daemon=True).start()


@app.get("/api/inventory/full-status")
def inv_full_status(user: dict = Depends(_current_user)):
    up, items = _full_load()
    return {"ok": True, "ts": _FULL_STATE["ts"], "running": _FULL_STATE["running"],
            "user_products": len(up or {}), "items": len(items or {}),
            "ok_n": _FULL_STATE["n_ok"], "errores": _FULL_STATE["n_err"],
            "error": _FULL_STATE["err"], "segundos": round(_FULL_STATE["dur"], 1)}


@app.post("/api/inventory/full-refresh")
def inv_full_refresh(user: dict = Depends(_current_user)):
    """Refresca YA el stock real de Full (tarda ~1-2 min; corre en 2º plano)."""
    if _FULL_STATE["running"]:
        return {"ok": True, "started": False, "running": True}
    threading.Thread(target=_full_refresh, daemon=True).start()
    return {"ok": True, "started": True}


# ── Motor de sincronización — PLAN en DRY-RUN (no escribe en ningún canal) ────

@app.options("/api/sync/plan")
def sync_plan_preflight():
    return Response(status_code=204, headers=_EXPORT_CORS)


@app.get("/api/sync/plan")
def sync_plan(key: str = "", codigo: str = "", vendidos: int = 0):
    """Calcula el disponible de un código BOUN y cómo se repartiría entre las
    publicaciones activas de cada canal, simulando una venta de `vendidos`.
    NO escribe nada. Sirve para validar la lógica antes de activar la propagación.
    """
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    if not codigo:
        return JSONResponse({"error": "bad_request"}, status_code=400,
                            headers=_EXPORT_CORS)
    try:
        from urllib.parse import quote as _q
        import sync as _sync
        prows = db._sb_get(
            "inventory_products?code=eq.%s&select=id,code,name,qty_bogota,"
            "qty_yopal,qty_transit" % _q(codigo, safe="")) or []
        if not prows:
            return JSONResponse({"error": "codigo_no_encontrado",
                                 "codigo": codigo}, status_code=404,
                                headers=_EXPORT_CORS)
        p = prows[0]
        bog = int(p.get("qty_bogota") or 0)
        yop = int(p.get("qty_yopal") or 0)
        disponible = max(0, bog + yop - int(vendidos or 0))
        if _ds_disp(codigo) is not None:
            disponible = max(0, _ds_disp(codigo) - int(vendidos or 0))

        # ── MercadoLibre: publicaciones activas no-Full del código ──
        links = db._sb_get(
            "inventory_links?product_id=eq.%d&%sselect=ml_item_id,ml_sold60,"
            "ml_logistic" % (p["id"], db._ml_only_filter())) or []
        ml_pubs, ml_excluidas = [], []
        for l in links:
            iid = l.get("ml_item_id")
            if not iid:
                continue
            r = _ml_request("GET", "/items/%s?attributes=id,status,shipping"
                                   % iid)
            st = lg = None
            if r is not None and r.status_code == 200:
                jd = r.json(); st = jd.get("status")
                lg = (jd.get("shipping") or {}).get("logistic_type")
            if lg == "fulfillment":
                ml_excluidas.append({"item_id": iid, "motivo": "full"})
            elif st != "active":
                ml_excluidas.append({"item_id": iid, "motivo": st or "?"})
            else:
                ml_pubs.append({"key": iid,
                                "ventas": int(l.get("ml_sold60") or 0)})
        ml_reparto = _sync.reparto(disponible, ml_pubs)

        # ── Falabella: SKUs mapeados del código (desde el CSV) ──
        fal = _sync.falabella_skus(codigo)
        fal_pubs = [{"key": f["seller_sku"], "ventas": 0} for f in fal]
        fal_reparto = _sync.reparto(disponible, fal_pubs)

        out = {
            "codigo": codigo, "producto": p.get("name"),
            "stock": {"bogota": bog, "yopal": yop,
                      "transit": int(p.get("qty_transit") or 0)},
            "vendidos_simulado": int(vendidos or 0),
            "disponible_vendible": disponible,
            "canales": {
                "mercadolibre": {"activas": list(ml_reparto.keys()),
                                 "reparto": ml_reparto,
                                 "excluidas": ml_excluidas},
                "falabella": {"skus": [f["seller_sku"] for f in fal],
                              "reparto": fal_reparto,
                              "mapeado_en_csv": bool(fal)},
                "shopify_boun": {"pendiente": "credenciales_tienda"},
                "shopify_kat": {"pendiente": "credenciales_tienda"},
            },
            "dry_run": True,
            "nota": "Cálculo sin escribir en canales (Fase 1).",
        }
        return JSONResponse(out, headers=_EXPORT_CORS)
    except Exception as e:
        return JSONResponse({"error": str(e)[:200]}, status_code=502,
                            headers=_EXPORT_CORS)


# ── Pendientes de bodega (¿de qué bodega salió cada venta?) ──────────────────
# El disponible TOTAL ya se descontó en la venta; esto solo cuadra de cuál
# bodega salió. Los casos de una sola bodega con stock se auto-asignan en el
# motor; aquí quedan únicamente los ambiguos (ambas bodegas con stock).

class ConfirmBodegaIn(BaseModel):
    bodega: str


def _stock_map(codigos: list) -> dict:
    """{codigo: {name, qty_bogota, qty_yopal, img}} para una lista de códigos.
    La foto sale del thumb de ML (inventory_links.ml_thumb, subido a alta
    resolución) y, si no hay, de image_path cuando es una URL pública."""
    out = {}
    cods = [c for c in dict.fromkeys(codigos) if c]
    if not cods:
        return out
    # Una consulta por código con filtro code=eq.<código> (patrón probado del
    # motor). OJO: inventory_products NO tiene image_path → pedirla rompía TODO
    # el select (400). La foto sale de inventory_links.ml_thumb.
    for c in cods:
        rows = db._sb_get("inventory_products?code=eq.%s&select=id,code,name,"
                          "qty_bogota,qty_yopal&limit=1" % _q_(c)) or []
        if not rows:
            continue
        r = rows[0]
        img = ""
        links = db._sb_get("inventory_links?product_id=eq.%d&select=ml_thumb"
                           "&limit=10" % r.get("id")) or []
        for l in links:
            thumb = l.get("ml_thumb") or ""
            if thumb:
                img = _img_full(thumb)
                break
        out[c] = {"name": r.get("name"),
                  "qty_bogota": int(r.get("qty_bogota") or 0),
                  "qty_yopal": int(r.get("qty_yopal") or 0),
                  "img": img}
    return out


@app.get("/api/cola-bodega")
def cola_bodega_list(user: dict = Depends(_current_user)):
    rows = db._sb_get("cola_bodega?estado=eq.pendiente&select=id,codigo_boun,"
                      "nombre,cantidad,canal,order_id,created_at&"
                      "order=created_at.asc") or []
    sm = _stock_map([r.get("codigo_boun") for r in rows])
    out = []
    for r in rows:
        s = sm.get(r.get("codigo_boun"), {})
        out.append({
            "id": r.get("id"), "codigo_boun": r.get("codigo_boun"),
            "nombre": r.get("nombre") or s.get("name") or "",
            "cantidad": int(r.get("cantidad") or 0), "canal": r.get("canal"),
            "order_id": r.get("order_id"), "created_at": r.get("created_at"),
            "img": s.get("img", ""),
            "stock_bogota": s.get("qty_bogota", 0),
            "stock_yopal": s.get("qty_yopal", 0)})
    return {"pendientes": out, "total": len(out)}


@app.get("/api/cola-bodega/count")
def cola_bodega_count(user: dict = Depends(_current_user)):
    rows = db._sb_get("cola_bodega?estado=eq.pendiente&select=id") or []
    return {"count": len(rows)}


@app.post("/api/cola-bodega/{cid}/confirmar")
def cola_bodega_confirmar(cid: int, data: ConfirmBodegaIn,
                          user: dict = Depends(_current_user)):
    bodega = (data.bodega or "").strip().lower()
    if bodega not in ("bogota", "yopal"):
        raise HTTPException(400, "bodega debe ser 'bogota' o 'yopal'")
    rows = db._sb_get("cola_bodega?id=eq.%d&select=id,codigo_boun,cantidad,"
                      "estado,canal,order_id" % cid) or []
    if not rows:
        raise HTTPException(404, "Pendiente no encontrado")
    c = rows[0]
    if c.get("estado") != "pendiente":
        raise HTTPException(409, "Ese pendiente ya fue procesado")
    prows = db._sb_get("inventory_products?code=eq.%s&select=id,name,qty_bogota,"
                       "qty_yopal" % _q_(c["codigo_boun"])) or []
    if not prows:
        raise HTTPException(404, "Producto no está en el inventario central")
    p = prows[0]
    col = "qty_bogota" if bodega == "bogota" else "qty_yopal"
    actual = int(p.get(col) or 0)
    cant = int(c.get("cantidad") or 0)
    if actual < cant:
        nb = "Bogotá" if bodega == "bogota" else "Yopal"
        otra = "Yopal" if bodega == "bogota" else "Bogotá"
        raise HTTPException(400, "%s solo tiene %d; ¿salió de %s?"
                            % (nb, actual, otra))
    nuevo = actual - cant
    db._sb_patch("inventory_products", "id=eq.%d" % p["id"], {col: nuevo})
    db._sb_post("movimiento_stock", {
        "codigo_boun": c["codigo_boun"], "delta": -cant,
        "motivo": "asignacion_bodega_%s" % bodega, "canal": c.get("canal"),
        "order_id": c.get("order_id")})
    db._sb_patch("cola_bodega", "id=eq.%d" % cid, {
        "estado": "confirmado", "bodega_asignada": bodega,
        "confirmado_at": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")})
    return {"ok": True, "id": cid, "bodega": bodega, "saldo_nuevo": nuevo}


@app.post("/api/cola-bodega/{cid}/full")
def cola_bodega_full(cid: int, user: dict = Depends(_current_user)):
    rows = db._sb_get("cola_bodega?id=eq.%d&select=id,estado" % cid) or []
    if not rows:
        raise HTTPException(404, "Pendiente no encontrado")
    if rows[0].get("estado") != "pendiente":
        raise HTTPException(409, "Ese pendiente ya fue procesado")
    db._sb_patch("cola_bodega", "id=eq.%d" % cid, {
        "estado": "full", "confirmado_at": datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")})
    return {"ok": True, "id": cid, "estado": "full"}


# ── EMBARQUES · Mercancía en camino ──────────────────────────────────────────
# Un embarque = una compra/importación que viene en camino (China → agente de
# carga → bodega). Agrupa varias líneas de producto (cada línea = un SKU del
# inventario). Mientras el embarque está "en_camino", sus unidades se ven en el
# inventario como "En camino" (qty_transit) producto por producto. Al "arribar"
# se mueven de tránsito a la bodega destino, el costo del producto se actualiza
# por PROMEDIO PONDERADO y la parte de María José alimenta su liquidación.

def _emb_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emb_dt(v):
    """Normaliza una fecha 'YYYY-MM-DD' (o vacío → None) para Supabase."""
    v = (v or "").strip()
    return v[:10] if v else None


def _emb_calc_item(it: dict, usa_cbm: bool, cbm_rate: float) -> dict:
    """Recalcula CBM y flete de una línea de forma consistente en el servidor.
    CBM = (largo×ancho×alto / 1.000.000) × cant_cajas (cm³ → m³). Con la
    transportadora que cobra por CBM (usa_cbm) el flete = CBM × tarifa; si no,
    se respeta el flete que vino escrito a mano."""
    largo = float(it.get("caja_largo") or 0)
    ancho = float(it.get("caja_ancho") or 0)
    alto = float(it.get("caja_alto") or 0)
    cajas = float(it.get("cantidad_cajas") or 0)
    cbm = (largo * ancho * alto / 1_000_000.0) * cajas
    if cbm <= 0:                       # sin medidas: respeta el CBM enviado
        cbm = float(it.get("cbm") or 0)
    flete = cbm * float(cbm_rate or 0) if usa_cbm else float(it.get("valor_flete") or 0)
    return {"cbm": round(cbm, 6), "valor_flete": round(flete, 2)}


def _emb_item_row(it: dict, embarque_id: int, usa_cbm: bool,
                  cbm_rate: float) -> dict:
    """Arma la fila de embarque_items lista para insertar, tomando el snapshot
    del producto (código/nombre/foto) del inventario si hace falta."""
    code = (it.get("code") or "").strip()
    name = (it.get("name") or "").strip()
    thumb = (it.get("thumb") or "").strip()
    pid = it.get("product_id")
    if pid and (not code or not name):
        pr = db._sb_get("inventory_products?id=eq.%d&select=code,name"
                        % int(pid)) or []
        if pr:
            code = code or pr[0].get("code") or ""
            name = name or pr[0].get("name") or ""
    calc = _emb_calc_item(it, usa_cbm, cbm_rate)
    return {
        "embarque_id": embarque_id,
        "product_id": int(pid) if pid else None,
        "code": code, "name": name, "thumb": thumb,
        "cantidad": float(it.get("cantidad") or 0),
        "costo_unit_china": float(it.get("costo_unit_china") or 0),
        "bodega_destino": "yopal" if (it.get("bodega_destino") == "yopal")
                          else "bogota",
        "caja_largo": float(it.get("caja_largo") or 0),
        "caja_ancho": float(it.get("caja_ancho") or 0),
        "caja_alto": float(it.get("caja_alto") or 0),
        "cantidad_cajas": float(it.get("cantidad_cajas") or 0),
        "peso": float(it.get("peso") or 0),
        "cbm": calc["cbm"], "valor_flete": calc["valor_flete"],
        "mj_cantidad": float(it.get("mj_cantidad") or 0),
        "mj_anchor": _emb_dt(it.get("mj_anchor")),
        "recibo": (it.get("recibo") or "").strip() or None,
    }


def _emb_transit(product_id, delta, code, motivo):
    """SUMA (o resta, delta<0) unidades a 'En camino' (qty_transit) de un
    producto, sin bajar de 0, y deja traza en movimiento_stock."""
    if not product_id or not delta:
        return
    rows = db._sb_get("inventory_products?id=eq.%d&select=id,qty_transit"
                      % int(product_id)) or []
    if not rows:
        return
    actual = float(rows[0].get("qty_transit") or 0)
    nuevo = max(0.0, actual + float(delta))
    db._sb_patch("inventory_products", "id=eq.%d" % int(product_id),
                 {"qty_transit": nuevo})
    try:
        db._sb_post("movimiento_stock", {
            "codigo_boun": code or "", "delta": int(delta),
            "motivo": motivo, "canal": "manual", "order_id": ""})
    except Exception:
        pass


def _emb_with_items():
    """Lee todos los embarques con sus líneas y totales calculados."""
    embs = db._sb_get("embarques?select=*&order=created_at.desc") or []
    its = db._sb_get("embarque_items?select=*&order=id.asc") or []
    # Recibos: solo metadatos (NO el base64 'data', para no pesar el listado).
    recs = db._sb_get("embarque_recibos?select=id,embarque_id,nombre,mime,"
                      "size_bytes,nota,created_at&order=id.asc") or []
    by_emb = {}
    for it in its:
        by_emb.setdefault(it.get("embarque_id"), []).append(it)
    rec_by_emb = {}
    for r in recs:
        rec_by_emb.setdefault(r.get("embarque_id"), []).append(r)
    for e in embs:
        e["recibos"] = rec_by_emb.get(e.get("id"), [])
        items = by_emb.get(e.get("id"), [])
        e["items"] = items
        e["n_items"] = len(items)
        e["total_unidades"] = int(sum(float(i.get("cantidad") or 0)
                                      for i in items))
        e["valor_mercancia"] = round(sum(
            float(i.get("cantidad") or 0) * float(i.get("costo_unit_china") or 0)
            for i in items), 2)
        e["valor_flete"] = round(sum(float(i.get("valor_flete") or 0)
                                     for i in items), 2)
        e["valor_total"] = round(e["valor_mercancia"] + e["valor_flete"], 2)
        e["cbm_total"] = round(sum(float(i.get("cbm") or 0)
                                   for i in items), 4)
        # Total de cajas/bultos: el valor manual del envío o, si no, la suma
        # de las cajas de cada línea (para verificar al recibir).
        e["cajas_total"] = int(round(float(e.get("total_cajas") or 0)
                               or sum(float(i.get("cantidad_cajas") or 0)
                                      for i in items)))
        e["mj_unidades"] = int(sum(float(i.get("mj_cantidad") or 0)
                                   for i in items))
    return embs


class EmbItemIn(BaseModel):
    product_id: Optional[int] = None
    code: Optional[str] = ""
    name: Optional[str] = ""
    thumb: Optional[str] = ""
    cantidad: float = 0
    costo_unit_china: float = 0
    bodega_destino: str = "bogota"
    caja_largo: float = 0
    caja_ancho: float = 0
    caja_alto: float = 0
    cantidad_cajas: float = 0
    peso: float = 0
    cbm: float = 0
    valor_flete: float = 0
    mj_cantidad: float = 0
    mj_anchor: Optional[str] = None
    recibo: Optional[str] = ""


# Estados en tránsito (la mercancía aún no llega a bodega): mantienen las
# unidades en "En camino" (qty_transit). 'arribado' se hace por /arribar y
# 'cancelado' por DELETE; ninguno de esos dos se setea por PATCH de estado.
#
# Las etapas espejan EXACTAMENTE el tablero del agente de carga (Envío DC ·
# encargosdc-tracking.productlift.dev), en orden:
#   bodega_agente  → "Bodega 🏭"
#   puerto_salida  → "Puerto de salida 🛂"
#   en_camino      → "Navegando 🛳️"
#   puerto_llegada → "Puerto de llegada 🚢"
#   nacionalizacion→ "Nacionalización 🛃"
# así la etapa se copia tal cual la publica el agente, sin interpretaciones.
_EMB_TRANSIT = ("bodega_agente", "puerto_salida", "en_camino",
                "puerto_llegada", "nacionalizacion")


class EmbarqueIn(BaseModel):
    nombre: Optional[str] = ""
    transportadora: str = "Envios DC"
    usa_cbm: bool = True
    cbm_rate: float = 1700000
    fecha_compra: Optional[str] = None
    fecha_entrega_agente: Optional[str] = None
    eta: Optional[str] = None
    estado: Optional[str] = "bodega_agente"
    contenedor: Optional[str] = ""
    total_cajas: Optional[float] = 0
    notas: Optional[str] = ""
    items: List[EmbItemIn] = []


class EmbarquePatchIn(BaseModel):
    nombre: Optional[str] = None
    transportadora: Optional[str] = None
    usa_cbm: Optional[bool] = None
    cbm_rate: Optional[float] = None
    fecha_compra: Optional[str] = None
    fecha_entrega_agente: Optional[str] = None
    eta: Optional[str] = None
    estado: Optional[str] = None
    contenedor: Optional[str] = None
    total_cajas: Optional[float] = None
    notas: Optional[str] = None
    items: Optional[List[EmbItemIn]] = None


@app.get("/api/embarques")
def embarques_list(user: dict = Depends(_current_user)):
    try:
        embs = _emb_with_items()
    except Exception:
        embs = []
    en_camino = sum(1 for e in embs if e.get("estado") == "en_camino")
    return {"ok": True, "generado": _emb_now(),
            "counts": {"en_camino": en_camino, "total": len(embs)},
            "embarques": embs}


@app.get("/api/embarques/count")
def embarques_count(user: dict = Depends(_current_user)):
    """Devuelve el estado de cada embarque (id→estado) para que el badge del
    menú sea una NOTIFICACIÓN de cambios (solo aparece cuando un estado cambió
    desde la última vez que se abrió la sección), no un contador permanente."""
    try:
        rows = db._sb_get("embarques?select=id,estado") or []
        states = {str(r.get("id")): r.get("estado") for r in rows}
        transit = sum(1 for r in rows if r.get("estado") in _EMB_TRANSIT)
        return {"count": transit, "states": states}
    except Exception:
        return {"count": 0, "states": {}}


@app.post("/api/embarques")
def embarques_create(data: EmbarqueIn, user: dict = Depends(_current_user)):
    est = (data.estado or "bodega_agente")
    if est not in _EMB_TRANSIT:
        est = "bodega_agente"
    head = {
        "nombre": (data.nombre or "").strip() or None,
        "transportadora": (data.transportadora or "Envios DC").strip(),
        "usa_cbm": bool(data.usa_cbm),
        "cbm_rate": float(data.cbm_rate or 0),
        "fecha_compra": _emb_dt(data.fecha_compra),
        "fecha_entrega_agente": _emb_dt(data.fecha_entrega_agente),
        "eta": _emb_dt(data.eta),
        "contenedor": (data.contenedor or "").strip() or None,
        "total_cajas": float(data.total_cajas or 0) or None,
        "notas": (data.notas or "").strip() or None,
        "estado": est,
        "created_by": user.get("username", ""),
        "created_at": _emb_now(),
    }
    e = db._sb_post("embarques", head)
    if not e or not e.get("id"):
        raise HTTPException(400, "No se pudo crear el embarque")
    eid = e["id"]
    for it in (data.items or []):
        row = _emb_item_row(it.dict(), eid, head["usa_cbm"], head["cbm_rate"])
        db._sb_post("embarque_items", row)
        # En camino → suma a "En camino" (qty_transit) del producto.
        if row.get("product_id") and row["cantidad"] > 0:
            _emb_transit(row["product_id"], row["cantidad"], row.get("code"),
                         "embarque_en_camino #%d" % eid)
    return {"ok": True, "id": eid}


@app.patch("/api/embarques/{eid}")
def embarques_update(eid: int, data: EmbarquePatchIn,
                     user: dict = Depends(_current_user)):
    rows = db._sb_get("embarques?id=eq.%d&select=*" % eid) or []
    if not rows:
        raise HTTPException(404, "Embarque no encontrado")
    emb = rows[0]
    if emb.get("estado") == "arribado":
        raise HTTPException(409, "El embarque ya arribó; no se puede editar.")
    head = {}
    for f in ("nombre", "transportadora", "contenedor", "notas"):
        v = getattr(data, f)
        if v is not None:
            head[f] = (v.strip() or None)
    if data.estado is not None and data.estado in _EMB_TRANSIT:
        # Cambio de etapa de tránsito (no toca stock). 'arribado' va por
        # /arribar y 'cancelado' por DELETE.
        head["estado"] = data.estado
        # ETA automática: al pasar a "navegando" (en_camino) con Envío DC, si no
        # hay fecha de arribo, se estima en +2 meses (≈60 días).
        if (data.estado == "en_camino" and emb.get("estado") != "en_camino"):
            trans = (head.get("transportadora") or emb.get("transportadora")
                     or "").lower()
            cur_eta = head.get("eta", emb.get("eta"))
            if "envios dc" in trans and not cur_eta:
                from datetime import timedelta as _td
                head["eta"] = (datetime.now(timezone.utc).date()
                               + _td(days=60)).isoformat()
    if data.usa_cbm is not None:
        head["usa_cbm"] = bool(data.usa_cbm)
    if data.cbm_rate is not None:
        head["cbm_rate"] = float(data.cbm_rate or 0)
    if data.total_cajas is not None:
        head["total_cajas"] = float(data.total_cajas or 0) or None
    for f in ("fecha_compra", "fecha_entrega_agente", "eta"):
        v = getattr(data, f)
        if v is not None:
            head[f] = _emb_dt(v)
    if head:
        db._sb_patch("embarques", "id=eq.%d" % eid, head)
    # Si llegan líneas nuevas, se reemplazan (revertiendo el tránsito anterior).
    if data.items is not None:
        usa_cbm = head.get("usa_cbm", emb.get("usa_cbm", True))
        cbm_rate = head.get("cbm_rate", emb.get("cbm_rate", 0))
        old = db._sb_get("embarque_items?embarque_id=eq.%d&select=*" % eid) or []
        for it in old:
            if it.get("product_id") and float(it.get("cantidad") or 0) > 0:
                _emb_transit(it["product_id"], -float(it["cantidad"]),
                             it.get("code"), "embarque_editado #%d" % eid)
        db._sb_delete("embarque_items", "embarque_id=eq.%d" % eid)
        for it in data.items:
            row = _emb_item_row(it.dict(), eid, usa_cbm, cbm_rate)
            db._sb_post("embarque_items", row)
            if row.get("product_id") and row["cantidad"] > 0:
                _emb_transit(row["product_id"], row["cantidad"],
                             row.get("code"), "embarque_en_camino #%d" % eid)
    return {"ok": True, "id": eid}


@app.delete("/api/embarques/{eid}")
def embarques_delete(eid: int, user: dict = Depends(_admin)):
    rows = db._sb_get("embarques?id=eq.%d&select=estado" % eid) or []
    if not rows:
        raise HTTPException(404, "Embarque no encontrado")
    # Cualquier etapa de tránsito tiene las unidades sumadas en qty_transit
    # (no solo 'en_camino') → al borrar hay que devolverlas siempre, si no el
    # "En camino" del inventario queda inflado.
    if rows[0].get("estado") in _EMB_TRANSIT:
        its = db._sb_get("embarque_items?embarque_id=eq.%d&select=*"
                         % eid) or []
        for it in its:
            if it.get("product_id") and float(it.get("cantidad") or 0) > 0:
                _emb_transit(it["product_id"], -float(it["cantidad"]),
                             it.get("code"), "embarque_eliminado #%d" % eid)
    db._sb_delete("embarques", "id=eq.%d" % eid)   # cascade → items
    return {"ok": True}


class ArribarIn(BaseModel):
    # {"<item_id>": "bogota"|"yopal"} — bodega elegida al confirmar el arribo.
    bodegas: dict = {}


@app.post("/api/embarques/{eid}/arribar")
def embarques_arribar(eid: int, data: ArribarIn = ArribarIn(),
                      user: dict = Depends(_current_user)):
    """Marca el embarque como ARRIBADO. Por cada línea: resta sus unidades de
    'En camino', las suma a la bodega destino (la que se confirma al arribar,
    o la guardada en la línea), actualiza el costo del producto por PROMEDIO
    PONDERADO (costo del stock físico Bogotá+Yopal + costo landed nuevo) y, si
    parte es de María José, la marca para su liquidación."""
    bodegas = data.bodegas or {}
    rows = db._sb_get("embarques?id=eq.%d&select=*" % eid) or []
    if not rows:
        raise HTTPException(404, "Embarque no encontrado")
    emb = rows[0]
    if emb.get("estado") == "arribado":
        raise HTTPException(409, "El embarque ya estaba marcado como arribado.")
    its = db._sb_get("embarque_items?embarque_id=eq.%d&select=*" % eid) or []
    aplicados = 0
    # Fecha de arribo en hora Colombia (UTC-5).
    hoy = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%d")
    for it in its:
        pid = it.get("product_id")
        cant = float(it.get("cantidad") or 0)
        if not pid or cant <= 0:
            continue
        pr = db._sb_get(
            "inventory_products?id=eq.%d&select=id,code,cost_product,"
            "cost_shipping,qty_bogota,qty_yopal,qty_transit,owner,mj_qty,"
            "mj_consumed,mj_anchor" % int(pid)) or []
        if not pr:
            continue
        p = pr[0]
        # Base del promedio: stock FÍSICO ya costeado (Bogotá + Yopal).
        phys = float(p.get("qty_bogota") or 0) + float(p.get("qty_yopal") or 0)
        cp_old = float(p.get("cost_product") or 0)
        cs_old = float(p.get("cost_shipping") or 0)
        cp_new = float(it.get("costo_unit_china") or 0)
        cs_new = (float(it.get("valor_flete") or 0) / cant) if cant else 0.0
        tot = phys + cant
        if tot > 0:
            cp_avg = (phys * cp_old + cant * cp_new) / tot
            cs_avg = (phys * cs_old + cant * cs_new) / tot
        else:
            cp_avg, cs_avg = cp_new, cs_new
        bod = bodegas.get(str(it.get("id"))) or it.get("bodega_destino")
        bod = "yopal" if bod == "yopal" else "bogota"
        col = "qty_yopal" if bod == "yopal" else "qty_bogota"
        bod_actual = float(p.get(col) or 0)
        transit_new = max(0.0, float(p.get("qty_transit") or 0) - cant)
        patch = {
            "cost_product": round(cp_avg, 2),
            "cost_shipping": round(cs_avg, 2),
            col: bod_actual + cant,
            "qty_transit": transit_new,
        }
        # ── María José: parte de la línea que es de ella ──
        # Las unidades que llegan SOLO cuentan ventas desde la fecha de arribo
        # (hoy): se guardan como un tramo nuevo, nunca se mezclan con ventas
        # anteriores de BOUN.
        mj = float(it.get("mj_cantidad") or 0)
        if mj > 0:
            if p.get("owner") == "MARIA_JOSE":
                # Con cupo -> se le suman las unidades nuevas. Si esta en
                # "todas las unidades" (mj_qty 0) se deja asi: convertirlo en
                # cupo dejaba por fuera sus ventas anteriores al inicio.
                old_q = float(p.get("mj_qty") or 0)
                if old_q > 0:
                    patch["mj_qty"] = old_q + mj
                    _tr = _mj_tramos_get()
                    lst = _tr.get(str(pid)) or [
                        {"qty": old_q,
                         "anchor": (str(p.get("mj_anchor"))[:10]
                                    if p.get("mj_anchor") else None)}]
                    lst.append({"qty": mj, "anchor": hoy})
                    _tr[str(pid)] = lst
                    _mj_tramos_set(_tr)
            else:
                patch["owner"] = "MARIA_JOSE"
                patch["mj_qty"] = mj
                patch["mj_consumed"] = 0
                patch["mj_anchor"] = hoy
                _tr = _mj_tramos_get()
                _tr[str(pid)] = [{"qty": mj, "anchor": hoy}]
                _mj_tramos_set(_tr)
        db._sb_patch("inventory_products", "id=eq.%d" % int(pid), patch)
        try:
            db._sb_post("movimiento_stock", {
                "codigo_boun": it.get("code") or "", "delta": int(cant),
                "motivo": "arribo_embarque_%s #%d" % (
                    "yopal" if col == "qty_yopal" else "bogota", eid),
                "canal": "manual", "order_id": ""})
        except Exception:
            pass
        db._sb_patch("embarque_items", "id=eq.%d" % it.get("id"),
                     {"arribado": True, "bodega_destino": bod})
        aplicados += 1
    db._sb_patch("embarques", "id=eq.%d" % eid,
                 {"estado": "arribado", "arribado_at": _emb_now()})
    # Fuerza re-sync de la liquidación de María José en su próxima carga.
    try:
        _MJ_CACHE["ts"] = 0
    except Exception:
        pass
    return {"ok": True, "id": eid, "lineas_aplicadas": aplicados}


# ── Recibos del agente (Envío DC) adjuntos a un embarque ─────────────────────
class EmbReciboIn(BaseModel):
    nombre: str = "recibo"
    mime: str = "image/jpeg"
    data: str = ""              # base64 (sin el prefijo data:...;base64,)
    nota: Optional[str] = ""


@app.post("/api/embarques/{eid}/recibo")
def embarque_recibo_add(eid: int, body: EmbReciboIn,
                        user: dict = Depends(_current_user)):
    """Adjunta un recibo (imagen/PDF) a un embarque. El archivo llega en base64;
    se guarda para reportarlo a Envío DC y rastrear la mercancía."""
    rows = db._sb_get("embarques?id=eq.%d&select=id" % eid) or []
    if not rows:
        raise HTTPException(404, "Embarque no encontrado")
    raw = (body.data or "")
    if "," in raw[:64] and raw[:5] == "data:":   # por si llega el dataURL entero
        raw = raw.split(",", 1)[1]
    if not raw:
        raise HTTPException(400, "Archivo vacío")
    # Tamaño aproximado del binario a partir del base64.
    size = int(len(raw) * 3 / 4)
    if size > 9 * 1024 * 1024:
        raise HTTPException(400, "El archivo supera 9 MB; sube uno más liviano.")
    r = db._sb_post("embarque_recibos", {
        "embarque_id": eid,
        "nombre": (body.nombre or "recibo")[:200],
        "mime": (body.mime or "application/octet-stream")[:80],
        "data": raw,
        "size_bytes": size,
        "nota": (body.nota or "")[:200],
        "created_by": user.get("username", ""),
    })
    if not r or not r.get("id"):
        raise HTTPException(400, "No se pudo guardar el recibo")
    return {"ok": True, "id": r["id"], "size_bytes": size}


@app.get("/api/embarques/recibo/{rid}")
def embarque_recibo_get(rid: int, authorization: Optional[str] = Header(None),
                        k: str = ""):
    """Devuelve el archivo del recibo. Auth por sesión (Bearer) o ?k=token."""
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    authed = bool(token and k == token)
    if not authed:
        try:
            authed = bool(_current_user(authorization))
        except Exception:
            authed = False
    if not authed:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    rows = db._sb_get("embarque_recibos?id=eq.%d&select=nombre,mime,data" % rid) or []
    if not rows:
        raise HTTPException(404, "Recibo no encontrado")
    rec = rows[0]
    try:
        blob = base64.b64decode(rec.get("data") or "")
    except Exception:
        raise HTTPException(500, "Recibo corrupto")
    headers = {"Content-Disposition": 'inline; filename="%s"'
               % (rec.get("nombre") or "recibo")}
    return Response(content=blob,
                    media_type=rec.get("mime") or "application/octet-stream",
                    headers=headers)


@app.delete("/api/embarques/recibo/{rid}")
def embarque_recibo_delete(rid: int, user: dict = Depends(_current_user)):
    db._sb_delete("embarque_recibos", "id=eq.%d" % rid)
    return {"ok": True}


# ── Shopify OAuth (captura del Admin API token de cada tienda) ───────────────
# Instala la app "BOUN Sync Stock" en una tienda y guarda su token en Supabase
# (app_settings), sin que nadie tenga que copiar el token a mano.

_SHOP_SCOPES = ("read_products,write_products,read_inventory,write_inventory,"
                "read_orders,write_orders,read_locations,"
                # Sin estos scopes, GET /orders/{id}/fulfillment_orders.json
                # devuelve 403 y el tablero de despachos NO puede marcar la
                # orden como enviada ni notificar al cliente (bug 16-ago-2026).
                "read_merchant_managed_fulfillment_orders,"
                "write_merchant_managed_fulfillment_orders,"
                "read_assigned_fulfillment_orders,"
                "write_assigned_fulfillment_orders,"
                "read_fulfillments,write_fulfillments")
_SHOP_REDIRECT = "https://boun-web-deploy.onrender.com/shopify/callback"


def _shopify_app_creds(shop: str = ""):
    """Credenciales de la app Shopify. Por-tienda (shopify_api_key::{shop}) si
    existen, si no las globales (la app de BOUN). KAT está en otra organización
    y usa su propia app (creds por-tienda)."""
    cid = db.get_setting("shopify_api_key::%s" % shop, "") if shop else ""
    sec = db.get_setting("shopify_api_secret::%s" % shop, "") if shop else ""
    if not cid:
        cid = (db.get_setting("shopify_api_key", "")
               or os.environ.get("SHOPIFY_API_KEY", ""))
    if not sec:
        sec = (db.get_setting("shopify_api_secret", "")
               or os.environ.get("SHOPIFY_API_SECRET", ""))
    return cid, sec


@app.get("/shopify/install")
def shopify_install(shop: str = "", key: str = ""):
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    shop = (shop or "").strip()
    cid, _sec = _shopify_app_creds(shop)
    if not cid:
        return JSONResponse({"error": "missing_shopify_api_key"},
                            status_code=500)
    if not shop.endswith(".myshopify.com"):
        return JSONResponse({"error": "bad_shop",
                             "hint": "usa el dominio .myshopify.com"},
                            status_code=400)
    import urllib.parse as _u
    url = ("https://%s/admin/oauth/authorize?client_id=%s&scope=%s"
           "&redirect_uri=%s&state=boun" % (
               shop, cid, _SHOP_SCOPES, _u.quote(_SHOP_REDIRECT, safe="")))
    return RedirectResponse(url)


@app.get("/shopify/callback")
async def shopify_callback(request: Request):
    params = dict(request.query_params)
    shop = params.get("shop", "")
    code = params.get("code", "")
    cid, sec = _shopify_app_creds(shop)
    given_hmac = params.get("hmac", "")
    if not (cid and sec and shop and code):
        return HTMLResponse("<h3>Falta configuración o parámetros.</h3>",
                            status_code=400)
    # Verificar HMAC del callback
    msg = "&".join("%s=%s" % (k, params[k]) for k in sorted(params)
                   if k not in ("hmac", "signature"))
    calc = _hmac.new(sec.encode(), msg.encode(), _hashlib.sha256).hexdigest()
    if not _hmac.compare_digest(calc, given_hmac):
        return HTMLResponse("<h3>HMAC inválido.</h3>", status_code=401)
    # Intercambiar code por access_token
    try:
        import requests as _rq
        r = _rq.post("https://%s/admin/oauth/access_token" % shop,
                     json={"client_id": cid, "client_secret": sec,
                           "code": code}, timeout=20)
        if r.status_code != 200:
            return HTMLResponse("<h3>Error al obtener token: %s</h3>"
                                % r.text[:200], status_code=502)
        tok = r.json().get("access_token", "")
        db.set_setting("shopify_token::%s" % shop, tok)
        # Guardar también el location principal
        try:
            lr = _rq.get("https://%s/admin/api/2025-01/locations.json" % shop,
                         headers={"X-Shopify-Access-Token": tok}, timeout=15)
            locs = lr.json().get("locations", []) if lr.status_code == 200 else []
            if locs:
                db.set_setting("shopify_location::%s" % shop,
                               str(locs[0].get("id")))
        except Exception:
            pass
        return HTMLResponse(
            "<h2>✅ Tienda conectada: %s</h2>"
            "<p>El token quedó guardado de forma segura. Ya puedes cerrar "
            "esta pestaña.</p>" % shop)
    except Exception as e:
        return HTMLResponse("<h3>Error: %s</h3>" % str(e)[:200],
                            status_code=502)


@app.get("/shopify/status")
def shopify_status(key: str = ""):
    token = os.environ.get("BOUN_EXPORT_TOKEN", "")
    if not token or key != token:
        return JSONResponse({"error": "unauthorized"}, status_code=401,
                            headers=_EXPORT_CORS)
    rows = db._sb_get("app_settings?key=like.shopify_*&select=key,value") or []
    out = {}
    for r in rows:
        k = r.get("key", "")
        out[k] = "***" if ("token" in k or "secret" in k) else r.get("value")
    return JSONResponse({"configurado": out}, headers=_EXPORT_CORS)


# ── Ofertas relámpago: plan/decisiones/metricas (aprobación móvil) ────────────

@app.get("/api/relampago/{clave}")
def relampago_get(clave: str, user: dict = Depends(_current_user)):
    import json as _rjson
    raw = db.get_setting("relampago_" + clave, "") or ""
    try:
        datos = _rjson.loads(raw) if raw else None
    except Exception:
        datos = None
    return {"ok": True, "clave": clave, "datos": datos}


@app.post("/api/relampago/{clave}")
def relampago_set(clave: str, datos: dict, user: dict = Depends(_current_user)):
    import json as _rjson
    from datetime import datetime as _rdt
    datos = dict(datos or {})
    datos["_actualizado"] = _rdt.utcnow().isoformat() + "Z"
    try:
        datos["_por"] = str((user or {}).get("username") or (user or {}).get("name") or "web")
    except Exception:
        datos["_por"] = "web"
    db.set_setting("relampago_" + clave, _rjson.dumps(datos, ensure_ascii=False))
    return {"ok": True, "clave": clave}


# ── ENVÍOS FLEX · UNILOGIX ───────────────────────────────────────────────────
# Cuenta corriente con la mensajería de última milla que entrega los envíos
# Mercado Envíos Flex (logistic_type=self_service) de la cuenta ML BOUN.
#
# • Envíos: se leen de MercadoLibre (órdenes BOUN → envío self_service), sin
#   tocar el portal de Unilogix. Un cargo por ENVÍO (shipment), no por orden:
#   las órdenes de un mismo pack comparten envío y se cobran una sola vez.
# • Corte diario 1:00 p. m. (hora Colombia, por hora de VENTA en ML): lo vendido
#   antes de la 1 entra al corte de ese día; lo de después, al del día siguiente.
# • Tarifa Same Day PM de la propuesta Unilogix (vigente a 31-dic-2026) por
#   ciudad de entrega y rango de peso facturable = max(físico, A×L×A/5000).
# • Persistencia sin migraciones SQL: app_settings
#     flex_corte::YYYY-MM-DD → JSON del corte (lista de envíos)
#     flex_pagos             → JSON con los pagos hechos a Unilogix
#     flex_desde             → inicio del servicio (default 13-oct-2026 1 p. m.)
#     flex_web               → pedidos de la web BOUN (Shopify) en Bogotá/Soacha/Chía
#                              con guía Unilogix (o «Envío Prioritario» aún sin guía)
#     flex_extra             → envíos Unilogix por fuera de ML cargados a mano (spot,
#                              WhatsApp, etc.)
#     flex_propio            → {ship: {...}} envíos Flex que entregó el mensajero de
#                              BOUN (Unilogix los cancela en su portal) → no se cobran
#   Solo cuenta envíos que salen de la bodega de Bogotá (sender_address).
#   Los últimos 3 cortes se recalculan en cada sync; los anteriores quedan
#   congelados tal como se guardaron.

_FLEX_TZ = timezone(timedelta(hours=-5))
_FLEX_CUT_HOUR = 13
_FLEX_DESDE_DEF = "2026-10-13T13:00:00"
_FLEX_CITIES = ["Bogotá", "Soacha", "Medellín", "Cali", "Chía"]
_FLEX_TIERS = [  # (nombre, desde_kg, hasta_kg, [Bogotá, Soacha, Medellín, Cali, Chía])
    ("Liviano", 0.0, 5.0, [8600, 9200, 9600, 9600, 12800]),
    ("Semipesado", 5.0, 13.0, [11200, 12200, 11200, 11200, 13600]),
    ("Pesado", 13.0, 25.0, [13200, 14200, 13200, 13200, 15200]),
    ("Extrapesado", 25.0, 40.0, [32600, 43200, 32600, 32600, 53800]),
]
_FLEX_MED_METRO = ("medell", "envigado", "itag", "sabaneta", "bello", "la estrella",
                   "caldas", "copacabana", "girardota", "rionegro")
_FLEX_CACHE = {"ts": 0.0}
_FLEX_TTL = 600
_FLEX_LOCK = threading.Lock()
_FLEX_SHIP = {}   # cache en memoria de envíos ML ya consultados {sid: dict}


def _flex_norm(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return s.lower().strip()


def _flex_city(state, city, municipality):
    """Ciudad de la TARIFA (una de _FLEX_CITIES) o '' si no hay tarifa."""
    blob = " | ".join(_flex_norm(x) for x in (city, municipality, state))
    if "soacha" in blob:
        return "Soacha"
    if "chia" in _flex_norm(city) or "chia" in _flex_norm(municipality):
        return "Chía"
    if "bogot" in blob:
        return "Bogotá"
    if "cali" == _flex_norm(city) or "santiago de cali" in blob:
        return "Cali"
    if any(k in blob for k in _FLEX_MED_METRO) and "antioquia" in blob:
        return "Medellín"
    return ""


def _flex_price(city, bill_kg):
    ci = _FLEX_CITIES.index(city) if city in _FLEX_CITIES else -1
    for name, lo, hi, prices in _FLEX_TIERS:
        if bill_kg <= hi:
            return name, (prices[ci] if ci >= 0 else None)
    return "Fuera de tarifa (>40 kg)", None


def _flex_cut_of(dt_co):
    d = dt_co.date()
    if dt_co.hour >= _FLEX_CUT_HOUR:
        d = d + timedelta(days=1)
    # Unilogix no entrega sábados ni domingos: lo vendido el viernes después de
    # la 1:00 p. m. (o en fin de semana) es del corte del lunes.
    while d.weekday() >= 5:
        d = d + timedelta(days=1)
    return d.isoformat()


def _flex_parse_dims(sh):
    """(alto, largo, ancho, kg) desde el envío ML. ML da 'HxWxL,peso_g'."""
    cands = []
    for it in (sh.get("shipping_items") or []):
        if it.get("dimensions"):
            cands.append(it.get("dimensions"))
    if isinstance(sh.get("dimensions"), str):
        cands.append(sh.get("dimensions"))
    for raw in cands:
        try:
            dims, w = str(raw).split(",")
            a, b, c = [float(x) for x in dims.lower().split("x")]
            return a, b, c, float(w) / 1000.0
        except Exception:
            continue
    d = sh.get("dimensions") if isinstance(sh.get("dimensions"), dict) else {}
    try:
        return (float(d.get("height") or 0), float(d.get("length") or 0),
                float(d.get("width") or 0), float(d.get("weight") or 0) / 1000.0)
    except Exception:
        return 0.0, 0.0, 0.0, 0.0


def _flex_shipment(sid):
    if sid in _FLEX_SHIP:
        return _FLEX_SHIP[sid]
    r = _ml_request("GET", "/shipments/%s" % sid)
    if r is None or r.status_code != 200:
        return None
    sh = r.json() or {}
    _FLEX_SHIP[sid] = sh
    return sh


def _flex_envio_from(order, sh):
    """Fila de envío Flex (dict) a partir de la orden y su envío ML."""
    ra = sh.get("receiver_address") or {}
    state = (ra.get("state") or {}).get("name", "")
    city = (ra.get("city") or {}).get("name", "")
    muni = (ra.get("municipality") or {}).get("name", "")
    barrio = (ra.get("neighborhood") or {}).get("name", "")
    ciudad = _flex_city(state, city, muni)
    # Localidad: el primer nombre que no sea la ciudad/estado ("Suba", "Usme"…).
    loc = ""
    for cand in (muni, city):
        if cand and "bogot" not in _flex_norm(cand) and _flex_norm(cand) != _flex_norm(state):
            loc = cand
            break
    if not loc:
        loc = barrio or city or state
    h, l, w, kg = _flex_parse_dims(sh)
    vol = (h * l * w) / 5000.0 if (h and l and w) else 0.0
    bill = max(kg, vol)
    rango, tarifa = _flex_price(ciudad, bill)
    items = order.get("order_items") or []
    prod = " + ".join(((oi.get("item") or {}).get("title") or "")[:60] for oi in items) or "—"
    sku = ", ".join(filter(None, ((oi.get("item") or {}).get("seller_sku") or "" for oi in items)))
    qty = sum(int(oi.get("quantity") or 0) for oi in items)
    sold = order.get("date_created", "")
    try:
        sdt = datetime.fromisoformat(sold.replace("Z", "+00:00")).astimezone(_FLEX_TZ)
        sold_co = sdt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        sdt, sold_co = None, sold[:16].replace("T", " ")
    return {
        "ship": str(sh.get("id") or (order.get("shipping") or {}).get("id") or ""),
        "orders": [str(order.get("id"))],
        "pack": str(order.get("pack_id") or ""),
        "sold": sold_co, "cut": _flex_cut_of(sdt) if sdt else "",
        "prod": prod, "sku": sku, "qty": qty,
        "value": float(order.get("total_amount") or 0),
        "estado": sh.get("status") or "", "subestado": sh.get("substatus") or "",
        "ciudad": ciudad, "loc": loc, "barrio": barrio, "state": state,
        "addr": ra.get("address_line") or "",
        "h": round(h, 1), "l": round(l, 1), "w": round(w, 1),
        "kg": round(kg, 3), "vol": round(vol, 3), "bill": round(bill, 3),
        "rango": rango, "tarifa": tarifa,
        "cobrable": (sh.get("status") or "") != "cancelled",
    }


def _flex_desde():
    raw = db.get_setting("flex_desde", "") or _FLEX_DESDE_DEF
    try:
        return datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_FLEX_TZ)
    except Exception:
        return datetime.strptime(_FLEX_DESDE_DEF, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_FLEX_TZ)


def _flex_sync(dias=14):
    """Relee de ML los envíos Flex de los últimos `dias` días de cortes y los guarda."""
    from ml_scraper import _ml_session_auth, ML_API
    s, uid = _ml_session_auth()
    if not s:
        raise RuntimeError("MercadoLibre sin conexión")
    now = datetime.now(_FLEX_TZ)
    today_cut = _flex_cut_of(now)
    # Ventana de 14 días (antes 2): si nadie abría la sección varios días, los cortes
    # intermedios quedaban sin guardar (p. ej. el corte del 16-oct, 8 envíos / $73.000).
    first_cut = (datetime.fromisoformat(today_cut) - timedelta(days=int(dias))).date()
    # Se lee desde 4 días antes del primer corte: un corte de LUNES recibe lo
    # vendido desde el viernes 1:00 p. m. Antes se leía solo desde el día previo
    # y el corte del lunes perdía las ventas del fin de semana al recalcularse
    # (13-nov: 18 envíos facturados por Unilogix que no salían en la web).
    since = datetime.combine(first_cut - timedelta(days=4), datetime.min.time(),
                             tzinfo=_FLEX_TZ).replace(hour=_FLEX_CUT_HOUR)
    since = max(since, _flex_desde())
    fmt = "%Y-%m-%dT%H:%M:%S.000-05:00"
    by_ship = {}
    offset = 0
    while True:
        r = s.get("%s/orders/search?seller=%s&order.date_created.from=%s"
                  "&order.date_created.to=%s&sort=date_asc&limit=50&offset=%d"
                  % (ML_API, uid, since.strftime(fmt), now.strftime(fmt), offset),
                  timeout=20)
        if r.status_code != 200:
            raise RuntimeError("ML orders/search %s" % r.status_code)
        d = r.json()
        res = d.get("results", [])
        for od in res:
            # Una orden cancelada/devuelta DESPUÉS de entregarse igual la cobra
            # Unilogix: se decide por el estado del envío (cancelled = no cobrable).
            sid = (od.get("shipping") or {}).get("id")
            if not sid:
                continue
            sid = str(sid)
            if sid in by_ship:   # pack: misma guía, se cobra una sola vez
                by_ship[sid]["orders"].append(str(od.get("id")))
                by_ship[sid]["value"] += float(od.get("total_amount") or 0)
                by_ship[sid]["qty"] += sum(int(oi.get("quantity") or 0)
                                           for oi in od.get("order_items") or [])
                continue
            lt = (od.get("shipping") or {}).get("logistic_type")
            sh = _flex_shipment(sid)
            if sh is None:
                continue
            lt = lt or sh.get("logistic_type")
            if lt != "self_service":
                continue
            # Unilogix recoge en la bodega de Bogotá: un Flex despachado desde
            # otra bodega (p. ej. Flex Medellín) no es de esta cuenta.
            snd = sh.get("sender_address") or {}
            sblob = _flex_norm(" ".join([(snd.get("city") or {}).get("name", ""),
                                         (snd.get("state") or {}).get("name", "")]))
            if sblob.strip() and "bogot" not in sblob:
                continue
            # Dropshipping: esos envíos Flex los entrega el proveedor (Derocha
            # Express), no Unilogix → se liquidan en la sección Dropshipping.
            if all(dropship.is_ds_item((oi.get("item") or {}).get("id") or "",
                                       (oi.get("item") or {}).get("seller_sku") or "")
                   for oi in (od.get("order_items") or [])) and od.get("order_items"):
                continue
            by_ship[sid] = _flex_envio_from(od, sh)
        offset += 50
        if offset >= d.get("paging", {}).get("total", 0) or not res:
            break
    cuts = {}
    for e in by_ship.values():
        if e["cut"]:
            cuts.setdefault(e["cut"], []).append(e)
    desde_cut = _flex_cut_of(_flex_desde())
    day = first_cut
    while day.isoformat() <= today_cut:
        k = day.isoformat()
        if k >= desde_cut:
            envs = sorted(cuts.get(k, []), key=lambda x: x["sold"])
            prev = db.get_setting("flex_corte::" + k, "")
            if envs or prev:
                db.set_setting("flex_corte::" + k, json.dumps(
                    {"fecha": k, "leido": now.strftime("%Y-%m-%d %H:%M"),
                     "cerrado": k < today_cut,
                     "envios": envs}, ensure_ascii=False))
        day += timedelta(days=1)
    # Pedidos de la web en Bogotá (no rompe la sync de ML si Shopify falla).
    try:
        _flex_web_sync()
        _FLEX_CACHE["web_err"] = ""
    except Exception as e:
        _FLEX_CACHE["web_err"] = str(e)[:200]
    _FLEX_CACHE["ts"] = time.time()


def _flex_totals(c):
    envs = c.get("envios") or []
    cobr = [e for e in envs if e.get("cobrable", True)]
    c["n"] = len(cobr)
    c["total"] = sum((e.get("tarifa") or 0) for e in cobr)
    c["sin_tarifa"] = sum(1 for e in cobr if e.get("tarifa") is None)


def _flex_overrides():
    """{ship: 'YYYY-MM-DD'}: envíos que Unilogix factura en OTRO corte que el de la venta."""
    try:
        return json.loads(db.get_setting("flex_envio_corte", "") or "{}") or {}
    except Exception:
        return {}


_FLEX_WEB_CITIES = ("Bogotá", "Soacha", "Chía")


def _flex_json(key, default):
    try:
        v = json.loads(db.get_setting(key, "") or "null")
    except Exception:
        return default
    return default if v is None or not isinstance(v, type(default)) else v


def _flex_propios():
    """{ship: {nota, fecha, por}}: envíos que entregó el mensajero de BOUN.
    Unilogix los cancela en su portal y no los factura → no se cobran."""
    return _flex_json("flex_propio", {})


def _flex_unilogix_guia(fulfillments):
    """Guía Unilogix del pedido Shopify ('' si lo llevó otra transportadora)."""
    import re as _re
    for f in fulfillments or []:
        comp = _flex_norm(f.get("tracking_company") or "")
        nums = list(f.get("tracking_numbers") or [])
        if f.get("tracking_number") and f.get("tracking_number") not in nums:
            nums.append(f.get("tracking_number"))
        for n in nums:
            n = str(n or "").strip()
            if not n:
                continue
            if "unilogix" in comp:
                return n
            # Guías Unilogix: 7 dígitos (37xxxxx). Interrapidísimo usa 12.
            if _re.fullmatch(r"\d{7}", n) and "interrap" not in comp:
                return n
    return ""


def _flex_web_sync():
    """Pedidos de la web BOUN (Shopify) en Bogotá/Soacha/Chía que entrega Unilogix.
    Entra el pedido con guía Unilogix; un «Envío Prioritario en Bogotá» aún sin guía
    entra como pendiente. Con guía de otra transportadora o rótulo a mano
    (mensajero propio) NO entra. Corte = día del despacho (cuando Unilogix lo
    recoge), porque así sale en su portal y en su factura."""
    shop = _SHOPIFY_SHOPS["shopify_boun"]
    tok = db.get_setting("shopify_token::%s" % shop, "")
    if not tok:
        raise RuntimeError("Shopify BOUN sin token")
    desde = _flex_desde()
    now = datetime.now(_FLEX_TZ)
    fields = ("id,name,created_at,cancelled_at,total_price,shipping_address,"
              "shipping_lines,fulfillments,line_items")
    orders = _shopify_orders_full(shop, tok, (desde - timedelta(days=1)).isoformat(),
                                  now.isoformat(), fields)
    out = {}
    for o in orders:
        sa = o.get("shipping_address") or {}
        ciudad = _flex_city(sa.get("province", ""), sa.get("city", ""), "")
        if ciudad not in _FLEX_WEB_CITIES:
            continue
        fuls = o.get("fulfillments") or []
        guia = _flex_unilogix_guia(fuls)
        prio = any("prioritario" in _flex_norm(sl.get("title"))
                   for sl in (o.get("shipping_lines") or []))
        con_otra_guia = (not guia) and any(
            f.get("tracking_number") or f.get("tracking_numbers") for f in fuls)
        if not guia and (not prio or con_otra_guia or o.get("cancelled_at")):
            continue
        try:
            cdt = datetime.fromisoformat(o["created_at"]).astimezone(_FLEX_TZ)
        except Exception:
            continue
        if cdt < desde - timedelta(hours=12):
            continue
        fdt = None
        for f in fuls:
            try:
                fdt = datetime.fromisoformat(f.get("created_at")).astimezone(_FLEX_TZ)
                break
            except Exception:
                pass
        cut = fdt.date().isoformat() if (guia and fdt) else _flex_cut_of(cdt)
        items = o.get("line_items") or []
        kg = sum(float(it.get("grams") or 0) * int(it.get("quantity") or 1)
                 for it in items) / 1000.0
        rango, tarifa = _flex_price(ciudad, kg)
        name = str(o.get("name") or "")
        out[name] = {
            "ship": "web-%s" % name.lstrip("#"), "origen": "web", "guia": guia,
            "orders": [name], "order_id": str(o.get("id") or ""), "pack": "",
            "sold": cdt.strftime("%Y-%m-%d %H:%M"), "cut": cut,
            "despacho": fdt.strftime("%Y-%m-%d %H:%M") if fdt else "",
            "prod": " + ".join((it.get("title") or "")[:60] for it in items) or "—",
            "sku": ", ".join(filter(None, (it.get("sku") or "" for it in items))),
            "qty": sum(int(it.get("quantity") or 0) for it in items),
            "value": float(o.get("total_price") or 0),
            "estado": "delivered" if guia else "ready_to_ship", "subestado": "",
            "ciudad": ciudad, "loc": ciudad, "barrio": "",
            "state": sa.get("province", ""), "addr": sa.get("address1") or "",
            "cliente": sa.get("name") or "", "prioritario": prio,
            "pendiente_guia": not guia,
            "h": 0, "l": 0, "w": 0, "kg": round(kg, 3), "vol": 0, "bill": round(kg, 3),
            "rango": rango, "tarifa": tarifa, "cobrable": True,
        }
    db.set_setting("flex_web", json.dumps(out, ensure_ascii=False))
    return out


def _flex_extra_rows():
    """Envíos Unilogix fuera de MercadoLibre: web (auto) + cargados a mano."""
    rows = list(_flex_json("flex_web", {}).values())
    for m in _flex_json("flex_extra", []):
        f = (m.get("fecha") or "")[:10]
        if not f:
            continue
        rows.append({
            "ship": "man-%s" % m.get("id"), "id": m.get("id"), "origen": "manual",
            "guia": m.get("guia") or "", "orders": [], "pack": "",
            "sold": f + " 12:00", "cut": f,
            "prod": m.get("descripcion") or "Envío fuera de MercadoLibre",
            "sku": "", "qty": 1, "value": 0, "estado": "delivered", "subestado": "",
            "ciudad": m.get("ciudad") or "Bogotá", "loc": m.get("ciudad") or "Bogotá",
            "barrio": "", "state": "", "addr": m.get("direccion") or "",
            "cliente": m.get("cliente") or "", "nota": m.get("nota") or "",
            "h": 0, "l": 0, "w": 0, "kg": 0, "vol": 0, "bill": 0,
            "rango": m.get("rango") or "Liviano", "tarifa": m.get("tarifa"),
            "cobrable": True, "created_by": m.get("created_by", ""),
        })
    return rows


def _flex_summary():
    rows = db._sb_get("app_settings?key=like.flex_corte::*&select=key,value") or []
    cortes = []
    for r in rows:
        try:
            c = json.loads(r.get("value") or "{}")
        except Exception:
            continue
        cortes.append(c)
    # Envíos Unilogix por fuera de MercadoLibre (web BOUN + cargados a mano).
    try:
        extra = _flex_extra_rows()
    except Exception:
        extra = []
    if extra:
        by_f = {c.get("fecha"): c for c in cortes}
        hoy_cut = _flex_cut_of(datetime.now(_FLEX_TZ))
        for e in extra:
            k = e.get("cut")
            if not k:
                continue
            t = by_f.get(k)
            if t is None:
                t = {"fecha": k, "cerrado": k < hoy_cut, "envios": []}
                by_f[k] = t
                cortes.append(t)
            t.setdefault("envios", []).append(dict(e))
    # Envíos que Unilogix no facturó en su corte: se pasan al corte indicado.
    ov = _flex_overrides()
    if ov:
        by_f = {c.get("fecha"): c for c in cortes}
        for c in list(cortes):
            keep = []
            for e in (c.get("envios") or []):
                dst = ov.get(str(e.get("ship")))
                if dst and dst != c.get("fecha"):
                    e = dict(e, movido_de=c.get("fecha"))
                    t = by_f.get(dst)
                    if t is None:
                        t = {"fecha": dst, "cerrado": False, "envios": []}
                        by_f[dst] = t
                        cortes.append(t)
                    t.setdefault("envios", []).append(e)
                else:
                    keep.append(e)
            c["envios"] = keep
    prop = _flex_propios()
    n_prop = 0
    v_prop = 0
    for c in cortes:
        for e in (c.get("envios") or []):
            p = prop.get(str(e.get("ship")))
            if p is not None:
                if e.get("cobrable", True):
                    n_prop += 1
                    v_prop += (e.get("tarifa") or 0)
                e["propio"] = True
                e["propio_nota"] = (p or {}).get("nota", "")
                e["motivo"] = (p or {}).get("motivo", "propio")
                e["cobrable"] = False
    out = []
    for c in cortes:
        _flex_totals(c)
        if not (c.get("envios") or []) and c.get("fecha", "")[:10] and \
                datetime.strptime(c["fecha"][:10], "%Y-%m-%d").weekday() >= 5:
            continue   # corte de sábado/domingo ya sin envíos (regla anterior)
        out.append(c)
    cortes = out
    cortes.sort(key=lambda c: c.get("fecha", ""))
    try:
        pagos = json.loads(db.get_setting("flex_pagos", "") or "[]")
    except Exception:
        pagos = []
    costo = sum(c["total"] for c in cortes)
    pagado = sum(float(p.get("monto") or 0) for p in pagos)
    return {
        "cortes": cortes, "pagos": sorted(pagos, key=lambda p: p.get("fecha", "")),
        "kpis": {"saldo": round(costo - pagado, 2), "costo": round(costo, 2),
                 "pagado": round(pagado, 2), "envios": sum(c["n"] for c in cortes),
                 "cortes": len(cortes),
                 "promedio_dia": round(costo / len(cortes), 2) if cortes else 0},
        "tarifas": {"ciudades": _FLEX_CITIES,
                    "rangos": [{"rango": n, "desde": lo, "hasta": hi, "precios": p}
                               for n, lo, hi, p in _FLEX_TIERS]},
        "desde": _flex_desde().strftime("%Y-%m-%d %H:%M"),
        "corte_hora": _FLEX_CUT_HOUR,
        "propios": {"n": n_prop, "valor": v_prop},
        "web_error": _FLEX_CACHE.get("web_err", ""),
    }


@app.get("/api/flex")
def flex_get(force: bool = False, dias: int = 14, user: dict = Depends(_current_user)):
    """Envíos Flex · Unilogix: cortes diarios, costo, pagos y saldo."""
    err = ""
    syncing = False
    stale = (time.time() - _FLEX_CACHE["ts"]) > _FLEX_TTL
    if force:
        # «↻ Actualizar»: relee ML y responde con lo nuevo.
        if _FLEX_LOCK.acquire(blocking=False):
            try:
                _flex_sync(max(14, min(int(dias or 14), 90)))
            except Exception as e:
                err = str(e)[:200]
                _FLEX_CACHE["err"] = err
            finally:
                _FLEX_LOCK.release()
        else:
            syncing = True
    elif stale:
        # Carga normal: responde YA con lo guardado y relee ML en segundo plano
        # (tras un reinicio de Render la relectura de 14 días tarda >1 min).
        if _FLEX_LOCK.acquire(blocking=False):
            def _bg():
                try:
                    _flex_sync()
                    _FLEX_CACHE["err"] = ""
                except Exception as e:
                    _FLEX_CACHE["err"] = str(e)[:200]
                finally:
                    _FLEX_LOCK.release()
            threading.Thread(target=_bg, daemon=True).start()
        syncing = True
    err = err or _FLEX_CACHE.get("err", "")
    out = _flex_summary()
    out["syncing"] = syncing
    out["cache_age_min"] = int((time.time() - _FLEX_CACHE["ts"]) / 60) if _FLEX_CACHE["ts"] else None
    out["sync_error"] = err
    return out


class FlexPagoIn(BaseModel):
    monto: float
    fecha: Optional[str] = None
    nota: Optional[str] = ""
    semana: Optional[str] = None  # lunes (YYYY-MM-DD) de la semana que cubre el pago


@app.post("/api/flex/pago")
def flex_pago_add(data: FlexPagoIn, user: dict = Depends(_current_user)):
    """Registra un pago hecho a Unilogix (resta del saldo)."""
    if not data.monto or data.monto <= 0:
        raise HTTPException(400, "El monto debe ser mayor a 0.")
    try:
        pagos = json.loads(db.get_setting("flex_pagos", "") or "[]")
    except Exception:
        pagos = []
    p = {"id": secrets.token_hex(6), "monto": round(float(data.monto), 2),
         "fecha": (data.fecha or datetime.now(_FLEX_TZ).strftime("%Y-%m-%d"))[:10],
         "nota": (data.nota or "").strip()[:200],
         "semana": (data.semana or "")[:10],
         "created_by": user.get("username", "")}
    pagos.append(p)
    db.set_setting("flex_pagos", json.dumps(pagos, ensure_ascii=False))
    return {"ok": True, "id": p["id"]}


class FlexEnvioCorteIn(BaseModel):
    ship: str
    corte: Optional[str] = ""   # 'YYYY-MM-DD'; vacío = volver al corte original


@app.post("/api/flex/envio-corte")
def flex_envio_corte(data: FlexEnvioCorteIn, user: dict = Depends(_admin)):
    """Mueve un envío a otro corte (p. ej. uno que Unilogix no facturó en su semana)."""
    ov = _flex_overrides()
    if data.corte:
        ov[str(data.ship)] = data.corte[:10]
    else:
        ov.pop(str(data.ship), None)
    db.set_setting("flex_envio_corte", json.dumps(ov, ensure_ascii=False))
    return {"ok": True, "overrides": ov}


@app.delete("/api/flex/pago/{pid}")
def flex_pago_del(pid: str, user: dict = Depends(_current_user)):
    try:
        pagos = json.loads(db.get_setting("flex_pagos", "") or "[]")
    except Exception:
        pagos = []
    keep = [p for p in pagos if p.get("id") != pid]
    db.set_setting("flex_pagos", json.dumps(keep, ensure_ascii=False))
    return {"ok": len(keep) != len(pagos)}


class FlexExtraIn(BaseModel):
    fecha: str                       # corte YYYY-MM-DD (día que Unilogix lo recogió)
    guia: Optional[str] = ""
    cliente: Optional[str] = ""
    descripcion: Optional[str] = ""
    ciudad: Optional[str] = "Bogotá"
    rango: Optional[str] = "Liviano"
    direccion: Optional[str] = ""
    tarifa: Optional[float] = None   # vacío = la de la tabla (ciudad + rango)
    nota: Optional[str] = ""


@app.post("/api/flex/extra")
def flex_extra_add(data: FlexExtraIn, user: dict = Depends(_current_user)):
    """Agrega un envío Unilogix por fuera de MercadoLibre (spot, WhatsApp…)."""
    f = (data.fecha or "")[:10]
    try:
        datetime.strptime(f, "%Y-%m-%d")
    except Exception:
        raise HTTPException(400, "Fecha inválida (YYYY-MM-DD).")
    ciudad = data.ciudad if data.ciudad in _FLEX_CITIES else "Bogotá"
    rango = data.rango or "Liviano"
    tarifa = data.tarifa
    if tarifa is None or tarifa <= 0:
        ci = _FLEX_CITIES.index(ciudad)
        tarifa = next((pr[ci] for n, lo, hi, pr in _FLEX_TIERS if n == rango), None)
    lst = _flex_json("flex_extra", [])
    m = {"id": secrets.token_hex(5), "fecha": f, "guia": (data.guia or "").strip()[:40],
         "cliente": (data.cliente or "").strip()[:80],
         "descripcion": (data.descripcion or "").strip()[:120],
         "ciudad": ciudad, "rango": rango, "direccion": (data.direccion or "").strip()[:160],
         "tarifa": tarifa, "nota": (data.nota or "").strip()[:200],
         "created_by": user.get("username", ""),
         "created_at": datetime.now(_FLEX_TZ).strftime("%Y-%m-%d %H:%M")}
    lst.append(m)
    db.set_setting("flex_extra", json.dumps(lst, ensure_ascii=False))
    return {"ok": True, "id": m["id"], "tarifa": tarifa}


@app.delete("/api/flex/extra/{eid}")
def flex_extra_del(eid: str, user: dict = Depends(_current_user)):
    lst = _flex_json("flex_extra", [])
    keep = [m for m in lst if m.get("id") != eid]
    db.set_setting("flex_extra", json.dumps(keep, ensure_ascii=False))
    return {"ok": len(keep) != len(lst)}


class FlexPropioIn(BaseModel):
    ships: List[str]
    propio: bool = True
    nota: Optional[str] = ""
    motivo: Optional[str] = "propio"   # "propio" | "no_facturado"


@app.post("/api/flex/propio")
def flex_propio(data: FlexPropioIn, user: dict = Depends(_current_user)):
    """Marca/desmarca envíos entregados por el mensajero de BOUN (no se cobran)."""
    prop = _flex_propios()
    for sid in data.ships or []:
        sid = str(sid).strip()
        if not sid:
            continue
        if data.propio:
            prop[sid] = {"nota": (data.nota or "").strip()[:200],
                         "motivo": "no_facturado" if data.motivo == "no_facturado" else "propio",
                         "fecha": datetime.now(_FLEX_TZ).strftime("%Y-%m-%d %H:%M"),
                         "por": user.get("username", "")}
        else:
            prop.pop(sid, None)
    db.set_setting("flex_propio", json.dumps(prop, ensure_ascii=False))
    return {"ok": True, "n": len(prop)}


@app.get("/api/flex/debug-envio")
def flex_debug_envio(sid: str = "", user: dict = Depends(_admin)):
    """Diagnóstico (solo admin): envío ML crudo + cómo lo interpreta la sección."""
    if not sid:
        return {"ok": False, "error": "falta sid"}
    _FLEX_SHIP.pop(sid, None)
    sh = _flex_shipment(sid)
    if sh is None:
        return {"ok": False, "error": "no se pudo leer el envío"}
    return {"ok": True, "envio": sh,
            "interpretado": _flex_envio_from({"id": "", "order_items": []}, sh)}


# ── DROPSHIPPING (módulo dropship.py) ───────────────────────────────────────
# Productos en la bodega de un proveedor externo (Derocha / catálogo Dropi).
# El motor de stock consulta `_ds_disp`; aquí se exponen sus endpoints.

def _ds_propagate(codigo: str, disp: int):
    """Reparte el nuevo disponible de un código dropshipping entre sus
    publicaciones (solo escribe en los canales de la lista blanca del motor).
    Sin tope de salto: una lectura de Dropi puede mover el stock mucho."""
    plan = _compute_plan(codigo, int(disp))
    return _apply_plan(codigo, plan, order_id="dropship-sync", ignore_delta=True)


app.include_router(dropship.build_router(_current_user, _admin, _ml_request,
                                         _ds_propagate))

# ── DEVOLUCIONES (módulo devoluciones.py) ────────────────────────────────────
app.include_router(devoluciones.build_router(_current_user, _admin,
                                             _cerebro_set_heartbeat))


# ── Frontend estático ────────────────────────────────────────────────────────

# Render solo redespliega cuando cambia algo dentro de backend/ (rootDir). Al subir
# cambios SOLO del frontend, actualiza esta marca para que el deploy se dispare.
_FRONT_BUILD = "2026-12-30 Devoluciones: sección nueva con foto y revisión de cada producto"
_FRONT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")


class _NoCacheStatic(StaticFiles):
    """Sirve el frontend con `Cache-Control: no-cache` (revalidar siempre).

    Starlette no manda Cache-Control en estáticos, así que el navegador aplica
    caché HEURÍSTICA: como index.html pide "/app.js" sin ?v=, tras un deploy los
    usuarios seguían ejecutando el app.js VIEJO durante horas (p. ej. etapas de
    embarque nuevas que salían mal etiquetadas) hasta forzar recarga.
    Con `no-cache` el navegador sigue usando el ETag → 304 barato si no cambió,
    y baja el archivo solo cuando de verdad cambió.
    """

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers.setdefault("Cache-Control", "no-cache")
        return resp


@app.get("/")
def index():
    return FileResponse(os.path.join(_FRONT, "index.html"),
                        headers={"Cache-Control": "no-cache"})


app.mount("/", _NoCacheStatic(directory=_FRONT), name="static")
