"""What is about the whole account: Modo Férias (25), Recursos Premium (28), Buscar Personagens (101), Renomear Cidade (33),
and the screens read for the support of the platform (9004)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import amounts, b, line, many, num, place, why

AMBROSIA = "game/resources/icon_ambrosia.png"
DETAILS = "detalhes em Texto original"


# --- 25 ---------------------------------------------------------------------------------------------

@line(r"(Ativar|Desativar) modo ferias", icon="bi-umbrella")
def _vacation(m, c):
    return "Pedindo as férias da conta" if m[1] == "Ativar" else "Tirando a conta das férias"


@line(r"Login fresco confirmou conta fora do modo ferias", icon="bi-umbrella")
def _back(m, c):
    return {"text": b("A conta saiu das férias"), "note": "o jogo deixou entrar", "tone": "good"}


@line(r"A conta ja esta marcada como de ferias", icon="bi-umbrella")
def _already(m, c):
    return {"text": "A conta já está de férias", "note": "nada a fazer"}


@line(r"Solicitacao de modo ferias enviada", icon="bi-umbrella", level="debug")
def _asked(m, c):
    return {"text": "Pedido de férias enviado ao jogo", "note": "confere em seguida"}


@line(r"Modo ferias confirmado", icon="bi-umbrella")
def _on(m, c):
    return {"text": b("A conta está de férias"), "note": "o jogo já não deixa entrar", "tone": "good"}


@line(r"Ativacao nao confirmada: (.*)|Login fresco continuou funcionando", icon="bi-umbrella")
def _not_on(m, c):
    return {"text": "As férias não foram confirmadas", "note": why(m[1]) if m[1] else "o jogo ainda deixa entrar"}


@line(r"Conta continua em modo ferias", icon="bi-umbrella")
def _still(m, c):
    return {"text": "A conta continua de férias", "note": "o jogo ainda não deixa voltar"}


@line(r"Modo ferias falhou: (.*)", icon="bi-x-circle")
def _vacation_failed(m, c):
    return {"text": "As férias não mudaram", "note": why(m[1])}


# --- 28 ---------------------------------------------------------------------------------------------

@line(r"Item ativado: (.+?) \(id=\d+\) ?(?:\| (.*))?$", icon="bi-gem")
def _item(m, c):
    return {"text": format_html("Usou {}", b(m[1])), "note": m[2] or "", "tone": "good"}


@line(r"Item \d+(?: \((.+?)\))? nao (esta mais no inventario|e usavel direto)", icon="bi-gem")
def _no_item(m, c):
    return {"text": format_html("{} não está mais no inventário", b(m[1] or "O item")) if "mais" in m[2] else format_html("{} não pode ser usado direto", b(m[1] or "O item")), "note": "nada foi usado"}


@line(r"Nada foi tirado do envio|Sem recebimento definido|Pool liberado ficou zero|Sem espaco no armazem para receber", icon="bi-arrow-left-right")
def _no_trade(m, c):
    return {"text": {"N": "Falta escolher o que entregar", "S": "Falta escolher o que receber", "P": "A cidade não tem mais o que foi escolhido"}[m[0][0]] if "espaco" not in m[0] else "O armazém não tem lugar para receber", "note": "nada foi trocado"}


@line(r"Sem saldo para a troca: precisa (\d+) \((\w+)\), tem (\d+)", image=AMBROSIA)
def _no_balance(m, c):
    return {"text": format_html("Falta {} para a troca", "ambrosia" if "ambros" in m[2].lower() else "saldo"), "note": f"custa {num(m[1])}, tem {num(m[3])}"}


@line(r"Envio ajustado para 1:1 pelo espaco disponivel: total=(\d+)", icon="bi-arrow-left-right")
def _trade_trimmed(m, c):
    return {"text": format_html("A troca fica em {} recursos", b(num(m[1]))), "note": "é o que cabe no armazém"}


@line(r"Troca 1:1 na cidade (\d+) \(\d+\): enviou \[(.*?)\] recebeu \[(.*?)\] \(paga (\d+) (\S+)\)", icon="bi-arrow-left-right")
def _traded(m, c):
    def goods(text):
        return amounts(" ".join(f"{name}={amount}" for amount, name in re.findall(r"(\d+) (\w+)", text)))
    paid = f"pagou {num(m[4])}{' de ambrosia' if 'ambros' in m[5].lower() else ''}" if m[4] != "0" else "sem custo"
    return {"text": format_html("Trocou {} por {}", goods(m[2]), goods(m[3])), "note": f"em {place(c, m[1])} · {paid}", "tone": "good"}


@line(r"Snapshot da cidade \d+ atualizado apos a troca|Falha ao refletir a troca no snapshot", icon="bi-cloud-check", level="debug")
def _trade_shown(m, c):
    return "Estoque atualizado no IkaHub" if m[0][0] == "S" else {"text": "O estoque mostrado no IkaHub não foi atualizado", "note": "a próxima leitura corrige"}


@line(r"Falha na acao premium: (.*)", icon="bi-x-circle")
def _premium_failed(m, c):
    return {"text": "O jogo não fez a troca nem usou o item", "note": why(m[1])}


# --- 101 --------------------------------------------------------------------------------------------

@line(r"Iniciando descoberta de personagens|Buscando lista de personagens", icon="bi-person-lines-fill", level="debug")
def _looking(m, c):
    return "Lendo os personagens deste login"


@line(r"Autenticando no lobby", icon="bi-person-check", level="debug")
def _lobby(m, c):
    return "Entrando na conta do jogo"


@line(r"Autentica[çc][ãa]o no lobby bem-sucedida(?: \((.+)\))?", icon="bi-person-check")
def _lobby_ok(m, c):
    return {"text": "Entrou na conta do jogo", "note": m[1] or ""}


@line(r"Token do lobby recusado", icon="bi-person-check", calm=True)
def _token(m, c):
    return {"text": "O acesso guardado tinha vencido", "note": "entrou com e-mail e senha"}


@line(r"Encontrados (\d+) personagens", icon="bi-people")
def _found(m, c):
    return {"text": b(many(m[1], "personagem encontrado", "personagens encontrados")), "tone": "good"}


@line(r"\s*\[\d+\] (s(\d+)-(\w+)) — lobby_account_id=\d+(?: — (.+))?", icon="bi-person")
def _character(m, c):
    return {"text": "Personagens deste login", "columns": ("Personagem", "Mundo"), "part": ("characters", m.string.strip(), {"Personagem": m[4] or "sem nome", "Mundo": f"{m[2]} {m[3].upper()}"})}


@line(r"DISCOVER_RESULT:", icon="bi-braces", level="debug")
def _result(m, c):
    return {"text": "Lista entregue ao IkaHub", "note": DETAILS}


@line(r"Falha (?:na autentica[çc][ãa]o do lobby|ao buscar personagens): (.*)", icon="bi-x-circle")
def _not_found(m, c):
    return {"text": "Os personagens não foram lidos", "note": why(m[1])}


@line(r"Erro inesperado: (.*)", icon="bi-x-circle")
def _broke(m, c):
    return {"text": "Parou no meio", "note": why(m[1])}


# --- 33 ---------------------------------------------------------------------------------------------

@line(r"Cidade \d+ renomeada para '(.+)'", icon="bi-pencil")
def _renamed(m, c):
    return {"text": format_html("A cidade agora se chama {}", b(m[1])), "tone": "good"}


@line(r"Falha ao refletir nome no snapshot", icon="bi-cloud-slash")
def _name_not_shown(m, c):
    return {"text": "O nome mostrado no IkaHub não mudou", "note": "a próxima leitura corrige"}


@line(r"Falha ao renomear: (.*)", icon="bi-x-circle")
def _not_renamed(m, c):
    return {"text": "O nome da cidade não mudou", "note": why(m[1])}


# --- 9004 -------------------------------------------------------------------------------------------

@line(r"Cidade base: (\d+)", icon="bi-geo-alt", level="debug")
def _base(m, c):
    return format_html("Lendo a partir de {}", b(place(c, m[1])))


@line(r"Capturado (\S+) \((\d+) chars\)", icon="bi-file-earmark-text")
def _captured(m, c):
    return {"text": "Telas do jogo guardadas", "columns": ("Tela", "Tamanho"), "part": ("screens", m[1], {"Tela": m[1], "Tamanho": f"{num(round(int(m[2]) / 1000))} mil letras" if int(m[2]) >= 1000 else f"{m[2]} letras"})}


@line(r"Dump completo: \[(.*)\]", icon="bi-check-all")
def _all_captured(m, c):
    return {"text": many(len(re.findall(r"'", m[1])) // 2, "tela guardada", "telas guardadas"), "tone": "good"}


@line(r"Captura (\S+) falhou: (.*)", icon="bi-file-earmark-x")
def _not_captured(m, c):
    return {"text": format_html("A tela {} não foi guardada", b(m[1])), "note": why(m[2])}


@line(r"Nenhuma captura configurada", icon="bi-gear")
def _nothing(m, c):
    return {"text": "Falta dizer qual tela guardar", "note": "nada foi feito"}


@line(r"(?:Asset |home CSS links|CSS |townHall aberto|rename resp salvo|revertido para|RAW requestBonus|Cinema state|Claim |Apos claim bonus|Nenhuma recompensa available)", icon="bi-braces", level="debug")
def _support(m, c):
    return {"text": "Detalhe da leitura", "note": DETAILS}
