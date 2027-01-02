"""Roubar Cidade (1008)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, pairs, resources, time, units, why

SWORDS, SHIP, FLEET = "bi-shield-fill", "game/units/barco_mercante.png", "bi-water"


def raid(pattern, **base):
    return line(r"\[Raid\] (?:" + pattern + ")", **base)


def troops(text, *, ships=False):
    return units(re.findall(r"'?(\d+)'?: (\d+)", text), ships=ships)


def minutes(number, seconds=0) -> str:
    return time(int(number) * 60 + int(seconds or 0))


def _wall(level, source) -> str:
    return " · ".join(filter(None, (f"muralha {level}" if level else "", (source or "").strip("()"))))


# --- before leaving -------------------------------------------------------------------------------

@raid(r"Guarnição (?:(vazia|com tropas), espionada em (\S+?)|do alvo desconhecida \(sem espionagem\))(?:, muralha (\d+) (\(.+?\)))?\. Origem (\d+), composição validada: (\{.*\})", icon="bi-check2-square")
def _ready(m, c):
    seen = f"alvo {'sem tropas' if m[1] == 'vazia' else m[1]}, espionado em {m[2]}" if m[1] else "alvo sem espionagem"
    return {"text": format_html("Tropas escolhidas {}", troops(m[6])), "note": " · ".join(filter(None, (seen, _wall(m[3], m[4]))))}


@raid(r"Guarnição (?:(vazia|com tropas), espionada em (\S+?)|do alvo desconhecida.*?)(?:, muralha.*?)?\. Usando lote mínimo \(siege\+frente\): (\{.*?\})", icon="bi-exclamation-triangle")
def _small_lot(m, c):
    return {"text": format_html("Vai com o mínimo: {}", troops(m[3])), "note": f"alvo espionado em {m[2]}" if m[1] else "alvo sem espionagem"}


@raid(r"Origem alternativa: (.+?) em vez de (.+)\.", icon="bi-arrow-left-right")
def _origin(m, c):
    return {"text": format_html("Sai de {}", b(m[1])), "note": f"em vez de {m[2]}"}


@raid(r"Origem: (.+?) tropas=(\d+) mercantes=(\d+)", icon="bi-geo-alt")
def _from(m, c):
    return {"text": format_html("Sai de {}", b(m[1])), "note": f"{many(m[2], 'soldado', 'soldados')} · {many(m[3], 'barco mercante', 'barcos mercantes')}"}


@raid(r"Faltam em (.+?): (.+)\.$", icon="bi-person-dash", calm=True)
def _missing(m, c):
    return {"text": format_html("Faltam tropas em {}", b(m[1])), "note": m[2]}


@raid(r"Aguardando tropas\. Nova verificação em 5 minutos", icon="bi-hourglass-split")
def _wait_troops(m, c):
    return {"text": "Espera as tropas ficarem prontas", "note": "confere em 5min"}


@raid(r"Efetivo insuficiente", icon="bi-person-dash")
def _too_few(m, c):
    return {"text": "Faltam tropas para outra viagem", "note": "os roubos terminam aqui"}


@raid(r"Sem (?:cidade/tropas disponíveis|tropas para enviar)", icon="bi-person-dash")
def _no_troops(m, c):
    return "Nenhuma tropa para enviar"


@raid(r"Simulação sem força viável em", icon="bi-shield-x")
def _no_win(m, c):
    return {"text": "As tropas não ganhariam esta batalha"}


@raid(r"Viagem \d+: força mínima \(cidade já limpa\): (\{.*\})", icon="bi-check2-square")
def _minimum(m, c):
    return {"text": format_html("Vai com o mínimo: {}", troops(m[1])), "note": "a cidade já está sem defesa"}


@raid(r"(?:Usando recomendação do callback|Recomendação hub): (\{.*?\})(?: \((vitória|RISCO)\) rounds=(\S+) sobrevive=(\S+)%)?", icon="bi-check2-square")
def _advice(m, c):
    note = f"{'deve ganhar' if m[2] == 'vitória' else 'pode perder'} em {many(m[3], 'rodada', 'rodadas')} · sobram {m[4]}% das tropas" if m[2] and m[3].isdigit() else ""
    return {"text": format_html("Tropas escolhidas {}", troops(m[1])), "note": note}


@line(r"\[Raid\]\[Sim\] winner=(\w+) rounds=(\S+) survive=(\S+)%", icon="bi-calculator", level="debug")
def _simulated(m, c):
    return {"text": "Batalha simulada", "note": f"{'ganha' if m[1] == 'attacker' else 'não ganha'} em {m[2]} rodadas · sobram {m[3]}% das tropas"}


@line(r"\[Raid\]\[Sim\] R(\d+): A P=(\S+) F=(\S+) D P=(\S+) F=(\S+) wall=(\S+)", icon="bi-calculator", level="debug")
def _round(m, c):
    return {"text": "Rodadas da simulação", "columns": ("Rodada", "Ataque", "Flancos", "Defesa", "Flancos dela", "Muralha"),
            "part": ("rounds", m[1], {"Ataque": num(m[2]), "Flancos": num(m[3]), "Defesa": num(m[4]), "Flancos dela": num(m[5]), "Muralha": num(m[6])})}


# --- merchant ships -------------------------------------------------------------------------------

@raid(r"Carga anterior cheia \(([\d,]+)\)\. Cota integral de (\d+) mercantes", image=SHIP, level="debug")
def _share(m, c):
    return {"text": f"Pode usar até {many(m[2], 'barco mercante', 'barcos mercantes')}", "note": f"o último saque veio cheio, {num(m[1])}"}


@raid(r"Limite manual de (\d+) mercantes\. Cota disponível de (\d+)", image=SHIP, level="debug")
def _limit(m, c):
    return {"text": f"Pode usar até {many(m[2], 'barco mercante', 'barcos mercantes')}", "note": f"o job pede no máximo {m[1]}"}


@raid(r"Tela do jogo: (\d+) livres, (\d+) protegidos, (\d+) utilizáveis\. Reserva \d+, cota \d+, mínimo (\d+) \(\d+%\)\. (?:Envio de (\d+)|Aguardando)", image=SHIP)
def _ships(m, c):
    notes = [f"{m[1]} livres", f"{m[2]} guardados" if m[2] != "0" else "", f"sai com {m[4]} ou mais"]
    if m[5]:
        return {"text": format_html("Vão {}", b(many(m[5], "barco mercante", "barcos mercantes"))), "note": " · ".join(filter(None, notes))}
    return {"text": format_html("Só {} para usar", b(many(m[3], "barco mercante", "barcos mercantes"))), "note": " · ".join(filter(None, notes))}


@raid(r"Mercantes: (\d+) da cota de (\d+) \(saque esperado ([\d,]+)\)", image=SHIP)
def _needed(m, c):
    return {"text": format_html("Vão {}", b(many(m[1], "barco mercante", "barcos mercantes"))), "note": f"podia usar {m[2]} · espera trazer {num(m[3])}"}


@raid(r"Mercantes (?:globais disponíveis|live \(header\)): (\d+)", image=SHIP, level="debug")
def _free(m, c):
    return many(m[1], "barco mercante livre", "barcos mercantes livres")


@raid(r"Aguardando mercantes suficientes", image=SHIP)
def _wait_ships(m, c):
    return {"text": "Espera mais barcos mercantes para sair"}


@raid(r"Cota de (\d+) mercantes insuficiente", image=SHIP)
def _few_ships(m, c):
    return {"text": f"{many(m[1], 'barco mercante não leva', 'barcos mercantes não levam')} as tropas", "note": "espera mais barcos"}


@raid(r"Nova leitura com (\d+) mercantes livres", image=SHIP, calm=True)
def _came_back(m, c):
    return {"text": format_html("{}", b(many(m[1], "barco mercante livre", "barcos mercantes livres"))), "note": "voltou a conferir antes da hora"}


@raid(r"(?:Não foi possível confirmar os mercantes|Cota de mercantes indisponível|Falha ao buscar mercantes)", image=SHIP)
def _ships_unread(m, c):
    return {"text": "Os barcos livres não foram lidos", "note": "confere de novo depois"}


@raid(r"Armazém sem espaço para o próximo saque \((.+?)\)\. Nova checagem em (\d+)min", image="game/buildings/warehouse.png")
def _storage(m, c):
    return {"text": "Armazém sem espaço para o próximo saque", "note": f"{re.sub(r'[0-9][0-9,]*', lambda n: num(n[0].rstrip(',')) + (',' if n[0].endswith(',') else ''), m[1]).replace('/', ' de ')} · confere em {minutes(m[2])}"}


@raid(r"Armazém ainda cheio", image="game/buildings/warehouse.png")
def _overflow(m, c):
    return {"text": "O armazém continua cheio, o roubo segue", "note": "o que não couber se perde"}


@raid(r"Armazém com espaço de novo", image="game/buildings/warehouse.png")
def _room(m, c):
    return "O armazém tem espaço de novo"


# --- leaving --------------------------------------------------------------------------------------

@raid(r"Viagem (\d+)/(\d+) \| alvo=(\d+) \| tropas=(\{.*?\}) \| transportadores=(\d+) × \d+ \(([\d,]+) cap\)", image="game/units/hoplita.png")
def _sent(m, c):
    return {"text": format_html("Ataque {} de {} saiu {}", b(m[1]), m[2], troops(m[4])), "note": f"{many(m[5], 'barco mercante', 'barcos mercantes')}, cabem {num(m[6])}", "tone": "good"}


@raid(r"Tempo de viagem das tropas: (\d+)min (\d+)s", icon="bi-clock")
def _travel(m, c):
    return f"Chega em {minutes(m[1], m[2])}"


@raid(r"Exército enviado\. Verificando batalha em (\d+)min (\d+)s", icon="bi-clock", level="debug")
def _check(m, c):
    return f"Confere a batalha em {minutes(m[1], m[2])}"


@raid(r"Mesma ilha", icon="bi-geo-alt")
def _same_island(m, c):
    return {"text": "O alvo fica na mesma ilha", "note": "vai por terra, sem bloquear o porto"}


@raid(r"Limite (\d+) viagens atingido", icon="bi-check-all")
def _max_trips(m, c):
    return {"text": format_html("Fez os {} ataques pedidos", b(m[1])), "note": "termina aqui"}


# --- fleet ----------------------------------------------------------------------------------------

@raid(r"⚓ Blockade enviado: (\{.*?\})\. Verificando porto em (\d+)min", icon=FLEET)
def _blockade(m, c):
    return {"text": format_html("Frota saiu para o porto {}", troops(m[1], ships=True)), "note": f"confere em {minutes(m[2])}", "tone": "good"}


@raid(r"Frota em (\d+) min, tropas em (\d+) min\. Revalidar saída em (\d+) min", icon=FLEET)
def _order(m, c):
    return {"text": f"A frota chega em {minutes(m[1])}, as tropas em {minutes(m[2])}", "note": f"as tropas saem em {minutes(m[3])}, para chegar depois dela"}


@raid(r"Chegada real da frota: (\d+)min (\d+)s \(o formulário dizia (\d+)min\)|ETA frota \(do form\): (\d+)min (\d+)s", icon=FLEET, level="debug")
def _fleet_time(m, c):
    if m[4]:
        return f"A frota leva {minutes(m[4], m[5])}"
    return {"text": f"A frota chega em {minutes(m[1], m[2])}", "note": f"a tela do jogo dizia {minutes(m[3])}"}


@raid(r"(?:Chegada dentro da dispersão confirmada|Dispersão confirmada|Baixas confirmam a destruição)", icon=FLEET)
def _port_open(m, c):
    return {"text": "A frota do alvo está fora do caminho", "note": "as tropas chegam com o porto livre", "tone": "good"}


@raid(r"Envio antecipado\. Frota a caminho", icon=FLEET)
def _early(m, c):
    return {"text": "As tropas saem antes de a frota chegar", "note": "a batalha no mar ainda não foi confirmada"}


@raid(r"Derrota naval", icon=FLEET)
def _sea_lost(m, c):
    return {"text": "A batalha no mar foi perdida", "note": "não manda mais ataques"}


@raid(r"Chamando frota de volta|✓ Frota chamada de volta", icon=FLEET)
def _recall(m, c):
    return "Frota voltando para casa"


@raid(r"(?:Falha|Erro) ao chamar frota", icon=FLEET)
def _not_recalled(m, c):
    return {"text": "A frota não voltou", "note": "precisa ser chamada de volta no jogo"}


@raid(r"(.+?) Saque interrompido para revisão", icon="bi-exclamation-octagon")
def _review(m, c):
    return {"text": "O roubo parou", "note": m[1].rstrip(".")}


@raid(r"(.+?) Nova leitura em (\d+)s\.$", icon="bi-hourglass-split")
def _naval_wait(m, c):
    return {"text": m[1].rstrip("."), "note": f"confere em {time(m[2])}"}


# --- battle ---------------------------------------------------------------------------------------

@raid(r"check_battle: batalha_ativa=(\w+)", icon=SWORDS, level="debug")
def _battle_check(m, c):
    return "A batalha ainda acontece" if m[1] == "True" else "A batalha já terminou"


@raid(r"Batalha em andamento", icon=SWORDS)
def _fighting(m, c):
    return {"text": "A batalha continua", "note": "confere em 15min"}


@raid(r"Relatório detalhado: (\d+) round\(s\) perdas_atacante=(\{.*?\}|None) perdas_defensor=(\{.*?\}|None)", icon=SWORDS)
def _losses(m, c):
    lost, killed = troops(m[2]), troops(m[3])
    return {"text": format_html("Você perdeu {} · o alvo perdeu {}", lost or "nada", killed or "nada"), "note": many(m[1], "rodada", "rodadas")}


@raid(r"Relatório parcial atualizado durante a batalha", icon=SWORDS, level="debug")
def _partial(m, c):
    return "Relatório da batalha atualizado"


@raid(r"Relatório de combate \d+ salvo", icon="bi-file-text", level="debug")
def _saved(m, c):
    return "Relatório guardado em Combates"


@raid(r"Baixas a repor após descontar o Manter: (\{.*?\})", icon="bi-person-plus")
def _replace(m, c):
    return {"text": format_html("Vai treinar de novo {}", troops(m[1])), "note": "para repor as perdas"}


@raid(r"Vitória! combatId=\d+ rounds=\S+ saque=(\{.*?\}|None) total=([\d,]+)", image="game/units/hoplita.png")
def _won(m, c):
    loot = resources(pairs(m[1]))
    return {"text": format_html("Ganhou e trouxe {}", loot or b(num(m[2]))), "note": f"{num(m[2])} no total" if loot else "", "tone": "good"}


@raid(r"Derrota no combate (\d+)", icon="bi-shield-x")
def _lost(m, c):
    return {"text": b("Perdeu a batalha"), "note": "as tropas não voltam · os roubos terminam aqui"}


@raid(r"Carga ([\d,]+)/([\d,]+)\. (Cheia|Parcial)", image=SHIP)
def _load(m, c):
    full = m[3] == "Cheia"
    return {"text": "Os barcos voltam cheios" if full else "Os barcos voltam com espaço sobrando", "note": f"cabem {num(m[2])}" if full else f"{num(m[1])} de {num(m[2])} · termina depois da volta"}


@raid(r"Loot do advisor", icon="bi-box-seam", level="debug")
def _advisor(m, c):
    return {"text": format_html("Saque lido nos movimentos {}", resources(pairs(m[0])))}


@raid(r"Aguardando (?:relatório novo desta viagem|o relatório da batalha)", icon="bi-hourglass-split")
def _wait_report(m, c):
    return "Espera o relatório da batalha"


@raid(r"Relatório de outra viagem", icon="bi-file-text", calm=True)
def _other_report(m, c):
    return {"text": "O relatório achado é de outro ataque", "note": "nada foi reposto"}


@raid(r"Sem relatório recente", icon="bi-file-text")
def _no_report(m, c):
    return {"text": "O relatório da batalha não apareceu", "note": "parou sem mandar outro ataque"}


@raid(r"Baldeação do saque: ([\d,]+) para (\d+) cidade", image=SHIP)
def _spread(m, c):
    return {"text": format_html("Saque indo para {}: {}", b(many(m[2], "outra cidade", "outras cidades")), b(num(m[1]))), "note": "abre espaço para o próximo", "tone": "good"}


@raid(r"Baldeação para (.+?) não criada", image=SHIP)
def _not_spread(m, c):
    return {"text": format_html("O envio do saque para {} não saiu", b(m[1])), "note": "o saque fica onde está"}


# --- the way back ---------------------------------------------------------------------------------

@raid(r"(Carregando o saque|Navegando de volta)\. Conferir movimentos em (\d+)s", image=SHIP)
def _back(m, c):
    return {"text": "Os barcos estão carregando o saque" if m[1][0] == "C" else "Os barcos estão voltando", "note": f"confere em {time(m[2])}"}


@raid(r"Movimentos confirmam saque .*?em (\d+)min (\d+)s", image=SHIP)
def _confirmed(m, c):
    return {"text": "Os barcos estão voltando com o saque", "note": f"próximo ataque em {minutes(m[1], m[2])}"}


@raid(r"Movimento de retorno não encontrado", image=SHIP)
def _home(m, c):
    return {"text": "Os barcos já chegaram", "note": "tenta outro ataque em 1min"}


@raid(r"(?:Conferindo Poseidon|Poseidon guardado|Ida do saque não confirmada|Poseidon desativado)", icon="bi-lightning-charge", level="debug")
def _poseidon(m, c):
    return {"text": "Poseidon fica para a volta" if "guardado" in m[0] else "Poseidon não foi usado" if "Conferindo" not in m[0] else "Vendo se dá para usar Poseidon na volta"}


@raid(r"Poseidon regenerando\. Conferir a volta em (\d+)s", icon="bi-lightning-charge")
def _regenerating(m, c):
    return {"text": "Poseidon ainda está recarregando", "note": f"confere a volta em {time(m[1])}"}


@raid(r"Templo de Poseidon: (ativado para a volta|ativação solicitada para a volta|ativado antes do ataque)", icon="bi-lightning-charge")
def _temple(m, c):
    if "solicitada" in m[1]:
        return {"text": "Pediu Poseidon para a volta do saque", "level": "debug"}
    return {"text": format_html("{} ativado {}", b("Poseidon"), "para a volta do saque" if "volta" in m[1] else "antes do ataque"), "tone": "good"}


@raid(r"Poseidon:? ([^:]+?)\.$", icon="bi-lightning-charge", level="debug")
def _poseidon_kept(m, c):
    return format_html("Poseidon {}", m[1])


# --- the target -----------------------------------------------------------------------------------

@raid(r"(A cidade não existe mais na ilha|A cidade mudou de dono|O jogador está de férias)\. Saque encerrado", icon="bi-geo-alt")
def _gone(m, c):
    return {"text": b({"A cidade n": "A cidade não existe mais", "A cidade m": "A cidade mudou de dono"}.get(m[1][:10], "O jogador está de férias")), "note": "os roubos terminam aqui"}


@raid(r"O jogo (?:não encontrou a cidade-alvo \((\d+)/(\d+)\)|continua sem encontrar)", icon="bi-geo-alt")
def _not_found(m, c):
    return {"text": "O jogo não achou a cidade do alvo", "note": f"tentativa {m[1]} de {m[2]} · tenta em 5min" if m[1] else "os roubos terminam aqui"}


@raid(r"O jogo recusou o envio (?:\((\d+)/(\d+)\)|(\d+) vezes): (.+?)\. (?:Nova|Saque)", icon="bi-x-circle")
def _refused(m, c):
    return {"text": "O jogo recusou o ataque", "note": f"{m[4]} · " + (f"tentativa {m[1]} de {m[2]}, tenta em 5min" if m[1] else "os roubos terminam aqui")}


@raid(r"(.+?)\. Nova tentativa em 15 min", icon="bi-hourglass-split")
def _retry(m, c):
    return {"text": m[1], "note": "tenta de novo em 15min"}


@raid(r"Espionagem posterior ao saque indica saldo zerado", icon="bi-check-all")
def _empty(m, c):
    return {"text": "O alvo ficou sem recursos", "note": "os roubos terminam aqui"}


@raid(r"Nova espionagem de recursos após o saque", icon="bi-search")
def _spied(m, c):
    return {"text": "O alvo foi espionado de novo", "note": "refaz a conta do que sobrou"}


@raid(r"Restam cerca de ([\d,]+) no alvo, mínimo ([\d,]+)\. Encerrando após (\d+)", icon="bi-check-all")
def _left(m, c):
    return {"text": format_html("Sobrou pouco no alvo: {}", b(num(m[1]))), "note": f"o mínimo pedido é {num(m[2])} · termina com {many(m[3], 'ataque', 'ataques')}"}


@raid(r"Revalidando a próxima cidade da fila", icon="bi-arrow-right")
def _next_target(m, c):
    return "Passa para a próxima cidade da fila"


@raid(r"(?:Leitura incompleta|Mais de um saque na mesma rota|Sem confirmação do retorno|Sem confirmação da origem|Não foi possível (?:atualizar Movimentos|conferir a ilha)|Falha ao (?:buscar advisor|conferir Poseidon|spawnar|verificar (?:reposição|recursos))|Sem (?:leitura naval|referência))", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "O jogo não mostrou tudo agora", "note": "confere de novo na próxima leitura"}


@raid(r"Falha de sessão", icon="bi-person-lock")
def _session(m, c):
    return {"text": "Não conseguiu entrar no jogo"}


# --- what seldom happens --------------------------------------------------------------------------

@line(r"target_city_id e island_id são obrigatórios", icon="bi-gear")
def _no_target(m, c):
    return {"text": "Falta escolher o alvo", "note": "nada foi enviado"}


@raid(r"(.+?)\. Origem (\d+), composição validada: (\{.*\})", icon="bi-shield-check")
def _composed(m, c):
    return {"text": format_html("Tropas escolhidas {}", troops(m[3])), "note": " · ".join(filter(None, (f"saem de {c.city(m[2])}" if c.city(m[2]) else "", m[1])))}


@raid(r"(.+?)\. Usando lote mínimo \(siege\+frente\): (\{.*?\})", icon="bi-shield")
def _minimum_known(m, c):
    return {"text": format_html("Vai com o mínimo: {}", troops(m[2])), "note": m[1]}


@raid(r"Plunder falhou: (.*)", icon="bi-x-circle")
def _plunder_failed(m, c):
    return {"text": "O ataque não saiu", "note": why(m[1])}


@raid(r"✓ Frota chamada de volta", icon="bi-arrow-return-left")
def _fleet_back(m, c):
    return {"text": "Frota chamada de volta", "tone": "good"}


@raid(r"Não consegui confirmar a guarnição de (.+?): (.*)", icon="bi-eye-slash")
def _garrison_unread(m, c):
    return {"text": format_html("As tropas de {} não foram conferidas", b(c.city(m[1]) or ("uma cidade" if m[1].isdigit() else m[1]))), "note": why(m[2])}


@raid(r"Viagem 2\+: sem 30 Hop/6 Mort", icon="bi-calculator", calm=True)
def _again(m, c):
    return {"text": "Refaz a conta das tropas", "note": "faltam Hoplitas e Morteiros para o mesmo grupo"}


@raid(r"Falha por falta de mercantes na viagem seguinte", image="game/units/barco_mercante.png")
def _ships_short(m, c):
    return {"text": "Faltam barcos para o próximo ataque", "note": "espera os que estão voltando"}


@raid(r"Advisor sem movimento de plunder voltando", icon="bi-eye-slash", level="debug")
def _no_return(m, c):
    return "A volta ainda não aparece nos movimentos"


@raid(r"(?:Não foi possível marcar as férias no mapa|Aviso não enviado|Não foi possível conferir a ilha do alvo) \((.*)\)", icon="bi-cloud-slash")
def _not_told(m, c):
    what = "As férias do jogador não foram marcadas no mapa" if "férias" in m[0] else "O aviso não foi enviado" if "Aviso" in m[0] else "A ilha do alvo não foi conferida"
    return {"text": what, "note": why(m[1])}


@raid(r"(?:Falha ao obter snapshot|Falha recommend hub|Falha na validação das tropas|Falha ao ler ETA blockade|Falha ao buscar relatórios|Falha ao buscar detalhe \S+|Falha relatório detalhado|Falha ao salvar relatório no hub|Falha ao atualizar relatório parcial|Falha fallback loot advisor|Navios não descontados no painel)[:( ]*(.*?)\)?(?:\. Fallback.*)?$", icon="bi-cloud-slash")
def _not_read(m, c):
    what = (("snapshot", "A última leitura da conta não veio"), ("recommend", "O IkaHub não escolheu as tropas, vai com o mínimo"), ("validação", "As tropas não foram conferidas"), ("blockade", "O tempo da frota não foi lido"),
            ("salvar", "O relatório não foi guardado em Combates"), ("parcial", "O relatório da batalha não foi atualizado"), ("loot", "O saque não foi lido nos movimentos"), ("Navios", "Os barcos usados não foram descontados no painel"),
            ("elatório", "Os relatórios da batalha não foram lidos"), ("detalhe", "Os detalhes da batalha não foram lidos"))
    return {"text": next(text for key, text in what if key in m[0]), "note": why(m[1])}


LOSSES = {
    "Aguardando relatório final": ("Espera o relatório final da batalha", ""),
    "Origem diferente da viagem": ("O relatório achado é de outra cidade", "nada foi reposto"),
    "Relatório final individual do atacante": ("O relatório final não mostra as suas perdas", "nada foi reposto"),
    "Não foi possível vincular o relatório": ("O relatório achado não é deste ataque", "nada foi reposto"),
    "Sem baixas individuais": ("As perdas do relatório não batem com as tropas enviadas", "nada foi reposto"),
    "Nenhuma baixa confirmada": ("Nenhuma tropa perdida", "nada a repor"),
    "Combate já processado": ("As perdas desta batalha já foram conferidas", ""),
    "Reposição verificada": ("As perdas foram conferidas", ""),
}


@raid(r"(Aguardando relatório final|Origem diferente da viagem|Relatório final individual do atacante|Não foi possível vincular o relatório|Sem baixas individuais|Nenhuma baixa confirmada|Combate já processado|Reposição verificada)", icon="bi-person-plus")
def _losses(m, c):
    text, note = LOSSES[m[1]]
    return {"text": text, "note": note}


@raid(r"Manter até a meta\. Verificações antecipadas: (\d+)", icon="bi-person-plus")
def _kept(m, c):
    return {"text": "O Manter Tropas repõe as perdas", "note": f"{many(m[1], 'conferência adiantada', 'conferências adiantadas')}" if m[1] != "0" else ""}


@raid(r"Baixas a repor após descontar o Manter: nenhuma", icon="bi-person-plus")
def _none_left(m, c):
    return {"text": "Nada mais a repor", "note": "o Manter Tropas já cobre as perdas"}


# --- a raid that stopped in the middle (N-473) ----------------------------------------------------

@raid(r"Retomando o saque", icon="bi-arrow-repeat")
def _resumed(m, c):
    return {"text": "Continua o roubo de onde parou", "note": "confere no jogo onde a tropa está antes de enviar"}


@raid(r"Movimentos não lidos", icon="bi-eye-slash", calm=True)
def _not_read(m, c):
    return {"text": "Não deu para ver onde a tropa está", "note": "nada sai antes disso · tenta de novo em 5min"}


@raid(r"Há tropas suas em movimento para esta cidade", icon="bi-hourglass-split")
def _someone_there(m, c):
    return {"text": "Já há tropas suas indo ou voltando desta cidade", "note": "confere de novo em 5min"}


@raid(r"Nenhuma tropa a caminho deste alvo", icon="bi-check2")
def _in_port(m, c):
    return {"text": "Nenhuma tropa a caminho deste alvo", "note": "o roubo segue do porto"}


@raid(r"A tropa já está voltando deste alvo", icon="bi-arrow-left")
def _coming_back(m, c):
    return "A tropa já está voltando deste alvo"


@raid(r"A tropa já está a caminho\. Verificando batalha em (\d+)min (\d+)s", icon="bi-arrow-right")
def _on_its_way(m, c):
    return {"text": "A tropa já estava a caminho do alvo", "note": f"confere a batalha em {minutes(m[1], m[2])}"}


@raid(r"Esperando a tropa voltar antes do próximo passo", icon="bi-hourglass-split")
def _wait_home(m, c):
    return {"text": "Espera a tropa voltar", "note": "o jogo não mostrou a batalha desta viagem"}


@raid(r"O relatório desta viagem chegou", icon="bi-file-earmark-check")
def _late_report(m, c):
    return "O relatório desta viagem chegou"
