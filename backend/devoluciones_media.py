"""Fotos y clips de cada devolución (evidencia de cómo llegó el producto).

Se guardan en Supabase Storage (bucket privado `devoluciones`), que tiene cupo
aparte de la base de datos. Si la llave no permite usar Storage, se guardan por
trozos en app_settings con un tope total bajo: la base también lleva el stock y
no puede llenarse por culpa de los videos.
"""
import base64
import re
import threading
import time
from urllib.parse import quote

import requests

import database as db
from config import SUPABASE_KEY, SUPABASE_URL

BUCKET = "devoluciones"
MAX_FOTO = 3 * 1024 * 1024
MAX_VIDEO = 12 * 1024 * 1024
MAX_FOTOS, MAX_VIDEOS = 8, 2          # por devolución
TOPE_DB = 100 * 1024 * 1024           # solo cuando no hay Storage
_TROZO = 600_000                      # base64 por fila
_URL = "%s/storage/v1" % SUPABASE_URL
_AUTH = {"apikey": SUPABASE_KEY, "Authorization": "Bearer " + SUPABASE_KEY}
_ST = {"ok": None, "ts": 0.0, "err": ""}
_L = threading.Lock()


class MediaError(Exception):
    pass


def tipo_real(b: bytes):
    """Tipo según el contenido, no según lo que diga el navegador."""
    if b[:3] == b"\xff\xd8\xff":
        return "foto", "image/jpeg", "jpg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "foto", "image/png", "png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "foto", "image/webp", "webp"
    if b[4:8] == b"ftyp" and b[8:12] not in (b"heic", b"heix", b"mif1", b"avif", b"msf1"):
        return "video", ("video/quicktime" if b[8:12] == b"qt  " else "video/mp4"), \
            ("mov" if b[8:12] == b"qt  " else "mp4")
    if b[:4] == b"\x1aE\xdf\xa3":
        return "video", "video/webm", "webm"
    return None, None, None


def storage_ok() -> bool:
    """¿Se puede usar Storage? Crea el bucket privado la primera vez."""
    with _L:
        if _ST["ok"] or (_ST["ok"] is False and time.time() - _ST["ts"] < 600):
            return bool(_ST["ok"])
        ok, err = False, ""
        try:
            r = requests.get("%s/bucket/%s" % (_URL, BUCKET), headers=_AUTH, timeout=10)
            if r.status_code != 200:
                r = requests.post("%s/bucket" % _URL, headers=_AUTH, timeout=10,
                                  json={"id": BUCKET, "name": BUCKET, "public": False})
            ok = r.status_code in (200, 201)
            err = "" if ok else "%s %s" % (r.status_code, r.text[:120])
        except Exception as e:
            err = type(e).__name__
        _ST.update(ok=ok, ts=time.time(), err=err)
        return ok


def _fila(path, n=None):
    return "devol_media::%s%s" % (path, "" if n is None else "::%03d" % n)


def guardar(path: str, blob: bytes, mime: str, usado_db: int) -> str:
    """Guarda y devuelve dónde quedó: 'st' (Storage) o 'db'."""
    if storage_ok():
        try:
            r = requests.post("%s/object/%s/%s" % (_URL, BUCKET, quote(path)), data=blob, timeout=60,
                              headers={**_AUTH, "Content-Type": mime, "x-upsert": "true"})
            if r.status_code in (200, 201):
                return "st"
        except Exception:
            pass
        raise MediaError("No se pudo guardar el archivo. Intenta de nuevo.")
    if usado_db + len(blob) > TOPE_DB:
        raise MediaError("Se llenó el espacio para fotos y videos. Borra los de devoluciones ya resueltas.")
    b = base64.b64encode(blob).decode()
    trozos = [b[i:i + _TROZO] for i in range(0, len(b), _TROZO)]
    for i, t in enumerate(trozos):
        if db._sb_post("app_settings", {"key": _fila(path, i), "value": t}, upsert=True) is None:
            borrar(path, "db")
            raise MediaError("No se pudo guardar el archivo. Intenta de nuevo.")
    return "db"


def leer(path: str, donde: str, size: int):
    if donde == "st":
        try:
            r = requests.get("%s/object/authenticated/%s/%s" % (_URL, BUCKET, quote(path)),
                             headers=_AUTH, timeout=60)
            blob = r.content if r.status_code == 200 else None
        except Exception:
            blob = None
    else:
        rows = db._sb_get("app_settings?key=like.%s&select=key,value&order=key.asc"
                          % quote(_fila(path) + "::*", safe="*"))
        try:
            blob = base64.b64decode("".join(r["value"] for r in rows)) if rows else None
        except Exception:
            blob = None
    # Un archivo incompleto se trata como fallo, no se entrega a medias.
    return blob if blob and len(blob) == size else None


def borrar(path: str, donde: str) -> bool:
    if donde == "st":
        try:
            r = requests.delete("%s/object/%s/%s" % (_URL, BUCKET, quote(path)), headers=_AUTH, timeout=20)
            return r.status_code in (200, 204, 404) or "not_found" in r.text.lower()
        except Exception:
            return False
    return db._sb_delete("app_settings", "key=like.%s" % quote(_fila(path) + "::*", safe="*"))
