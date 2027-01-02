"""The log lines told in plain words (N-465): every sample here is a line an agent really wrote."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone as tz
from types import SimpleNamespace

from django.test import SimpleTestCase

from .services import log_lines
from .services.log_format import LogContext, build_entries

NOW = datetime(2027, 1, 1, 21, 0, tzinfo=tz.utc)


def _job(code, **inputs):
    return SimpleNamespace(action_code=code, inputs_json=json.dumps(inputs))


def _entries(code, *messages, level="info", cities=None, **inputs):
    logs = [SimpleNamespace(level=level, message=message, created_at=NOW + timedelta(seconds=i)) for i, message in enumerate(messages)]
    return build_entries(logs, context=LogContext(cities or {}), job=_job(code, **inputs))


def _plain(html) -> str:
    """The sentence as it is read, each resource picture as [Name]."""
    html = re.sub(r'<img[^>]*alt="([^"]*)"[^>]*>', r"[\1]", str(html))
    return re.sub(r"<[^>]+>", "", html)


class LogLinesTests(SimpleTestCase):
    def _say(self, code, message, level="info", **kwargs):
        fmt = _entries(code, message, level=level, **kwargs)[0]["fmt"]
        return _plain(fmt["told"].get("text", "")), fmt["told"].get("note", ""), fmt["level"]

    def test_a_shipment_says_what_goes_and_why_it_waits(self):
        plan = "Plano de transporte (mercante): Reidan -> Frontier | solicitado=15,319 | despachavel=5,400 | navios_livres=9 | capacidade/navio=600 (100% de 600)"
        loads = {"wood": 1772, "wine": 13508, "marble": 39, "crystal": 0}
        self.assertEqual(self._say(2, plan, **loads), (
            "Reidan → Frontier: [Madeira]1.772 [Vinho]13.508 [Mármore]39 para levar",
            "só 5.400 podem sair agora · 9 barcos mercantes livres · cabem 600 em cada", "info"))
        self.assertEqual(self._say(2, "Transporte enviado (mercante): Reidan -> Frontier | despachado=5,400 | carga: wine=5,400")[0], "Saiu Reidan → Frontier: [Vinho]5.400")
        self.assertEqual(self._say(2, "Restante pendente=9,919; reagendando em 1811s", level="warn"), ("Ainda faltam 9.919", "saem daqui a 30min, quando os barcos voltam", "info"))

    def test_the_load_is_never_guessed(self):
        """Only the total is known when the job's inputs do not add up to it (it already sent a part)."""
        sent = "Transporte enviado (mercante): Reidan -> Frontier | despachado=5,400"
        self.assertEqual(self._say(2, sent, wood=0, wine=9980, marble=38)[0], "Saiu Reidan → Frontier: 5.400")
        arrived = "Chegada confirmada: Reidan -> Frontier | modo=exact_stock | entregue_detectado=1,838/5,400"
        self.assertEqual(self._say(2, arrived, sent_resources={"wood": 0, "wine": 5400})[0], "Chegou Reidan → Frontier: [Vinho]5.400")

    def test_waiting_for_a_ship_is_not_a_warning_but_a_missing_resource_is(self):
        self.assertEqual(self._say(2, "Sem capacidade imediata; reagendando em 362s", level="warn")[2], "info")
        self.assertEqual(self._say(2, "Sem capacidade imediata: nenhum mercante livre agora; reagendando em 1200s", level="warn"), ("Nenhum barco livre agora", "tenta de novo em 20min", "info"))
        self.assertEqual(self._say(2, "Sem capacidade imediata: Reidan não tem mais o recurso pedido; reagendando em 1200s", level="warn"),
                         ("Nada pode sair: Reidan está sem este recurso", "tenta de novo em 20min", "warn"))

    def test_an_error_is_never_softened(self):
        self.assertEqual(self._say(2, "Sem capacidade imediata; reagendando em 362s", level="error")[2], "error")
        self.assertEqual(self._say(15, "Login OK", level="error")[2], "error")

    def test_espionage_speaks_of_spies_and_missions(self):
        cities = {"98002": "Acinonyx"}
        self.assertEqual(self._say(15, "remaining_risk=6.0 mas missão 5 ainda segura (24.0% < 35%). Executando já."),
                         ("Dá para fazer Inspecionar armazém agora", "risco de 24%, abaixo do limite de 35%", "info"))
        self.assertEqual(self._say(15, "[ACCUMULATING] Lendo safehouse 98002", cities=cities), ("Abrindo o Esconderijo de Acinonyx", "etapa: juntar espiões no alvo", "debug"))
        self.assertEqual(self._say(15, "Inspecionar armazém: ✗ falhou (tentativa 1/3). riskAfter=15 → aguardando 1310s.", level="warn"),
                         ("Inspecionar armazém falhou", "tentativa 1 de 3 · tenta de novo depois de 22min", "warn"))

    def test_the_mission_numbers_become_one_table(self):
        entries = _entries(15, "missionData[11]: successChance=None riskBefore=None riskPerSpy=None riskAfter=None",
                           "missionData[5]: successChance=30 riskBefore=60 riskPerSpy=6 riskAfter=15",
                           "missionData[6]: successChance=55 riskBefore=70 riskPerSpy=6 riskAfter=20", "Rescheduled in 60s", level="debug")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["fmt"]["told"]["table"]["rows"], [["Inspecionar armazém", "30%", "60%", "6%", "15%"], ["Guarnição militar", "55%", "70%", "6%", "20%"]])
        self.assertIn("missionData[5]", entries[0]["fmt"]["raw"])

    def test_the_combinations_table_marks_the_chosen_one(self):
        table = "[TABELA Inspecionar armazém] disponíveis=7\n   ag  dec  sucesso%  risco_ag%  risco_dec%   score  notas\n    1    0     22.0%      26.2%        0.0%  -12.36\n    5    1     64.0%      23.0%       22.0%   10.30 ← ESCOLHA"
        told = _entries(15, table)[0]["fmt"]["told"]
        self.assertEqual((told["table"]["mark"], told["table"]["rows"][1]), (1, ["5", "1", "64%", "23%", "22%", "10,30"]))
        self.assertEqual(told["note"], "escolheu 5 espiões e 1 chamariz: 64% de chance, 23% de risco")

    def test_each_city_of_the_status_shows_its_five_resources(self):
        fmt = _entries(100, "Santa Fé Pub — Madeira: 48,191 | Vinho: 94,662 | Mármore: 45,846 | Cristal: 96 | Enxofre: 0")[0]["fmt"]
        self.assertEqual([(label, value) for _icon, label, value in fmt["told"]["cells"]],
                         [("Madeira", "48.191"), ("Vinho", "94.662"), ("Mármore", "45.846"), ("Cristal", "96"), ("Enxofre", "0")])
        self.assertTrue(fmt["image_url"].endswith("townhall_l.png"))

    def test_names_from_the_game_are_escaped(self):
        fmt = _entries(2, "Transporte enviado (mercante): <b>x</b> -> Hell | despachado=100")[0]["fmt"]
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", str(fmt["told"]["text"]))

    def test_a_line_without_a_rule_keeps_the_general_format(self):
        self.assertEqual(log_lines.tell("Uma linha que ninguém conhece", LogContext()), None)
        # the lines of one action are not read with the rules of another
        self.assertEqual(_entries(1006, "Alvo Shadow13/Polis: estacionados=7 em_transito=0 (ant=5 no_progress=0)")[0]["fmt"]["told"], {})

    def _read(self, code, message, level="info", **kwargs):
        text, note, shown = self._say(code, message, level, **kwargs)
        return text, _plain(note), shown

    def test_the_attack_alert(self):
        self.assertEqual(self._read(701, "Advisor militar: movimentos=11 | hostis=0 | alertaveis=0 | novos=0"), ("Nenhum ataque vindo", "11 movimentos no mar", "info"))
        self.assertEqual(self._read(701, "Advisor militar: movimentos=3 | hostis=2 | alertaveis=2 | novos=1")[:2], ("2 ataques vindo", "1 novo · 3 movimentos no mar"))
        self.assertEqual(self._read(701, "Ataque detectado: Saque | Fulano (Troia) -> Reidan | tropas=40 | frotas=12 | eta=1h 05m", level="warn"),
                         ("Fulano ataca Reidan", "Saque · sai de Troia · 40 tropas · 12 frotas · chega em 1h 5min", "warn"))
        self.assertEqual(self._read(701, "Combate 574505 (Why Try [78:97]): 1 round(s) novo(s) entregue(s) ao hub — encerrado.")[:2], ("Combate em Why Try [78:97]: acabou", "1 round novo"))

    def test_the_construction_plan(self):
        self.assertEqual(self._read(1002, "Evolução: Addio | Floresta Lv 14 → 15 | 3h 25m | custo madeira=9.586 | mármore=5.153 | #64 de 121")[:2],
                         ("Obra começou: Guarda Florestal 15 em Addio", "pronta em 3h 25min · etapa 64 de 121"))
        # before the agent told the real cost the numbers were the plan's
        self.assertTrue(self._read(1002, "Evolução: Addio | Floresta Lv 14 → 15 | 3h 25m | madeira=10.580 | #64 de 121")[1].endswith("custo previsto"))
        blocked = ("Custo real do jogo bloqueia Cave de Vinho | cidade=Hades | city_id=97996 | predio=Cave de Vinho | building_id=vineyard | pos=7 | nivel=9->10 | estimado=madeira=672 | mármore=525 "
                   "| custo_real=madeira=912 | mármore=711 | estoque_real=madeira=50.166 | vinho=72.382 | mármore=662 | faltando=mármore=49 | botao_upgrade=found:True/enabled:True")
        self.assertEqual(self._read(1002, blocked)[:2], ("Falta [Mármore]49 para Caves de Vinho 10 em Hades", "custa [Madeira]912 [Mármore]711"))
        stuck = "Hera sem recurso suficiente para Floresta e sem ETA local confiavel"
        self.assertEqual(self._read(1002, stuck, level="warn"), ("Guarda Florestal espera recurso em Hera", "a cidade não produz o que falta, precisa vir de fora", "info"))
        self.assertEqual(self._read(1002, stuck + " | falta: mármore=573", level="warn")[0], "Guarda Florestal espera [Mármore]573 em Hera")

    def test_the_movements_use_the_clock_of_the_site(self):
        sailing = "[plunder] Reidan ← Varennes (Mary Jane) chega=22:34:46 falta=3h 6min | carga={'wood': 26087, 'glass': 226} | frota={'transport': 189} | tropas={'steamgiant': 35, 'mortar': 24}"
        self.assertEqual(self._read(13, sailing)[:2], ("Saquear: volta de Varennes para Reidan [Madeira]26.087 [Cristal]226",
                                                       "chega às 20:06, em 3h 6min · Mary Jane · [Barco mercante]189 [Gigante a Vapor]35 [Morteiro]24"))

    def test_the_piracy(self):
        self.assertEqual(self._read(17, "Missão pirata iniciada (nível 7). Reagendando em 1860s. Total missões: 143.")[:2], ("Navio no mar: Barco Mercante", "+707 pontos · volta em 30min · missão nº 143"))
        self.assertEqual(self._read(17, "Assalto em Vanguart: perdeu, a tripulação da fortaleza era mais forte")[:2], ("Roubo em Vanguart: perdeu", "a tripulação de lá era mais forte"))
        self.assertEqual(self._read(17, "Assalto em BACO-49: trouxe 7.414 pontos")[0], "Roubo em BACO-49: +7.414 pontos")
        self.assertEqual(self._read(17, "Plano do mês: esperando a conversão para roubar Fulano (volto em 12 min)")[:2], ("Plano do mês: esperando a conversão para roubar Fulano", "volto em 12 min"))

    def test_the_same_line_said_again_only_counts_and_its_text_stays(self):
        session = "Reutilizando sessao cached via proxy 1/2"
        entries = _entries(1002, "Job started on srv-05", session, "Nenhuma cidade doadora com sobra util para Hera", session, session)
        self.assertEqual([_plain(entry["fmt"]["told"]["text"]) for entry in entries], ["Começou", "Entrou no jogo com a sessão que já estava aberta", "Nenhuma cidade tem sobra para Hera"])
        self.assertEqual((entries[1]["fmt"]["told"]["note"], entries[1]["also"]), ("proxy 1 de 2 · 3 vezes nesta execução", [session, session]))
        # the job ran again: counted from the start
        self.assertEqual(len(_entries(1002, "Job started on srv-05", session, "Job started on srv-05", session)), 4)

    def test_the_answer_goes_into_the_line_that_asked(self):
        asked = "[Hera] Falta para os proximos niveis do plano: Floresta Lv 8: marble=573 | pedindo transporte agora"
        none = "Nenhuma cidade doadora com sobra util para {}"
        entries = _entries(1002, asked, none.format("Hera"))
        self.assertEqual((len(entries), entries[0]["fmt"]["told"]["note"], entries[0]["also"]), (1, "nenhuma cidade tem sobra agora", [none.format("Hera")]))
        other = _entries(1002, asked, none.format("Atena"))
        self.assertEqual((len(other), other[0]["fmt"]["told"]["note"]), (2, "procurando nas outras cidades"))

    def test_the_same_kind_of_line_becomes_one_table(self):
        entries = _entries(
            702, "Escaneando cidade 1/2: Atenas", "Atenas: abrindo taverna",
            "Cidade avaliada: Atenas | vinho=1,200 (+300 em rota) | cobertura_atual=36.0h | cobertura_alvo=5000h | felicidade=6 | taverna=18",
            "Cidade avaliada: Esparta | vinho=0 | cobertura_atual=sem ETA | cobertura_alvo=5000h | felicidade=-3 | taverna=4",
        )
        self.assertEqual(len(entries), 2)
        table = entries[1]["fmt"]["told"]["table"]
        self.assertEqual(table["rows"], [["Atenas", "1.200 +300", "1d 12h", "6", "18"], ["Esparta", "0", "acabou", "-3", "4"]])
        self.assertEqual(len(entries[1]["also"]), 1)

    def test_the_sums_of_the_distribution_are_one_row_for_each_resource(self):
        entries = _entries(
            3, "Tolerancia wood: 10% da media (15,276) = 5,000 | 5 cidade(s) fora da faixa", "Reservado para obras em wood: 44,680 de 52,767; fica na cidade",
            "Planejamento wood: cidades=7 | estoque_total=52,767 | necessidade_total=12,674 | disponivel_total=0",
            "Planejamento wine: cidades=7 | estoque_total=900 | necessidade_total=0 | disponivel_total=0",
            "Frota insuficiente para Atenas -> Esparta: 10,000 pede 20 mercante(s) e há 7 livre(s)",
            "Frota insuficiente para Atenas -> Corinto: 5,000 pede 10 mercante(s) e há 7 livre(s)",
        )
        self.assertEqual([entry["fmt"]["told"]["table"]["rows"] for entry in entries], [
            [["Madeira", "52.767", "44.680", "12.674", "0", "5"], ["Vinho", "900", "0", "0", "0", "0"]],
            [["Atenas → Esparta", "10.000", "20", "7"], ["Atenas → Corinto", "5.000", "10", "7"]],
        ])
        self.assertEqual(entries[1]["fmt"]["told"]["note"], "2 envios")

    def test_a_city_is_never_a_number(self):
        line = "Loop de doacao: 98019 (98019) | destino=floresta | metodo=2 | valor=25 | carry_over=0 | intervalo=1440min | jitter_max=60min"
        self.assertEqual(self._say(1006, line, cities={"98019": "Atenas"})[0], "Doação de Atenas para a floresta")
        self.assertNotIn("98019", self._say(1006, line)[0])

    def test_the_raid(self):
        text, note, _ = self._say(1008, "[Raid] Vitória! combatId=572622 rounds=1 saque={'wood': 36828, 'sulfur': 27580} total=64,408")
        self.assertEqual((text, note), ("Ganhou e trouxe [Madeira]36.828 [Enxofre]27.580", "64.408 no total"))
        self.assertEqual(self._say(1008, "[Raid] Relatório detalhado: 1 round(s) perdas_atacante={'308': 5} perdas_defensor=None")[0], "Você perdeu [Gigante a Vapor]5 · o alvo perdeu nada")
        self.assertEqual(self._say(1008, "[Raid] Derrota no combate 5. Exército perdido. Encerrando.", level="warn")[2], "warn")
        self.assertEqual(self._say(1008, "[Raid] Templo de Poseidon: indisponível, já ativo ou em regeneração.")[1], "já ativo ou ainda recarregando")

    def test_the_market_the_islands_and_the_daily_login(self):
        self.assertEqual(self._say(812, "Mercado geral: compra parada -- sem oferta de marmore ao alcance")[1], "sem oferta de mármore ao alcance")
        self.assertEqual(self._say(601, "Ilha [93:93] — Fortaleza de Ares: nova cidade — Cash / Polis")[:2], ("Cidade nova em [93:93]: Polis, de Cash", "Fortaleza de Ares"))
        self.assertEqual(self._say(6, "Favor recolhido da task 30: Conclui 2 tarefas.")[:2], ("Favor recolhido", "Conclui 2 tarefas"))

    def test_the_temples_the_shrine_and_the_workshop(self):
        entries = _entries(
            35, "Templo: Kasi | sacerdotes 400 -> 422 (max 711) | conversao 112.32% | ilha 21.49% | milagre Colosso (Nível 5/5) (enabled)",
            "Milagre da ilha 4446: Colosso (Nível 5/5) nivel 5 (maximo) | fe 100.0% | 7 cidades na ilha",
            "Milagre da ilha 4447: Colosso nivel 4 | fe 78.0% | 6 cidades na ilha",
        )
        self.assertEqual([entry["fmt"]["told"]["table"]["rows"] for entry in entries], [
            [["Kasi", "400 → 422", "711", "112,3%", "21,5%", "Colosso"]],
            [["Colosso", "5, máximo", "100%", "7"], ["Colosso", "4", "78%", "6"]],      # two islands with the same wonder
        ])
        self.assertEqual(self._say(1007, "Em graça: Dionisio (36h00), Tique (11h27)")[1], "Dionisio por mais 1d 12h · Tique por mais 11h 27min")
        started = _entries(1203, "[Titan] Iniciando: Barco Mercante - Melhorar Espaço de Carga Nivel 5 (id=201, ouro=625609, cristal=389038, duracao=5h)")[0]["fmt"]["told"]
        self.assertEqual((_plain(started["text"]), _plain(started["note"])), ("Melhoria: Barco Mercante, Espaço de Carga 5", "[Ouro]625.609 [Cristal]389.038 · leva 5h"))

    def test_the_last_actions(self):
        self.assertEqual(self._say(39, "Favor trocado: 12000 Mármore por 150 (sua ordem) | Savana: +12000 | favor 950")[:2], ("Trocou favor por 12.000 Mármore", "custou 150 de favor, sobram 950 · chegou em Savana"))
        self.assertEqual(self._say(1202, "Estacionando tropas [Catapulta x13] de 1 -> 2", cities={"1": "Atenas", "2": "Esparta"})[0], "Atenas → Esparta: Catapulta ×13")
        self.assertEqual(self._say(821, "Captcha recusado pelo jogo (1/3)", level="warn"), ("O jogo recusou a resposta da imagem", "tentativa 1 de 3", "warn"))
        self.assertEqual(self._say(37, "97657: Drama coletada (video de 77.5s)")[0], "Recompensa recebida: Drama")
        table = _entries(18, "Pesquisa global: cidade=Ryder | ramos=Economia: Legislação (13h 8min); Mitologia: Maximo atingido (0s)")[0]["fmt"]["told"]["table"]
        self.assertEqual(table["rows"], [["Economia", "Legislação", "13h 8min"], ["Mitologia", "completo", ""]])

    def test_the_actions_that_seldom_run(self):
        says = (
            (801, "[Order 5f195c1a-f079] Compra interna: Alfheim -> Coisa 1 | Marmore x5000", "Comprar [Mármore]5.000: Alfheim → Coisa 1", None),
            (801, "[Order 5f195c1a-f079] Compra parcial por navios disponiveis: 3000/5000 agora", None, None),
            (31, "Tratado aceito", "Tratado cultural aceito", None),
            (29, "Falha ao comprar barcos: Read timed out.", None, "o jogo demorou demais para responder"),
            (26, "Cristal insuficiente para ensaio: cidade=Kasi | disponivel=10 | custo=300000", None, None),
            (1303, "Serraria (posicao 3, nivel 5) NAO demolido: a trava está ligada.", None, None),
            (33, "Modo ferias confirmado", None, None),
        )
        for code, line, text, note in says:
            with self.subTest(line=line):
                said = self._say(code, line)
                self.assertTrue(said[0])
                if text:
                    self.assertEqual(said[0], text)
                if note:
                    self.assertEqual(said[1], note)

    def test_what_seldom_goes_wrong_has_words_too(self):
        self.assertEqual(self._say(15, "Alvo Cash/Polis: a cidade mudou de dono. Espionagem encerrada.")[:2], ("A cidade mudou de dono em Polis", "Cash · a espionagem termina aqui"))
        text, note, level = self._say(15, "Saquear: chamarizes precisam de crystal (Sábio, 30/cham × 10 = 300). Disponível: 120 → reduzindo para 4 chamarizes.", level="warn")
        self.assertEqual((text, _plain(note), level), ("Saquear vai com 4 chamarizes", "faltam recursos: tem [Cristal]120 de 300", "warn"))
        self.assertEqual(self._say(1008, "[Raid] Nenhuma baixa confirmada.")[:2], ("Nenhuma tropa perdida", "nada a repor"))
        self.assertEqual(self._say(15, "Erro inesperado: KeyError: 'city'", level="error"), ("A espionagem parou no meio", "erro interno", "error"))
        self.assertEqual(self._say(16, "[WorldSpy] ✓ Volta concluída (desde 2027-01-01 10:00 UTC): todos os alvos da região lidos nesta volta. Próxima volta em 24 h.")[:2], ("Todos os alvos da região foram lidos", "próxima volta em 1d"))
        self.assertEqual(self._say(1008, "[Raid] Falha na validação das tropas (Read timed out)", level="warn"), ("As tropas não foram conferidas", "o jogo demorou demais para responder", "warn"))
        self.assertEqual(self._say(100, "Cidades: 1 cidade(s) nao puderam ser lidas; mantidos os dados do snapshot anterior.", level="warn"), ("Não leu 1 cidade", "ficam os números da leitura anterior", "warn"))
        self.assertEqual(self._say(1002, "Nao foi possivel criar ordem interna para wood: timeout", level="warn")[0], "A compra de Madeira entre as suas contas não foi pedida")


class NoticeWordsTests(SimpleTestCase):
    """N-468: a notice says what the log says, never the raw error (all of these are real notices of the last weeks)."""

    def test_the_failures_in_words(self):
        login = "Blackbox nao ficou pronto dentro do limite de tempo (2 tentativas) — o ikabotapi esta lento ou travado. Ultimo erro: o hub nao respondeu em 55s"
        gone = "502 Server Error: Bad Gateway for url: https://hub.example/api/agent/jobs/455c575a/logs/"
        for code, line, told in (
                (17, "Missão pirata falhou: No piracy JS params in response", "A missão não saiu · a tela da fortaleza veio sem os dados · tenta de novo em 10min"),
                (100, f"Falha no login: {login}", "Não conseguiu entrar no jogo · o login não ficou pronto a tempo"),
                (30, f"Erro ao verificar diplomacia: {login}", "As mensagens do jogo não abriram · o login não ficou pronto a tempo"),
                (1005, login, "Parou no meio desta vez · o login não ficou pronto a tempo"),
                (1002, f"Plano de construcao falhou: {gone}", "O plano parou nesta vez · o IkaHub não respondeu na hora"),
                (16, "Erro ao buscar alvos: HTTPSConnectionPool(host='hub.example', port=443): Read timed out. (read timeout=15)", "Os alvos não foram lidos · o IkaHub não respondeu na hora"),
                (15, "_safe_team() got an unexpected keyword argument 'hub'", "Parou no meio desta vez · erro interno"),
                (15, "Erro inesperado: ActionError: No waiting spy group found for internal mission.", "A espionagem parou no meio · nenhum espião esperando no alvo"),
                (15, "Espionagem abortada: impossível acumular espiões suficientes após 8 ciclos. Missões puladas: ['Inspecionar armazém', 'Guarnição militar']",
                 "A espionagem parou: não chegaram espiões que bastassem · 8 tentativas · ficou sem Inspecionar armazém e Guarnição militar"),
                (1202, "Estacionamento falhou: Game error: Os seus barcos de comércio não têm espaço suficiente!", "As tropas não saíram · Os seus barcos de comércio não têm espaço suficiente!"),
                (1008, "[Raid] Plunder falhou: Game error: O jogador neste momento está de férias (cidade de origem 98002)", "O ataque não saiu · O jogador neste momento está de férias"),
                (821, "Abandon colony failed: Abandon colony still requires captcha confirmation", "A colônia não foi abandonada · o jogo pediu a imagem de verificação"),
                (17, "Colônia perto de Keow não saiu: Server errors for action transportOperations&function=startColonization: ['Não tens material de construção suficiente. ']",
                 "A colônia perto de Keow não saiu · Não tens material de construção suficiente"),
                (999, "Server errors for action X&function=y: ['Não dá. ']", "Não dá")):
            context = LogContext()
            context.about(SimpleNamespace(action_code=code, inputs_json="{}"))
            self.assertEqual(log_lines.plain(line, context), told)

    def test_the_colony_and_the_fortress(self):
        context = LogContext()
        context.about(SimpleNamespace(action_code=17, inputs_json="{}"))
        for line, told in (
                ("Colônia a caminho de [41:84], perto de Keow (12.000 pontos); chega em 120 min, saindo de Adiós", "Colônia nova a caminho de [41:84] · perto de Keow, 12.000 pontos · saiu de Adiós · chega em 2h"),
                ("A fortaleza agora está em Madoa (cidade 98004), nível 3; a pirataria segue por lá", "A fortaleza agora está em Madoa · nível 3 · a pirataria segue por lá"),
                ("Nenhuma cidade da conta tem a fortaleza dos piratas; volto em 60 min", "Nenhuma cidade da conta tem a fortaleza dos piratas · olha de novo em 1h"),
                ("Adeus não serve para fundar: tem 857 de 1.000 de mármore", "A colônia não sai de Adeus · tem 857 de 1.000 de mármore"),
                ("A tela da fortaleza veio sem os dados; abrindo a cidade de novo (abriu a tela city)", "A tela da fortaleza veio sem os dados · abrindo a cidade de novo"),
                ("A tela da fortaleza continuou sem os dados (o jogo pediu a imagem de verificação); volto em 5 min",
                 "A tela da fortaleza continuou sem os dados · o jogo pediu a imagem de verificação · tenta de novo em 5min")):
            self.assertEqual(log_lines.plain(line, context), told)


class JobCityTests(SimpleTestCase):
    def test_the_city_of_a_job_is_a_name(self):
        from .services.job_city import job_city

        city = {"1": "Atenas", "2": "Esparta"}.get
        named = lambda value: city(str(value), "")  # noqa: E731
        self.assertEqual(job_city({"city_id": "1"}, named), "Atenas")
        self.assertEqual(job_city({"from_city": 1, "to_city": "2"}, named), "Atenas → Esparta")
        self.assertEqual(job_city({"city_id": "1", "target_city_id": "9", "target_city_name": "Polis", "target_owner": "Cash"}, named), "Polis, de Cash")
        self.assertEqual(job_city({"city_id": "77"}, named), "")
