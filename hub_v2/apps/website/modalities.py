"""N-239: where the agent runs, the one choice that changes the price. The licence and the price table are the source."""
from apps.billing import plans

REPOSITORY = "https://github.com/rdgweb/ikabot-web"
LICENSE = REPOSITORY + "/blob/main/LICENSE"


def places(lang: str) -> dict:
    agent, proxy = plans.brl(plans.ADDON_AGENT), plans.brl(plans.ADDON_PROXIES)
    if lang == "en":
        return {
            "title": "Where it runs", "repository": REPOSITORY, "license": LICENSE, "license_label": "PolyForm Noncommercial 1.0.0",
            "options": [
                {"icon": "bi-pc-display", "name": "On your computer", "price": "R$ 0", "per": "",
                 "points": ["Windows program or Docker", "Works while the computer is on", "Updated in one click"]},
                {"icon": "bi-cloud-check", "name": "On our platform", "price": f"+ {agent}", "per": f"/month, up to {plans.ACCOUNTS_PER_AGENT} GameForge accounts",
                 "points": ["Nothing to install", "Always on", "Updates by itself"]}],
            "proxy": {"name": "Platform proxies", "price": f"+ {proxy}", "per": "per GameForge account/month", "text": "Reserved for one account. Or use your own."},
            "self": {"name": "Host everything yourself", "text": "Free for personal, noncommercial use"},
        }
    return {
        "title": "Onde ele roda", "repository": REPOSITORY, "license": LICENSE, "license_label": "PolyForm Noncommercial 1.0.0",
        "options": [
            {"icon": "bi-pc-display", "name": "No seu computador", "price": "R$ 0", "per": "",
             "points": ["Programa para Windows ou Docker", "Funciona com o computador ligado", "Atualiza com um clique"]},
            {"icon": "bi-cloud-check", "name": "Na nossa plataforma", "price": f"+ {agent}", "per": f"/mês, até {plans.ACCOUNTS_PER_AGENT} contas GameForge",
             "points": ["Nada para instalar", "Sempre ligado", "Atualiza sozinho"]}],
        "proxy": {"name": "Proxies da plataforma", "price": f"+ {proxy}", "per": "por conta GameForge/mês", "text": "Reservados para uma conta só. Ou use os seus."},
        "self": {"name": "Hospedar tudo você mesmo", "text": "Grátis para uso pessoal, não comercial"},
    }
