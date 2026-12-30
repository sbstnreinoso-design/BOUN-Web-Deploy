"""DEVOLUCIONES — lo que vuelve de MercadoLibre (cuenta BOUN), con foto.

La skill diaria «devoluciones-ml» lee Posventa en MercadoLibre y manda aquí el
estado de cada caso (POST /api/devoluciones/report). El equipo registra en la
web en qué estado llegó cada producto; esa revisión NUNCA la pisa la skill.

Se guarda en app_settings (`devoluciones_v1`), sin tablas nuevas. La lectura va
directo a Supabase y, si falla, se corta con error: escribir sobre una lectura
vacía borraría las revisiones del equipo.
"""
import io
import json
import re
import secrets
import threading
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

import database as db
import devoluciones_media as media

KEY = "devoluciones_v1"
TASK_ID = "devoluciones-ml"
TOPE = 1500                      # casos guardados como máximo
_LOCK = threading.Lock()
_TICKETS = {}                    # ticket → vence (epoch)
_CO = timezone(timedelta(hours=-5))
_ML = "https://vendedores.mercadolibre.com.co"
_CORS = {"Access-Control-Allow-Origin": _ML,
         "Access-Control-Allow-Methods": "POST, OPTIONS",
         "Access-Control-Allow-Headers": "Content-Type",
         "Cache-Control": "no-store"}
_MES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7,
        "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dic": 12}

TENEMOS = ["Sí", "No", "Buscando"]
ESTADOS = ["Como nuevo", "Empaque dañado", "Usado o con marcas", "Defectuoso",
           "Roto", "Otro producto"]
COMPLETO = ["Completo", "Faltan partes"]
FUNCIONA = ["Sí", "No", "No aplica"]
ACCIONES = ["Volver a vender", "Enviar a Full", "Devolver a De Rocha",
            "Reportar a ML", "Reparar", "Dar de baja"]
_OPC = {"tenemos": TENEMOS, "estado": ESTADOS, "completo": COMPLETO,
        "funciona": FUNCIONA, "accion": ACCIONES}
# Situaciones que siguen vivas en ML: la skill las vuelve a leer cada día.
ABIERTAS = {"reclamo", "espera", "revisar", "camino", "comprador", "full_retiro", "otro"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hoy() -> date:
    return datetime.now(_CO).date()


def _fecha(dia, mes, ref: date) -> Optional[str]:
    """'31','diciembre' → fecha ISO del año más cercano a `ref`."""
    m = _MES.get((mes or "")[:3].lower())
    if not m:
        return None
    best = None
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            d = date(y, m, int(dia))
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    return best.isoformat() if best else None


def situacion(titulo: str, sub: str = "", ev: str = "", donde: str = "") -> str:
    t = (titulo or "").lower()
    if "en espera de respuesta" in t or "esperando respuesta" in t:
        return "espera"
    if "para resolver" in t or "reclamo abierto" in t or "mediación abierta" in t:
        return "reclamo"
    if "para revisar" in t:
        return "revisar"
    if "solicita el retiro" in t:
        return "full_retiro"
    if "a la venta" in t:
        return "full_ok"
    if "en camino" in t or "llegará" in t or "llega hoy" in t:
        return "camino"
    if "en preparación" in t or "devolución habilitada" in t:
        return "comprador"
    if t.startswith("devuelto el"):
        return "llego"
    if "devolución finalizada" in t or "devolución revisada" in t:
        return "full_ok" if donde == "full" else "llego"
    if ("reclamo cerrado" in t or "reclamo finalizado" in t or "mediación finalizada" in t
            or "cancelada" in t or "no entregado" in t or "entregada" in t):
        return "cerrado"
    return "otro"


def limite(titulo: str, ref: date) -> Optional[str]:
    t = (titulo or "").lower()
    if "para revisar" not in t and "para resolver" not in t:
        return None
    m = re.search(r"hasta el (?:\w+ )?(\d{1,2}) de (\w+)", t)
    if m:
        return _fecha(m[1], m[2], ref)
    if "hoy" in t:
        return ref.isoformat()
    if "mañana" in t:
        return (ref + timedelta(days=1)).isoformat()
    return None


def llego(titulo: str, sub: str, ev: str, ref: date) -> Optional[str]:
    m = re.search(r"^(\d{1,2}) (\w{3}) [\d:]+ \| (?:Entregamos el paquete|Te devolvimos un paquete)",
                  ev or "")
    if m:
        return _fecha(m[1], m[2], ref)
    m = re.search(r"lleg[óo] el (?:\w+ )?(\d{1,2}) de (\w+)", sub or "", re.I) or \
        re.search(r"devuelto el (?:\w+ )?(\d{1,2}) de (\w+)", titulo or "", re.I)
    return _fecha(m[1], m[2], ref) if m else None


def donde(direccion: str) -> str:
    d = (direccion or "").lower()
    if "full" in d or "almacenamiento" in d:
        return "full"
    if "deck 29" in d or "27-80" in d:
        return "yopal"
    if "calle 158" in d:
        return "bogota"
    return ""


def _load() -> dict:
    rows = db._sb_get("app_settings?key=eq.%s&select=value" % KEY)
    if rows is None:
        raise HTTPException(503, "No se pudo leer la base de datos. Intenta de nuevo en un momento.")
    if not rows:
        return {"items": {}, "corrida": None}
    try:
        d = json.loads(rows[0]["value"])
        assert isinstance(d.get("items"), dict)
        return d
    except Exception:
        raise HTTPException(500, "Los datos de devoluciones no se pudieron interpretar. No se cambió nada.")


def _save(d: dict):
    r = db._sb_post("app_settings",
                    {"key": KEY, "value": json.dumps(d, ensure_ascii=False)},
                    upsert=True)
    if r is None:
        raise HTTPException(503, "No se pudo guardar. Intenta de nuevo.")


def _s(v, n=300) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()[:n]


def _limpio(it: dict, ref: date) -> Optional[dict]:
    """Normaliza un caso leído en ML. Devuelve None si no sirve."""
    iid = _s(it.get("id"), 25)
    if not re.fullmatch(r"\d{8,20}", iid):
        return None
    tit, sub, ev = _s(it.get("titulo")), _s(it.get("sub")), _s(it.get("evento"))
    if not tit:
        return None
    img = re.sub(r"-[A-Z]\.(jpg|webp|png)$", r"-O.\1", _s(it.get("foto"), 200))
    if not re.fullmatch(r"https://http2\.mlstatic\.com/D_[\w.-]+", img):
        img = ""
    prods = []
    for p in (it.get("productos") or [])[:8]:
        if isinstance(p, dict) and p.get("nombre"):
            prods.append({k: _s(p.get(k), 260) for k in ("nombre", "variante", "sku", "precio", "unidades")})
    mco = re.sub(r"\D", "", _s(it.get("mco"), 20))
    dd = donde(it.get("direccion"))
    return {"id": iid, "titulo": tit, "sub": sub, "evento": ev, "foto": img,
            "productos": prods, "mco": mco, "donde": dd,
            "motivo": _s(it.get("motivo"), 160), "problema": _s(it.get("problema"), 260),
            "reputacion": _s(it.get("reputacion"), 60),
            "fecha_venta": _s(it.get("fecha_venta"), 30),
            "comprador": _s(it.get("comprador"), 60),
            "reclamo_num": _s(it.get("reclamo_num"), 20),
            "reclamo_fecha": _s(it.get("reclamo_fecha"), 40),
            "sit": situacion(tit, sub, ev, dd),
            "limite": limite(tit, ref), "llego": llego(tit, sub, ev, ref)}


def aplicar(d: dict, nuevos: list, ref: date, now: str) -> dict:
    """Mezcla lo leído en ML con lo guardado. La revisión del equipo no se toca."""
    items = d["items"]
    c = {"nuevas": 0, "cambios": 0, "iguales": 0, "descartadas": 0}
    for raw in nuevos:
        n = _limpio(raw, ref) if isinstance(raw, dict) else None
        if not n:
            c["descartadas"] += 1
            continue
        old = items.get(n["id"])
        if not old:
            n.update({"creado": now, "visto": now, "rev": None,
                      "hist": [{"f": now, "t": n["titulo"]}]})
            items[n["id"]] = n
            c["nuevas"] += 1
            continue
        cambio = old.get("titulo") != n["titulo"]
        for k, v in n.items():
            # Un dato vacío en esta lectura no borra uno bueno anterior.
            if v or k in ("limite", "sub", "evento", "problema"):
                old[k] = v
        old["visto"] = now
        if cambio:
            old["hist"] = ((old.get("hist") or []) + [{"f": now, "t": n["titulo"]}])[-25:]
            c["cambios"] += 1
        else:
            c["iguales"] += 1
    if len(items) > TOPE:
        # Solo se sueltan casos ya cerrados y sin revisión, del más viejo al más nuevo.
        viejos = sorted((i for i in items.values()
                         if i["sit"] in ("cerrado", "full_ok") and not i.get("rev") and not i.get("media")),
                        key=lambda i: i.get("creado") or "")
        for i in viejos[:len(items) - TOPE]:
            items.pop(i["id"], None)
    return c


def conteos(items) -> dict:
    hoy = _hoy().isoformat()
    c = {"total": 0, "revisar": 0, "vencen": 0, "llego": 0, "camino": 0, "comprador": 0,
         "full": 0, "reclamo": 0, "espera": 0, "revisadas": 0, "cerrado": 0, "otro": 0}
    man = (_hoy() + timedelta(days=1)).isoformat()
    for i in items:
        c["total"] += 1
        s, rev = i.get("sit"), bool(i.get("rev"))
        if rev:
            c["revisadas"] += 1
        # Cuenta aunque ya haya revisión en BOUN: falta responder en ML.
        if s == "revisar":
            c["revisar"] += 1
            if hoy <= (i.get("limite") or "9") <= man:
                c["vencen"] += 1
        elif s == "llego" and not rev:
            c["llego"] += 1
        elif s in ("full_retiro", "full_ok"):
            c["full"] += 1
        elif s in ("camino", "comprador", "reclamo", "espera", "cerrado", "otro"):
            c[s] += 1
    return c


def build_router(current_user, admin, heartbeat) -> APIRouter:
    r = APIRouter()

    @r.get("/api/devoluciones")
    def dv_get(user: dict = Depends(current_user)):
        d = _load()
        its = list(d["items"].values())
        return {"ok": True, "hoy": _hoy().isoformat(), "corrida": d.get("corrida"),
                "counts": conteos(its), "items": its, "opciones": _OPC}

    @r.get("/api/devoluciones/count")
    def dv_count(user: dict = Depends(current_user)):
        try:
            c = conteos(_load()["items"].values())
            return {"count": c["revisar"] + c["reclamo"]}
        except Exception:
            return {"count": 0}

    @r.post("/api/devoluciones/ticket")
    def dv_ticket(user: dict = Depends(admin)):
        """Pase corto (15 min) para que la lectura hecha en la página de ML
        llegue aquí sin exponer la sesión. Solo sirve para /report."""
        t0 = time.time()
        for k in [k for k, v in _TICKETS.items() if v < t0]:
            _TICKETS.pop(k, None)
        tk = secrets.token_urlsafe(18)
        _TICKETS[tk] = t0 + 15 * 60
        ids = [i["id"] for i in _load()["items"].values() if i.get("sit") in ABIERTAS]
        return {"ok": True, "ticket": tk, "abiertas": ids}

    @r.options("/api/devoluciones/report")
    def dv_report_pre():
        return Response(status_code=204, headers=_CORS)

    @r.post("/api/devoluciones/report")
    async def dv_report(request: Request, authorization: Optional[str] = Header(None)):
        def out(body, code=200):
            return JSONResponse(body, status_code=code, headers=_CORS)
        raw = await request.body()
        if len(raw) > 3_000_000:
            return out({"ok": False, "error": "demasiado grande"}, 413)
        try:
            data = json.loads(raw)
            nuevos = data.get("items")
            assert isinstance(nuevos, list)
        except Exception:
            return out({"ok": False, "error": "formato no válido"}, 400)
        ok = _TICKETS.get(str(data.get("ticket") or ""), 0) > time.time()
        if not ok:
            try:
                ok = current_user(authorization).get("role") == "admin"
            except Exception:
                ok = False
        if not ok:
            return out({"ok": False, "error": "no autorizado"}, 401)
        try:
            fallos = max(0, int(data.get("fallos") or 0))
        except (TypeError, ValueError):
            fallos = 0

        def trabajo():
            now = _now()
            with _LOCK:
                d = _load()
                c = aplicar(d, nuevos, _hoy(), now)
                if c["nuevas"] + c["cambios"] + c["iguales"] == 0:
                    raise HTTPException(400, "ningún caso válido")
                d["corrida"] = {"fecha": now, "leidas": len(nuevos), "fallos": fallos, **c}
                _save(d)
            return d, c
        try:
            d, c = await run_in_threadpool(trabajo)
        except HTTPException as e:
            return out({"ok": False, "error": e.detail}, e.status_code)
        k = conteos(d["items"].values())
        msg = ("%d por revisar (%d vencen hoy o mañana) · %d reclamo(s) abierto(s) · "
               "%d en camino · %d nueva(s) · %d con cambio de estado%s." % (
                   k["revisar"], k["vencen"], k["reclamo"], k["camino"], c["nuevas"],
                   c["cambios"], (" · %d sin leer" % fallos) if fallos else ""))
        await run_in_threadpool(lambda: heartbeat(TASK_ID, "warn" if fallos or k["otro"] else "ok", msg,
                  nombre="Devoluciones MercadoLibre", canal="mercadolibre", icon="box",
                  cad="Diario · 7:20 AM",
                  desc="Lee Posventa en MercadoLibre y actualiza la sección Devoluciones: "
                       "qué llegó, qué viene y cuánto plazo queda para revisar."))
        return out({"ok": True, **c, "counts": k, "msg": msg})

    @r.post("/api/devoluciones/revision")
    def dv_revision(data: dict, user: dict = Depends(current_user)):
        """Registra (o borra, con borrar=true) en qué estado llegó el producto."""
        iid = str(data.get("id") or "")
        rev = None
        if not data.get("borrar"):
            rev = {}
            for k, ops in _OPC.items():
                v = str(data.get(k) or "")
                if v and v not in ops:
                    raise HTTPException(400, "Opción no válida: %s" % v)
                rev[k] = v
            rev["nota"] = _s(data.get("nota"), 600)
            if not rev["estado"] and rev["tenemos"] not in ("No", "Buscando"):
                raise HTTPException(400, "Elige en qué estado llegó el producto.")
            rev.update({"por": user.get("username") or "", "fecha": _now()})
        with _LOCK:
            d = _load()
            it = d["items"].get(iid)
            if not it:
                raise HTTPException(404, "No encontré esa devolución.")
            it["rev"] = rev
            _save(d)
        return {"ok": True, "item": it, "counts": conteos(d["items"].values())}

    # ── Fotos y clips ────────────────────────────────────────────────────────
    def _busca(iid, mid=None):
        it = _load()["items"].get(iid)
        if not it:
            raise HTTPException(404, "No encontré esa devolución.")
        if mid is None:
            return it, None
        m = next((x for x in it.get("media") or [] if x["id"] == mid), None)
        if not m:
            raise HTTPException(404, "Ese archivo ya no existe.")
        return it, m

    def _nombre(it, m):
        n = [x["id"] for x in it.get("media") or []].index(m["id"]) + 1
        return "devolucion-%s-%d.%s" % (it["id"], n, m["ext"])

    @r.post("/api/devoluciones/{iid}/media")
    async def dv_media_add(iid: str, request: Request, user: dict = Depends(current_user)):
        """Recibe UN archivo (el cuerpo es el archivo). Foto o clip de video."""
        try:
            anunciado = int(request.headers.get("content-length") or 0)
        except ValueError:
            anunciado = 0
        if anunciado > media.MAX_VIDEO:
            raise HTTPException(413, "El video es muy pesado. Graba un clip más corto.")
        buf = bytearray()
        async for parte in request.stream():
            buf += parte
            if len(buf) > media.MAX_VIDEO:
                raise HTTPException(413, "El video es muy pesado. Graba un clip más corto.")
        blob = bytes(buf)
        tipo, mime, ext = media.tipo_real(blob)
        if not tipo:
            raise HTTPException(400, "Formato no compatible. Usa fotos JPG, PNG o WebP y videos MP4, MOV o WebM.")
        if tipo == "foto" and len(blob) > media.MAX_FOTO:
            raise HTTPException(413, "La foto es muy pesada (máximo 3 MB).")

        def cupo(it):
            n = sum(1 for m in it.get("media") or [] if m["tipo"] == tipo)
            if n >= (media.MAX_FOTOS if tipo == "foto" else media.MAX_VIDEOS):
                raise HTTPException(400, "Máximo %d fotos y %d videos por devolución."
                                    % (media.MAX_FOTOS, media.MAX_VIDEOS))

        def trabajo():
            d = _load()
            it = d["items"].get(iid)
            if not it:
                raise HTTPException(404, "No encontré esa devolución.")
            cupo(it)
            usado = sum(m["bytes"] for i in d["items"].values()
                        for m in i.get("media") or [] if m["en"] == "db")
            mid = secrets.token_hex(8)
            path = "%s/%s.%s" % (iid, mid, ext)
            try:
                en = media.guardar(path, blob, mime, usado)
            except media.MediaError as e:
                raise HTTPException(503, str(e))
            try:
                with _LOCK:
                    d = _load()
                    it = d["items"].get(iid)
                    if not it:
                        raise HTTPException(404, "No encontré esa devolución.")
                    cupo(it)
                    it.setdefault("media", []).append(
                        {"id": mid, "tipo": tipo, "mime": mime, "ext": ext, "bytes": len(blob),
                         "en": en, "path": path, "por": user.get("username") or "", "fecha": _now()})
                    _save(d)
            except Exception:
                media.borrar(path, en)       # no dejar archivos sueltos
                raise
            return it
        return {"ok": True, "item": await run_in_threadpool(trabajo)}

    @r.get("/api/devoluciones/{iid}/media/{mid}")
    def dv_media_get(iid: str, mid: str, user: dict = Depends(current_user)):
        it, m = _busca(iid, mid)
        blob = media.leer(m["path"], m["en"], m["bytes"])
        if blob is None:
            raise HTTPException(503, "No se pudo leer el archivo. Intenta de nuevo.")
        return Response(blob, media_type=m["mime"], headers={
            "Content-Disposition": 'inline; filename="%s"' % _nombre(it, m),
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"})

    @r.delete("/api/devoluciones/{iid}/media/{mid}")
    def dv_media_del(iid: str, mid: str, user: dict = Depends(current_user)):
        with _LOCK:
            d = _load()
            it = d["items"].get(iid) or {}
            m = next((x for x in it.get("media") or [] if x["id"] == mid), None)
            if not m:
                raise HTTPException(404, "Ese archivo ya no existe.")
            if not media.borrar(m["path"], m["en"]):
                raise HTTPException(503, "No se pudo borrar. Intenta de nuevo.")
            it["media"] = [x for x in it["media"] if x["id"] != mid]
            _save(d)
        return {"ok": True, "item": it}

    @r.get("/api/devoluciones/{iid}/zip")
    def dv_zip(iid: str, user: dict = Depends(current_user)):
        it, _ = _busca(iid)
        if not it.get("media"):
            raise HTTPException(404, "Esta devolución no tiene fotos ni videos.")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
            for m in it["media"]:
                blob = media.leer(m["path"], m["en"], m["bytes"])
                if blob is None:
                    raise HTTPException(503, "Un archivo no se pudo leer. Intenta de nuevo.")
                z.writestr(_nombre(it, m), blob)
        return Response(out.getvalue(), media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="devolucion-%s.zip"' % it["id"],
            "Cache-Control": "no-store"})

    return r
