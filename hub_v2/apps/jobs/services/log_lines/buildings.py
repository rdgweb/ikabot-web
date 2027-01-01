"""Sincronizar Edifícios (1001)."""

from __future__ import annotations

from .engine import line

HALL = "game/buildings/townhall.png"
COLUMNS = ("Cidade", "Prédios que pode erguer", "Terrenos trancados")


@line(r"(.+?): espaço (\d+) sem opções de construção", image=HALL)
def _locked(m, c):
    return {"text": "O que cada cidade pode construir", "columns": COLUMNS, "part": ("sites", m[1], {"Terrenos trancados": f"terreno {m[2]}, falta pesquisa"})}


@line(r"Edificios sincronizados: (.+?) \| (\d+) opcoes", image=HALL, level="info")
def _read(m, c):
    return {"text": "O que cada cidade pode construir", "columns": COLUMNS, "part": ("sites", m[1], {"Prédios que pode erguer": m[2]})}


@line(r"Snapshot (?:ausente|antigo|sem cidades)", icon="bi-clock-history", calm=True)
def _old(m, c):
    return {"text": "A última leitura da conta está velha", "note": "pediu uma nova"}


@line(r"Sync de edificios falhou", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "Os prédios não foram lidos"}
