"""Current game evidence, bounded background reads and explicit treaty operations."""
import json
import calendar
from collections import defaultdict
from datetime import timedelta
from itertools import combinations
from types import SimpleNamespace
from urllib.parse import urlparse

from django.db import transaction
from django.db.models import Max, OuterRef, Subquery
from django.utils import timezone

from apps.accounts.models import Account, GameAccount
from apps.accounts.world_names import is_graveyard
from apps.jobs.models import Job
from apps.jobs.services.eligibility import disabled_reason
from apps.jobs.services.workflows import create_job_with_workflow
from apps.manual_control.services import proxy_fingerprint

from .models import IPSharingPairResult

IP_FRESHNESS = timedelta(minutes=15)
ACTIVE_JOBS = ("queued", "scheduled", "running")
CLOSE_VERSION = (0, 6, 10)            # N-334: agents that close every missing pair in one job
OPEN_STATES = {"missing", "pending", "incoming"}


def version_at_least(node, minimum=(0, 2, 0)):
    try:
        value = tuple(int(n) for n in node.agent_version.split("."))
    except (ValueError, AttributeError):
        return False
    return value >= minimum


def accounts(everyone=False):
    """The characters that count for sharing today; `everyone` = of every organization (the platform's Proxies page)."""
    manager = GameAccount._base_manager if everyone else GameAccount.objects
    return manager.filter(active=True, blocked=False, account__active=True,
        account__node__active=True).select_related("account__node", "ip_sharing_snapshot").prefetch_related(
        "account__proxy_reservations__proxy_profile").order_by("server_id", "name", "pk")


def proxy_keys(ga):
    reservations = [r.proxy_profile for r in ga.account.proxy_reservations.all() if r.proxy_profile.active]
    if reservations:
        return {proxy_fingerprint(p.address, p.port) for p in reservations}
    value = ga.account.node.proxy.strip()
    if not value:
        return set()
    parsed = urlparse(value if "://" in value else "http://" + value)
    try:
        return {proxy_fingerprint(parsed.hostname or "", parsed.port or 0)}
    except ValueError:
        return set()


def observation(ga):
    snap = getattr(ga, "ip_sharing_snapshot", None)
    return snap if snap and snap.source_node_id == ga.account.node_id else None


def next_review(checked_at):
    month = checked_at.month + 6
    year = checked_at.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return checked_at.replace(year=year, month=month,
        day=min(checked_at.day, calendar.monthrange(year, month)[1]))


def fresh(snap):
    return bool(snap and next_review(snap.checked_at) > timezone.now())


def peer_of(ga, other):
    snap = observation(ga)
    if not fresh(snap):
        return None
    return next((p for p in snap.peers if p["name"].casefold() == other.name.casefold()), None)


def effective_ip(ga):
    snap = observation(ga)
    if not snap or not snap.exit_ip or snap.checked_at < timezone.now() - IP_FRESHNESS:
        return ""
    keys = proxy_keys(ga)
    if (snap.proxy_fingerprint and snap.proxy_fingerprint in keys) or (not snap.proxy_fingerprint and not keys):
        return str(snap.exit_ip)
    return ""


def latest_jobs(values):
    identifiers = GameAccount.objects.filter(pk__in=[ga.pk for ga in values]).annotate(last_id=Subquery(
        Job.objects.filter(game_account_id=OuterRef("pk"), action_code=32).order_by("-created_at", "-pk").values("pk")[:1]
    )).values_list("last_id", flat=True)
    return {str(j.game_account_id): j for j in Job.objects.filter(pk__in=identifiers)}


def job_inputs(job):
    try:
        return json.loads(job.inputs_json)
    except (ValueError, TypeError):
        return {}


def occupied():
    """N-334: game accounts an IP sharing job is working on now, every account of a close job included."""
    ids, logins = set(), set()
    for job in Job.objects.filter(action_code=32, status__in=ACTIVE_JOBS).only("game_account_id", "account_id", "inputs_json"):
        inputs = job_inputs(job)
        ids.add(str(job.game_account_id))
        ids.update(str(item.get("id")) for item in inputs.get("accounts") or [])
        if inputs.get("mode", "read") != "read":
            logins.add(str(job.account_id))
            logins.update(str(item.get("account_id")) for item in inputs.get("accounts") or [])
    return SimpleNamespace(accounts=ids, logins=logins)


def _proof(a, b):
    evidence = []
    for source, target in ((a, b), (b, a)):
        if not isinstance(source, GameAccount):
            continue
        snap = observation(source)
        if snap:
            peer = next((p for p in snap.peers if p["name"].casefold() == target.name.casefold()), None)
            evidence.append((snap.checked_at, source, target, peer, snap))
    evidence.sort(key=lambda e: e[0], reverse=True)
    return evidence


def pair_state(a, b):
    proof = _proof(a, b)
    if not proof or not fresh(proof[0][4]):
        return "unknown", "Sem confirmação recente", None
    _, source, target, peer, snap = proof[0]
    state = peer["state"] if peer else "missing"
    if len(proof) > 1 and fresh(proof[1][4]) and abs((proof[0][0]-proof[1][0]).total_seconds()) < 1:
        previous = proof[1][3]["state"] if proof[1][3] else "missing"
        if (state == "active") != (previous == "active"):
            return "conflict", "Atualização em andamento", None
    # Incoming and outgoing pending are the two sides of the same invitation.
    if state in {"incoming", "pending"}:
        incoming = next((p for p in proof if fresh(p[4]) and p[3] and p[3]["state"] == "incoming"), None)
        if incoming:
            return "incoming", "Pedido recebido", incoming[1]
    return state, {"active":"Acordo ativo", "missing":"Sem acordo", "pending":"Aguardando aceite"}.get(state, "Pedido recebido"), None


def playable(game_accounts):
    """N-281: accounts outside the graveyard worlds, where the game undoes treaties and refuses the reading."""
    values = list(game_accounts)
    graveyard = {server for server in {ga.server_id for ga in values} if is_graveyard(server)}
    return [ga for ga in values if ga.server_id not in graveyard]


def pairs(game_accounts):
    values = playable(game_accounts)
    groups, names, found = defaultdict(list), {}, {}
    owned = set(GameAccount.objects.filter(account__organization_id__in={g.account.organization_id for g in values},
        server_id__in={g.server_id for g in values}).values_list("server_id", "name")) if values else set()
    owned = {(server, name.casefold()) for server, name in owned}
    for ga in values:
        names[(ga.server_id, ga.name.casefold())] = ga
        if ga.server_id:
            groups[(ga.server_id, "node", ga.account.node_id)].append(ga)
        for key in proxy_keys(ga):
            if ga.server_id:
                groups[(ga.server_id, "proxy", key)].append(ga)
        ip = effective_ip(ga)
        if ip and ga.server_id:
            groups[(ga.server_id, "ip", ip)].append(ga)
    for (_, kind, _), members in groups.items():
        for a, b in combinations(members, 2):
            key = (a.server_id, *sorted((str(a.pk), str(b.pk))))
            found.setdefault(key, {"a":a, "b":b, "signals":set()})["signals"].add(kind)
    for a in values:
        snap = observation(a)
        for peer in snap.peers if snap else []:
            b = names.get((a.server_id, peer["name"].casefold()))
            if b and b.pk == a.pk:
                continue
            if b:
                key = (a.server_id, *sorted((str(a.pk), str(b.pk))))
            else:
                b = SimpleNamespace(name=peer["name"], pk=None, server_id=a.server_id, player_id=peer["player_id"],
                                    is_own=(a.server_id, peer["name"].casefold()) in owned)
                key = (a.server_id, str(a.pk), "external:" + peer["player_id"])
            found.setdefault(key, {"a":a, "b":b, "signals":set()})
    results = {}
    for item in IPSharingPairResult.objects.filter(game_account__in=values).order_by("finished_at"):
        results[frozenset((str(item.game_account_id), str(item.peer_id)))] = item
    for key, row in found.items():
        a, b = row["a"], row["b"]
        row["key"] = ":".join(key)
        row["server_id"] = a.server_id
        row["state"], row["label"], row["acceptor"] = pair_state(a, b)
        proof = _proof(a, b)
        row["checked_at"] = proof[0][0] if proof else None
        row["source"] = row["acceptor"] or (proof[0][1] if proof else a)
        row["other"] = b if row["source"].pk == a.pk else a
        peer = next((p for p in proof if p[1].pk == row["source"].pk), None)
        row["peer_id"] = peer[3]["player_id"] if peer and peer[3] else ""
        row["last_state"] = (proof[0][3]["state"] if proof[0][3] else "missing") if proof else ""
        row["last_label"] = {"active":"acordo ativo", "missing":"sem acordo", "incoming":"pedido recebido", "pending":"pedido enviado"}.get(row["last_state"], "")
        row["network_confirmed"] = "ip" in row["signals"]
        row["known"] = any(p[3] for p in proof)
        row["suggestion"] = not row["known"] and not row["network_confirmed"]
        row["category"] = ("active" if row["state"]=="active" else "pending" if row["state"] in {"incoming","pending"}
            else "attention" if row["network_confirmed"] and row["state"]=="missing" else "unknown")
        row["can_cancel"] = version_at_least(row["source"].account.node, (0, 3, 0))
        row["result"] = results.get(frozenset((str(a.pk), str(b.pk)))) if b.pk else None
    return sorted(found.values(), key=lambda r:(r["server_id"], r["a"].name.casefold(), r["b"].name.casefold()))


SEEN_DAYS = 90


def attach_clues(rows):
    """N-391: why a pair is listed. The same address really seen (with the last day both had used it) apart from what is
    only set up: the same proxy, the same agent."""
    from .models import ExitIPRecord

    wanted = {ga.pk for row in rows for ga in (row["a"], row["b"]) if ga.pk}
    used = defaultdict(dict)
    for ga_id, ip, last in ExitIPRecord.objects.filter(
            game_account_id__in=wanted, last_seen__gte=timezone.now() - timedelta(days=SEEN_DAYS)
            ).values_list("game_account_id", "ip", "last_seen"):
        used[ga_id][ip] = max(last, used[ga_id].get(ip, last))
    for row in rows:
        a, b = used.get(row["a"].pk, {}), used.get(row["b"].pk, {})
        seen = max((min(a[ip], b[ip]) for ip in a.keys() & b.keys()), default=None)
        if seen or "ip" in row["signals"]:
            row["clue"] = {"code": "ip", "label": "Mesmo IP visto", "at": seen or row["checked_at"]}
        elif "proxy" in row["signals"]:
            row["clue"] = {"code": "proxy", "label": "Mesmo proxy", "at": None}
        elif "node" in row["signals"]:
            row["clue"] = {"code": "node", "label": "Mesmo agente", "at": None}
        else:
            row["clue"] = None


def queue(ga_id, mode, target_id=None, user=None, peer_id=None):
    if mode not in {"read", "invite", "accept", "cancel", "decline"}:
        raise ValueError("Operação inválida.")
    with transaction.atomic():
        list(GameAccount.objects.select_for_update().filter(pk__in=[p for p in (ga_id, target_id) if p]).order_by("pk"))
        ga = GameAccount.objects.select_for_update().select_related("account__node", "ip_sharing_snapshot").get(pk=ga_id)
        reason = disabled_reason(ga.account, ga)
        if reason:
            raise ValueError(reason.capitalize() + ".")
        if is_graveyard(ga.server_id):
            raise ValueError("Esta conta está no cemitério do jogo: lá não há acordos para consultar.")
        minimum = (0, 3, 0) if mode in {"cancel","decline"} else (0, 2, 0)
        if not version_at_least(ga.account.node, minimum):
            raise ValueError("O agente desta conta precisa ser atualizado para esta ação.")
        if ga.login_blocked_until and ga.login_blocked_until > timezone.now():
            raise ValueError("O login desta conta está em espera. Nenhuma nova tentativa foi feita.")
        busy = occupied()
        if str(ga.pk) in busy.accounts:
            raise ValueError("Esta conta já está sendo atualizada.")
        if mode != "read" and str(ga.account_id) in busy.logins:
            raise ValueError("Outra operação de partilha deste login está em andamento. Aguarde a confirmação do jogo.")
        inputs = {"mode":mode}
        if mode != "read":
            snap = observation(ga)
            if not fresh(snap):
                raise ValueError("Estamos atualizando os acordos desta conta. Aguarde a confirmação do jogo.")
            other = None
            if target_id:
                other = GameAccount.objects.get(pk=target_id, server_id=ga.server_id)
                if other.pk==ga.pk or other.account.organization_id != ga.account.organization_id:
                    raise ValueError("Escolha outro jogador da mesma organização e servidor.")
                if str(other.pk) in busy.accounts:
                    raise ValueError("A outra conta já tem uma operação em andamento.")
            peer = next((p for p in snap.peers if p["player_id"]==str(peer_id)), None) if peer_id else None
            if mode == "invite":
                if not other or disabled_reason(other.account, other):
                    raise ValueError("Escolha uma conta ativa da mesma organização.")
                state, _, _ = pair_state(ga, other)
                if state != "missing":
                    raise ValueError("O estado mudou. Aguarde a próxima consulta ao jogo.")
                inputs["target_name"] = other.name
            else:
                if not peer and other:
                    peer = next((p for p in snap.peers if p["name"].casefold()==other.name.casefold()), None)
                expected = "active" if mode=="cancel" else "incoming"
                if not peer or peer["state"] != expected:
                    raise ValueError("Este acordo ou pedido não aparece mais nesse estado no jogo.")
                inputs.update(target_name=peer["name"], target_player_id=peer["player_id"])
        return create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node, action_code=32,
            inputs=inputs, status="queued", created_by=user)


def closable(rows):
    """N-334: pairs of the organization's own accounts that still miss an agreement in the same world.

    Same exit: the IP measured in the last 15 minutes or the same configured proxy. The IP reading expires
    quickly, the proxy doesn't; an agent in common alone is not enough.
    """
    return [r for r in rows if r["b"].pk and r["state"] in OPEN_STATES and r["signals"] & {"ip", "proxy"}]


def close(server_id, user):
    """One job per agent closes every missing pair of the world: invite, accept on the other side, read back."""
    values = [ga for ga in playable(accounts()) if ga.server_id == server_id]
    todo = closable(pairs(values))
    if not todo:
        raise ValueError("Não há acordos faltando neste mundo.")
    busy = occupied()
    if any(str(ga.pk) in busy.accounts or str(ga.account_id) in busy.logins for r in todo for ga in (r["a"], r["b"])):
        raise ValueError("Já há uma operação de partilha em andamento neste mundo. Aguarde a confirmação do jogo.")
    now, groups, skipped = timezone.now(), defaultdict(list), []
    for row in todo:
        source, other = row["source"], row["other"]
        problem = ""
        if source.account.node_id != other.account.node_id:
            problem = "as contas estão em agentes diferentes"
        elif not version_at_least(source.account.node, CLOSE_VERSION):
            problem = "o agente precisa ser atualizado"
        elif any(disabled_reason(ga.account, ga) for ga in (source, other)):
            problem = "uma das contas está desativada"
        elif any(ga.login_blocked_until and ga.login_blocked_until > now for ga in (source, other)):
            problem = "uma das contas está com o login em espera"
        if problem:
            skipped.append(f"{source.name} e {other.name}: {problem}")
        else:
            groups[source.account.node_id].append(row)
    created = 0
    for rows in groups.values():
        involved = {}
        for row in rows:
            for ga in (row["source"], row["other"]):
                involved[str(ga.pk)] = ga
        first = rows[0]["source"]
        inputs = {"mode": "close", "pairs": [[str(r["source"].pk), str(r["other"].pk)] for r in rows],
                  "accounts": [{"id": key, "name": ga.name, "account_id": str(ga.account_id)} for key, ga in involved.items()]}
        create_job_with_workflow(account=first.account, game_account=first, node=first.account.node, action_code=32,
            inputs=inputs, status="queued", created_by=user, timeout_sec=min(3600, max(1800, 90 * len(rows))))
        created += sum(1 for _ in rows)
    if not created:
        raise ValueError("Nenhum acordo pôde ser fechado agora: " + "; ".join(skipped) + ".")
    return created, skipped


def request_sync(values, user, force=False):
    values = playable(values)
    jobs, count = latest_jobs(values), 0
    now = timezone.now()
    # Discovery of a new character/lobby invalidates the review only in its world
    # and organization. Heartbeats can check this without opening the game.
    newest = {(row["account__organization_id"], row["server_id"]): row["created"]
        for row in accounts().filter(account__organization_id__in={ga.account.organization_id for ga in values},
            server_id__in={ga.server_id for ga in values}).order_by().values("account__organization_id", "server_id").annotate(created=Max("created_at"))}
    changed_targets = {(ga.server_id, job_inputs(jobs[str(ga.pk)]).get("target_name", "").casefold()): jobs[str(ga.pk)].finished_at
                       for ga in values if str(ga.pk) in jobs and jobs[str(ga.pk)].status == "finished"
                       and job_inputs(jobs[str(ga.pk)]).get("mode", "read") != "read"}
    busy = occupied().accounts
    for ga in values:
        node, snap, job = ga.account.node, observation(ga), jobs.get(str(ga.pk))
        if str(ga.pk) in busy:
            continue
        if not version_at_least(node) or not node.agent_last_seen_at or node.agent_last_seen_at < now-timedelta(minutes=3):
            continue
        if ga.login_blocked_until and ga.login_blocked_until > now:
            continue
        if job and job.status in ACTIVE_JOBS:
            continue
        changed_at = changed_targets.get((ga.server_id, ga.name.casefold()))
        uncertain_write = bool(job and job.status=="error" and job_inputs(job).get("mode", "read")!="read"
                               and (not snap or snap.checked_at < job.created_at))
        counterpart_not_checked = bool(changed_at and (not snap or snap.checked_at < changed_at)
            and not (job and job_inputs(job).get("mode", "read") == "read" and job.created_at >= changed_at))
        needs_confirmation = uncertain_write or counterpart_not_checked
        if job and job.created_at > now-timedelta(seconds=60) and not needs_confirmation:
            continue
        if not needs_confirmation:
            attempted_at = max([stamp for stamp in (snap.checked_at if snap else None,
                job.created_at if job and job_inputs(job).get("mode", "read") == "read" else None) if stamp], default=None)
            if force:
                if attempted_at and attempted_at > now-timedelta(seconds=30):
                    continue
            elif attempted_at and next_review(attempted_at) > now and newest.get(
                    (ga.account.organization_id, ga.server_id), attempted_at) <= attempted_at:
                continue
        try:
            queue(ga.pk, "read", user=user)
        except ValueError:
            continue
        count += 1
    return count


def sync_from_heartbeat(node):
    """Queue due reviews even with the page closed; never create/accept treaties."""
    return request_sync(accounts().filter(account__node=node, account__organization_id=node.organization_id), None)


def panel_context(user, organization):
    from apps.access_control.policy import allowed
    everyone = list(accounts())
    values = playable(everyone)
    kept = {ga.pk for ga in values}
    graveyard = [ga for ga in everyone if ga.pk not in kept]
    jobs = latest_jobs(values)
    rows, suggestions, waiting = [], [], []
    busy = False
    closing = {}                    # N-334: every account a close job holds, not only the one it runs on
    for job in Job.objects.filter(action_code=32, status__in=ACTIVE_JOBS, inputs_json__contains='"close"'):
        if job_inputs(job).get("mode") == "close":
            for item in job_inputs(job).get("accounts") or []:
                closing[str(item.get("id"))] = job
    for row in pairs(values):
        related = [jobs.get(str(ga.pk)) for ga in (row["a"], row["b"]) if ga.pk]
        def affects_pair(job):
            inputs = job_inputs(job)
            return inputs.get("mode", "read") == "read" or inputs.get("target_name", "").casefold() in {row["a"].name.casefold(), row["b"].name.casefold()}
        active = [j for j in related if j and j.status in ACTIVE_JOBS]
        operation = max(active, key=lambda j:(affects_pair(j), job_inputs(j).get("mode", "read") != "read", j.created_at), default=None)
        row["busy"] = bool(operation)
        row["operation_current"] = bool(operation and affects_pair(operation))
        row["failed"] = any(j and affects_pair(j) and j.status == "error" and (not row["checked_at"] or j.created_at > row["checked_at"]) for j in related)
        row["busy_label"] = {"cancel":"Desfazendo acordo", "decline":"Recusando pedido", "invite":"Enviando pedido",
            "accept":"Aceitando pedido"}.get(job_inputs(operation).get("mode") if operation else "", "Atualizando")
        if operation and operation.status in {"queued", "scheduled"}:
            row["busy_label"] = {"cancel":"Cancelamento na fila", "decline":"Recusa na fila", "invite":"Pedido na fila",
                                 "accept":"Aceite na fila"}.get(job_inputs(operation).get("mode"), "Consulta na fila")
        close_job = next((closing[str(ga.pk)] for ga in (row["a"], row["b"]) if ga.pk and str(ga.pk) in closing), None)
        if close_job:
            mine = {frozenset(pair) for pair in job_inputs(close_job).get("pairs") or []}
            row["busy"] = True
            row["operation_current"] = frozenset((str(row["a"].pk), str(row["b"].pk))) in mine
            row["busy_label"] = "Fechando acordo" if close_job.status == "running" else "Fechamento na fila"
        result = row.get("result")
        row["close_error"] = result.message if result and not result.ok and row["state"] != "active" else ""
        if row["busy"]:
            busy = True
        (suggestions if row["suggestion"] else rows).append(row)
    for ga in values:
        snap, job = observation(ga), jobs.get(str(ga.pk))
        reason, status = "", ""
        if not version_at_least(ga.account.node):
            reason, status = "Atualize o agente para consultar os acordos.", "upgrade"
        elif not ga.account.node.agent_last_seen_at or ga.account.node.agent_last_seen_at < timezone.now()-timedelta(minutes=3):
            reason, status = "O agente está desconectado.", "offline"
        elif ga.login_blocked_until and ga.login_blocked_until > timezone.now():
            reason, status = "Login temporariamente em espera.", "cooldown"
        elif job and job.status in ACTIVE_JOBS:
            reason, status, busy = ("Consultando o jogo em segundo plano." if job.status=="running" else "Consulta na fila do agente."), "loading", True
        elif job and job.status=="error" and (not snap or snap.checked_at < job.created_at):
            reason, status = "A última operação não foi concluída. A leitura anterior foi preservada.", "error"
        elif not fresh(snap):
            reason, status = ("A última consulta não foi concluída." if job and job.status=="error" else "Aguardando uma consulta ao jogo."), "error" if job and job.status=="error" else "waiting"
        if status:
            waiting.append({"account":ga, "status":status, "reason":reason, "checked_at":snap.checked_at if snap else None})
    attach_clues(rows + suggestions)
    counts = {key:sum(r["category"]==key for r in rows) for key in ("active","pending","attention")}
    worlds = defaultdict(lambda: {"count": 0, "busy": False})
    for row in closable(rows + suggestions):
        worlds[row["server_id"]]["count"] += 1
        worlds[row["server_id"]]["busy"] |= row["busy"]
    from apps.proxy.people import characters

    lobbies = set(Account.objects.values_list("pk", flat=True))
    people = [data for account_id, data in characters().items() if account_id in lobbies]
    outside = defaultdict(int)
    for data in people:
        for world in data["worlds"]:
            outside[world["server"]] += world["blocked"] + world["off"]
    scope = {"on": len(values), "worlds": sorted({ga.server_id for ga in values}),
             "off": [(server, count) for server, count in sorted(outside.items(), key=lambda i: -i[1]) if count]}
    scope["off_total"] = sum(count for _, count in scope["off"])
    closable_worlds = [{"server_id": server, **data} for server, data in sorted(worlds.items())]
    limited = any(item["status"] != "loading" for item in waiting)
    sync_label = ("Sincronização parcial" if any(fresh(observation(ga)) for ga in values) else "Aguardando sincronização") if limited else "Revisão semestral"
    metadata = {"busy":busy, "limited":limited, "label":sync_label, "counts":counts, "total":len(rows), "operations":[
        {"id":str(j.pk), "status":j.status, "mode":job_inputs(j).get("mode","read")}
        for j in jobs.values() if j.created_at > timezone.now()-timedelta(minutes=30)
    ]}
    return {"sharing_accounts":values, "sharing_rows":rows, "sharing_suggestions":suggestions, "sharing_waiting":waiting,
        "sharing_graveyard":graveyard, "sharing_closable":closable_worlds,
        "sharing_scope":scope, "sharing_counts":counts, "sharing_busy":busy, "can_manage_sharing":allowed(user,"organization.diplomacy.manage",organization),
        "sharing_old_agents":any(w["status"]=="upgrade" for w in waiting), "sharing_metadata":metadata}


def decorate_cards(cards):
    rows = pairs(list(accounts()))
    active, attention = defaultdict(set), set()
    for row in rows:
        if row["state"]=="active":
            for ga, peer in ((row["a"],row["b"]),(row["b"],row["a"])):
                if ga.pk:
                    active[str(ga.pk)].add(peer.name)
        elif row["state"]=="missing" and row["network_confirmed"]:
            attention.update(str(ga.pk) for ga in (row["a"],row["b"]) if ga.pk)
    for card in cards:
        identifier = str(card.get("game_account_id"))
        card["ip_sharing_names"] = sorted(active[identifier])
        card["ip_sharing_warning"] = identifier in attention
    return cards


def player_partners(organization, server_id, name):
    names = set()
    for row in pairs(accounts().filter(account__organization=organization, server_id=server_id)):
        if row["state"] != "active":
            continue
        if row["a"].name.casefold()==name.casefold():
            names.add(row["b"].name)
        elif row["b"].name.casefold()==name.casefold():
            names.add(row["a"].name)
    return sorted(names)
