"""N-318: the first access of a lobby account, told on its page — agent, route, login and characters — with what to do
next. Read from the last "discover characters" job; nothing here logs in, and no address, e-mail or token is shown."""
from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

DISCOVER = 101
ACTIVE = ("queued", "scheduled", "running")
GOOD_FOR = timedelta(minutes=5)        # a login that worked is told once and leaves the page
BAD_FOR = timedelta(hours=24)          # one that failed on an account already playing leaves after a day

# code -> (title, next step, what the retry asks for)
PROBLEMS = {
    "credentials": ("O GameForge recusou o login", "Confira a senha ou entre pelo token do lobby.", "required"),
    "refused": ("O GameForge recusou a entrada por esta rota", "Entre pelo token do lobby: ele dispensa o login com senha.", "required"),
    "otp": ("A conta tem verificação em duas etapas", "Entre no lobby pelo navegador e cole o token aqui.", "token"),
    "challenge": ("O GameForge pediu uma verificação", "Entre no lobby pelo navegador e cole o token aqui.", "token"),
    "conflict": ("O lobby está ocupado", "A conta pode estar aberta em outro lugar. Saia de lá e tente de novo.", "optional"),
    "route": ("O proxy da conta não respondeu", "Tente de novo em alguns minutos.", ""),
    "no_proxy": ("A conta está sem proxy", "Ligue os proxies em Minha organização e tente de novo.", ""),
    "ours": ("Falha nossa ao preparar o login", "Tente de novo em alguns minutos.", ""),
    "characters": ("O login entrou, mas a lista de personagens não veio", "Tente de novo em alguns minutos.", ""),
    "unknown": ("O login não terminou", "Tente de novo; se repetir, entre pelo token do lobby.", "optional"),
}
ROUTE_CODES = ("route", "no_proxy")


def problem_code(text: str) -> str:
    """The reason of a failed discovery, from what the agent wrote (old and new agents write the same words)."""
    text = (text or "").lower()
    if "sem proxy" in text:
        return "no_proxy"
    if "2fa" in text or "otp_required" in text:
        return "otp"
    if "captcha" in text or "gf-challenge" in text:
        return "challenge"
    if "blackbox" in text or "credenciais não encontradas" in text:
        return "ours"
    if "ip bloqueado" in text:
        return "refused"
    if "credenciais inválidas" in text or "credentials_invalid" in text or "invalid credentials" in text:
        return "credentials"
    if "status=409" in text:
        return "conflict"
    if "falha ao buscar personagens" in text:
        return "characters"
    if any(mark in text for mark in ("proxy", "conectar ao lobby", "configuração do lobby", "timed out", "timeout",
                                     "max retries", "connectionpool")):
        return "route"
    return "unknown"


def last_job(account):
    from apps.jobs.models import Job

    return Job._base_manager.filter(account_id=account.pk, action_code=DISCOVER).order_by("-created_at", "-pk").first()


def start(account):
    """Ask for the login of this account, unless one is already waiting or running (never two at once)."""
    from .discover_service import create_discover_job

    job = last_job(account)
    if job is not None and job.status in ACTIVE:
        return job
    return create_discover_job(account)


def _agent_step(account, node) -> dict:
    from apps.accounts import platform_agent

    if node is None:
        return {"state": "bad", "text": "Sem nó"}
    if node.is_online:
        return {"state": "ok", "text": "Conectado"}
    if platform_agent.is_waiting(node):
        return {"state": "bad", "text": "Não ligado", "link": "/organizacao/proxies/"}
    if node.platform_managed and not node.agent_last_seen_at:
        request = node.provision_requests.filter(action="create").order_by("-created_at").first()
        if request is not None and request.status == "failed":
            return {"state": "bad", "text": "Não subiu"}
        return {"state": "run", "text": "Subindo"}
    if not node.agent_last_seen_at:
        return {"state": "wait", "text": "Ainda não conectou"}
    return {"state": "bad", "text": "Fora do ar"}


def _route_step(account, node) -> dict:
    from apps.proxy.models import AccountProxyReservation

    if AccountProxyReservation._base_manager.filter(account_id=account.pk, proxy_profile__active=True).exists():
        return {"state": "ok", "text": "Proxy da conta"}
    if node is not None and node.proxy:
        return {"state": "ok", "text": "Proxy do nó"}
    if node is not None and node.platform_managed:
        return {"state": "bad", "text": "Sem proxy", "link": "/organizacao/proxies/"}
    return {"state": "ok", "text": "Conexão do agente"}


def panel(account, now=None) -> dict | None:
    """What the account's page shows, or None when there is nothing to tell (an old login that worked)."""
    from apps.accounts.models import GameAccount

    now = now or timezone.now()
    job = last_job(account)
    characters = GameAccount._base_manager.filter(account_id=account.pk)
    known = characters.count()
    if job is None and known:
        return None
    logs = list(job.logs.order_by("created_at", "pk").values_list("level", "message")) if job else []
    text = "\n".join(message for _level, message in logs)
    got_in = "Autenticação no lobby bem-sucedida" in text
    node = account.node
    agent, route = _agent_step(account, node), _route_step(account, node)
    login = {"state": "wait", "text": "Aguardando"}
    people = {"state": "wait", "text": "Aguardando"}
    out = {"state": "wait", "code": "", "title": "", "next": "", "retry": "", "pending": False, "job": job, "when": None,
           "token_refused": "Token do lobby recusado" in text}
    if got_in:
        login = {"state": "ok", "text": "Pelo token" if "(pelo token)" in text or "(sessão já aberta)" in text
                 else "Com e-mail e senha" if "(com e-mail e senha)" in text else "Entrou"}

    if job is None or job.status == "cancelled" or (job.status == "finished" and "DISCOVER_RESULT:" not in text):
        if known:
            return None
        out.update(state="idle", title="O login desta conta ainda não foi testado", retry="optional")
    elif job.status in ACTIVE:
        out["pending"] = True
        if job.status == "running":
            out.update(state="run", title="Entrando no lobby")
            if got_in:
                people = {"state": "run", "text": "Buscando"}
            else:
                login = {"state": "run", "text": "Entrando"}
            agent = {"state": "ok", "text": "Conectado"}
        elif job.scheduled_for and job.scheduled_for > now:
            out.update(title="Nova tentativa marcada", when=job.scheduled_for)
        elif agent["state"] == "ok":
            out.update(state="run", title="Na fila do agente")
        else:
            out.update(title="O login começa quando o agente conectar", state="bad" if agent["state"] == "bad" else "wait")
    elif job.status == "finished":
        if known and job.finished_at and now - job.finished_at > GOOD_FOR:
            return None
        elsewhere = characters.filter(in_use_elsewhere=True).exists()
        people = {"state": "ok" if known else "bad", "text": f"{known} encontrado{'s' if known != 1 else ''}" if known else "Nenhum"}
        login = login if login["state"] == "ok" else {"state": "ok", "text": "Entrou"}
        if not known:
            out.update(state="bad", title="Esta conta GameForge não tem personagem no Ikariam",
                       next="Confira se o e-mail é o da conta que joga.", retry="optional")
        elif elsewhere:
            out.update(state="bad", title="Conta já em uso em outro cadastro", next="Os personagens ficaram pausados aqui.")
        else:
            out.update(state="ok", title="Conta pronta para jogar")
    else:
        if known and job.finished_at and now - job.finished_at > BAD_FOR:
            return None
        code = problem_code("\n".join(message for level, message in logs if level == "error") or text)
        title, step, retry = PROBLEMS[code]
        out.update(state="bad", code=code, title=title, next=step, retry=retry)
        if code in ROUTE_CODES:
            route = {"state": "bad", "text": "Sem proxy" if code == "no_proxy" else "Não respondeu"}
        elif code == "characters":
            login, people = {"state": "ok", "text": "Entrou"}, {"state": "bad", "text": "Não veio"}
        else:
            login = {"state": "bad", "text": "Não entrou"}
    out["can_retry"] = out["state"] in ("idle", "bad") and not out["pending"] and "outro cadastro" not in out["title"]
    out["steps"] = _steps(agent, route, login, people)
    return out


def _steps(agent, route, login, people) -> list[dict]:
    return [{"label": label, "icon": icon, **step} for label, icon, step in (
        ("Agente", "bi-hdd-network", agent), ("Rota", "bi-shield-check", route),
        ("Login no lobby", "bi-key", login), ("Personagens", "bi-people", people))]
