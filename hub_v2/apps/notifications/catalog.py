"""N-235: the kinds of notice, how they look and where they reach a person by default."""
from __future__ import annotations

CATEGORIES = {
    "jogo": {"label": "Jogo", "icon": "bi-controller", "color": "#3e84a8", "soft": "rgba(62,132,168,.13)"},
    "atualizacao": {"label": "Atualizações", "icon": "bi-arrow-up-circle", "color": "#5f8c4e", "soft": "rgba(95,140,78,.14)"},
    "suporte": {"label": "Suporte", "icon": "bi-headset", "color": "#8a6bb5", "soft": "rgba(138,107,181,.14)"},
    "servico": {"label": "Serviço", "icon": "bi-broadcast", "color": "#c9862b", "soft": "rgba(201,134,43,.15)"},
    "plano": {"label": "Plano", "icon": "bi-credit-card", "color": "#a8782a", "soft": "rgba(201,156,78,.18)"},
    # only for whoever runs the platform (N-260)
    "administracao": {"label": "Administração", "icon": "bi-buildings", "color": "#7a5a34", "soft": "rgba(122,90,52,.14)", "admin": True},
    "seguranca": {"label": "Segurança", "icon": "bi-shield-lock", "color": "#b5523b", "soft": "rgba(181,82,59,.13)"},
}

# kind: category, label, icon, default {bell, email}, locked (cannot be turned off), telegram toggle field
KINDS = {
    # the game's kinds carry the same names as on the Telegram page
    "attack_alert": {"category": "jogo", "label": "Alerta de ataque", "icon": "bi-shield-exclamation", "tone": "bad",
                     "bell": True, "email": False, "telegram": "notify_attack_alert"},
    "raid_alert": {"category": "jogo", "label": "Alvo rico", "icon": "bi-gem", "tone": "warn",
                   "bell": True, "email": False, "telegram": "notify_raid_alert"},
    "barbarian_farm": {"category": "jogo", "label": "Bárbaros: reforço", "icon": "bi-shield-plus",
                       "bell": True, "email": False, "telegram": "notify_barbarian_farm"},
    "piracy_cycle": {"category": "jogo", "label": "Ciclo de pirataria", "icon": "bi-crosshair",
                     "bell": True, "email": False, "telegram": "notify_piracy_cycle"},
    "job_failed": {"category": "jogo", "label": "Job falhou", "icon": "bi-x-octagon", "tone": "bad",
                   "bell": True, "email": False, "telegram": "notify_job_failed"},
    "raid_ended": {"category": "jogo", "label": "Roubo encerrado", "icon": "bi-flag", "tone": "warn",
                   "bell": True, "email": False, "telegram": "notify_job_failed"},
    "job_done": {"category": "jogo", "label": "Job concluído", "icon": "bi-check2-circle", "tone": "good",
                 "bell": False, "email": False, "telegram": "notify_job_done"},
    "build_complete": {"category": "jogo", "label": "Construção concluída", "icon": "bi-building",
                       "bell": False, "email": False, "telegram": "notify_build_complete"},
    "research_complete": {"category": "jogo", "label": "Pesquisa concluída", "icon": "bi-lightbulb",
                          "bell": False, "email": False, "telegram": "notify_research_complete"},
    "captcha": {"category": "jogo", "label": "Captcha esperando", "icon": "bi-puzzle", "tone": "warn",
                "bell": True, "email": False, "telegram": ""},
    "diplomacy_message": {"category": "jogo", "label": "Mensagem de diplomacia", "icon": "bi-envelope-paper",
                          "bell": True, "email": False, "telegram": "notify_diplomacy_message"},
    "low_wine": {"category": "jogo", "label": "Vinho baixo", "icon": "bi-cup-straw", "tone": "warn",
                 "bell": True, "email": False, "telegram": "notify_low_wine"},
    "cinema_available": {"category": "jogo", "label": "Cineteatro disponível", "icon": "bi-film",
                         "bell": False, "email": False, "telegram": "notify_cinema_available"},
    "daily_summary": {"category": "jogo", "label": "Resumo diário", "icon": "bi-bar-chart",
                      "bell": False, "email": False, "telegram": "notify_daily_summary"},
    "combat_report": {"category": "jogo", "label": "Relatório de combate", "icon": "bi-crosshair",
                      "bell": False, "email": False, "telegram": "notify_combat_report"},
    "island_monitor": {"category": "jogo", "label": "Monitor de ilha", "icon": "bi-binoculars",
                       "bell": False, "email": False, "telegram": "notify_island_monitor"},
    # an event the hub does not know yet: kept out of the preferences and out of the bell
    "game_other": {"category": "jogo", "label": "Aviso do jogo", "icon": "bi-bell", "hidden": True,
                   "bell": False, "email": False, "telegram": ""},
    "update": {"category": "atualizacao", "label": "Novas versões", "icon": "bi-arrow-up-circle", "tone": "good",
               "bell": True, "email": False, "telegram": ""},
    "ticket": {"category": "suporte", "label": "Respostas de suporte", "icon": "bi-headset",
               "bell": True, "email": True, "telegram": ""},
    "incident": {"category": "servico", "label": "Situação do serviço", "icon": "bi-broadcast", "tone": "warn",
                 "bell": True, "email": False, "telegram": ""},
    "proxy_change": {"category": "servico", "label": "Troca de proxy", "icon": "bi-hdd-network",
                     "bell": True, "email": False, "telegram": "notify_proxy_change"},
    "billing": {"category": "plano", "label": "Plano e pagamento", "icon": "bi-credit-card",
                "bell": True, "email": True, "telegram": ""},
    "login": {"category": "seguranca", "label": "Acesso de um aparelho novo", "icon": "bi-shield-lock", "tone": "warn",
              "bell": True, "email": True, "locked": True, "telegram": ""},
    "account_change": {"category": "seguranca", "label": "Senha e e-mail alterados", "icon": "bi-key", "tone": "warn",
                       "bell": True, "email": True, "locked": True, "telegram": ""},
    "account_moved": {"category": "seguranca", "label": "Conta confirmada em outro cadastro", "icon": "bi-arrow-left-right", "tone": "warn",
                      "bell": True, "email": True, "locked": True, "telegram": ""},
    "admin_customer": {"category": "administracao", "label": "Organizações e testes", "icon": "bi-buildings",
                       "bell": True, "email": False, "telegram": ""},
    "admin_agent": {"category": "administracao", "label": "Agentes da plataforma", "icon": "bi-pc-display",
                    "bell": True, "email": False, "telegram": ""},
    "admin_payment": {"category": "administracao", "label": "Pagamentos e assinaturas", "icon": "bi-cash-coin",
                      "bell": True, "email": True, "telegram": ""},
    "admin_machine": {"category": "administracao", "label": "Máquinas e espaço", "icon": "bi-hdd-rack", "tone": "warn",
                      "bell": True, "email": True, "telegram": ""},
    # only the platform's administrators get it; kept out of everyone's preferences
    "duplicate_account": {"category": "seguranca", "label": "Conta em dois cadastros", "icon": "bi-people", "tone": "warn",
                            "hidden": True, "bell": True, "email": False, "telegram": ""},
    "ip_crossing": {"category": "seguranca", "label": "Mesmo IP em donos diferentes", "icon": "bi-link-45deg", "tone": "warn",
                    "bell": True, "email": False, "telegram": "notify_ip_crossing"},
}

# events of the Telegram dispatcher that have no kind of their own here
GAME_EVENT_FALLBACK = "game_other"


# N-364: where a notice of each kind leads when it carries no address of its own (a job, an island, a combat):
# a notice always opens something, also the ones kept before this existed
DESTINATIONS = {
    "attack_alert": "/game/", "raid_alert": "/game/", "barbarian_farm": "/game/", "low_wine": "/game/",
    "build_complete": "/game/construction/", "research_complete": "/game/", "cinema_available": "/game/",
    "daily_summary": "/game/", "combat_report": "/combat/", "island_monitor": "/intel/islands/",
    "diplomacy_message": "/diplomacy/", "ip_crossing": "/diplomacy/ip-sharing/", "proxy_change": ("/proxy/", "/organizacao/proxies/"),
    "captcha": "/captcha/pending/", "update": "/avisos/novidades/", "billing": "/organizacao/plano/",
    "raid_ended": "/intel/targets/", "piracy_cycle": "/pirataria/", "login": "/conta/", "account_change": "/conta/", "job_failed": "/jobs/", "job_done": "/jobs/",
}


def destinations(kind: str) -> tuple:
    """The pages a kind may open, the first one the person can see wins (the platform page, then the organization's)."""
    found = DESTINATIONS.get(kind, ())
    return (found,) if isinstance(found, str) else tuple(found)


def destination(kind: str) -> str:
    return next(iter(destinations(kind)), "")


def kind_of_event(event_key: str) -> str:
    return event_key if event_key in KINDS else GAME_EVENT_FALLBACK


def spec(kind: str) -> dict:
    return KINDS.get(kind) or KINDS[GAME_EVENT_FALLBACK]


def categories(user) -> dict:
    """The categories this person has: the administration's only for whoever runs the platform."""
    return {key: meta for key, meta in CATEGORIES.items() if not meta.get("admin") or getattr(user, "is_superuser", False)}


def wants(preference_data: dict | None, kind: str, channel: str) -> bool:
    item = spec(kind)
    if item.get("locked"):
        return bool(item.get(channel))
    chosen = ((preference_data or {}).get(kind) or {}).get(channel)
    return bool(item.get(channel)) if chosen is None else bool(chosen)
