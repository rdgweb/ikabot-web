"""N-425: what someone who has nothing read yet does next — the account, the agent, the worlds, the first reading.

Gone for good once the first world is read."""
from __future__ import annotations

from django.urls import reverse

READ = 100
WAITING = ("queued", "scheduled", "running")


def _step(label, icon, state="wait", text="") -> dict:
    return {"label": label, "icon": icon, "state": state, "text": text}


def next_step(organization, user) -> dict | None:
    from apps.access_control.policy import allowed
    from apps.accounts.models import Account, GameAccount
    from apps.accounts.services import first_login
    from apps.game.models import AccountSnapshot
    from apps.jobs.models import Job
    from apps.jobs.services.eligibility import enabled_game_accounts

    if organization is None or AccountSnapshot.objects.exists():
        return None
    account = Account.objects.filter(active=True).select_related("node").order_by("created_at").first()
    steps = [_step("Conta do jogo", "bi-person-plus"), _step("Agente", "bi-hdd-network"), _step("Mundos", "bi-globe-americas"),
             _step("Primeira leitura", "bi-clipboard-data")]
    out = {"steps": steps, "state": "run", "title": "", "next": "", "href": "", "action": "", "read_all": False}
    if account is None:
        steps[0].update(state="run", text="Comece aqui")
        out["title"] = "Cadastre sua primeira conta do jogo"
        out.update(href=reverse("accounts:account-create"), action="Cadastrar conta")
    else:
        page = reverse("accounts:account-detail", args=[account.pk])
        steps[0].update(state="ok", text=account.label)
        agent = first_login._agent_step(account, account.node)
        steps[1].update(state=agent["state"], text=agent["text"])
        worlds = GameAccount.objects.filter(account__active=True)
        active = worlds.filter(enabled_game_accounts())
        if not worlds.exists():
            login = first_login.panel(account) or {}
            bad = login.get("state") in ("bad", "idle") or agent["state"] == "bad"
            steps[2].update(state="bad" if login.get("state") == "bad" and agent["state"] == "ok" else "run" if agent["state"] == "ok" else "wait",
                            text="Não chegaram" if login.get("state") == "bad" and agent["state"] == "ok" else "Buscando" if agent["state"] == "ok" else "Aguardando")
            out.update(title=login.get("title", ""), next=login.get("next", ""), state="bad" if bad else "run", href=page,
                       action="Resolver" if bad else "Acompanhar")
            node = account.node
            if node is not None and not node.agent_last_seen_at and not node.platform_managed:
                out.update(title="Instale o agente no seu computador", next="", state="run", action="Instalar o agente",
                           href=reverse("accounts:node-deploy", args=[node.pk]))
        elif not active.exists():
            steps[2].update(state="run", text="Todos pausados")
            out.update(title="Ligue um mundo para começar", href=reverse("orgs:subaccounts"), action="Escolher mundos")
        else:
            many = active.count()
            steps[2].update(state="ok", text=f"{many} ativo{'s' if many != 1 else ''}")
            asked = Job.objects.filter(game_account__in=active, action_code=READ)
            if asked.filter(status__in=WAITING).exists():
                steps[3].update(state="run", text="Lendo")
                out.update(title="Lendo suas cidades", next="O painel aparece sozinho quando a primeira terminar.",
                           href=reverse("jobs:job-list"), action="Ver na fila")
            else:
                failed = asked.exists()
                steps[3].update(state="bad" if failed else "run", text="Não terminou" if failed else "Falta pedir")
                out.update(title="A leitura das cidades não terminou" if failed else "Leia suas cidades", state="bad" if failed else "run",
                           action="Ler agora", read_all=True)
    if not allowed(user, "organization.accounts.manage", organization) and not getattr(user, "is_superuser", False):
        out.update(href="", action="", read_all=False)
    return out
