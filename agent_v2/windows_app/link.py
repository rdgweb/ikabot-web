"""The link to a node: the code copied from the hub, kept encrypted by Windows for this user (DPAPI)."""
from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import uuid
from ctypes import wintypes
from urllib.parse import urlsplit

from . import place

PREFIX = "IKA1-"
LOCAL = ("localhost", "127.0.0.1", "::1")


class LinkError(ValueError):
    pass


def parse(code: str) -> dict:
    text = "".join(str(code or "").split())
    if not text.startswith(PREFIX):
        raise LinkError("Código inválido. Copie o código inteiro na página do nó.")
    body = text[len(PREFIX):]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        link = {"hub": str(data["h"]).rstrip("/"), "node": str(uuid.UUID(data["n"])), "key": str(data["k"]), "name": str(data.get("a") or "")[:60]}
    except (binascii.Error, ValueError, KeyError, TypeError, AttributeError):
        raise LinkError("Código incompleto. Copie o código inteiro na página do nó.") from None
    address = urlsplit(link["hub"])
    if not link["key"] or not address.hostname or not (address.scheme == "https" or (address.scheme == "http" and address.hostname in LOCAL)):
        raise LinkError("O endereço do hub precisa ser HTTPS.")
    return link


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(function: str, raw: bytes) -> bytes:
    crypt32, kernel32 = ctypes.WinDLL("crypt32", use_last_error=True), ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buffer = ctypes.create_string_buffer(raw, len(raw))
    source, target = _Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), _Blob()
    if not getattr(crypt32, function)(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target)):   # 0x1: no dialogs
        raise LinkError("O Windows não conseguiu proteger ou abrir a chave deste agente.")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(target.data)


def save(agent: place.Agent, link: dict) -> None:
    agent.home.mkdir(parents=True, exist_ok=True)
    draft = agent.link.with_suffix(".tmp")
    draft.write_bytes(_dpapi("CryptProtectData", json.dumps(link).encode()))
    os.replace(draft, agent.link)


def load(agent: place.Agent) -> dict:
    try:
        return json.loads(_dpapi("CryptUnprotectData", agent.link.read_bytes()))
    except FileNotFoundError:
        raise LinkError("Este computador ainda não está ligado a um nó.") from None
