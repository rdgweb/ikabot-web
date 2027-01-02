"""One active target per character in a confirmed batch. Waiting targets own no ships."""
import json
import math
import unicodedata
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.accounts.services.agent_versions import parse_version
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job, Workflow
from apps.jobs.services.raid_ships import ACTIVE, _inputs, active_raids, ship_plan
from apps.espionage.services.travel import human


def capacities(ids):
    active = active_raids(ids)
    result = {}
    for ga, base, percent in AccountSnapshot.objects.filter(game_account_id__in=ids).values_list(
            "game_account_id", "base_snapshot", "game_account__raidfleetpolicy__distribution_percent"):
        raids = active.get(str(ga)) or [{"target": "new", "percent": percent}]
        plan = ship_plan(base or {}, raids)
        result[str(ga)] = plan["share"] * 500
    return result


LOADING = 45 * 60                             # from the arrival to the sailing back, and from home to the next departure


def trips_left(total, capacity, done=0, collected=0, limit=50):
    return min(math.ceil(max(0, total - collected) / capacity), max(0, limit - done)) if capacity and total else None


def estimate(total, trip, capacity, done=0, collected=0):
    if not capacity or not total:
        return "Sem estimativa de carga"
    remaining = math.ceil(max(0, total - collected) / capacity)
    count = trips_left(total, capacity, done, collected)
    duration = human(2 * count * trip) if trip and count else ""
    label = "1 viagem" if count == 1 else f"{count} viagens"
    if count < remaining:
        label += " (limite)"
    return label + (f" · {duration} navegando" if duration else "")


def target_item(row):
    t = row["target"]
    source = next(c for c in row["account"]["cities"] if c["city_id"] == row["source"])
    return {"city": str(t["city_id"]), "island": str(t["island_id"]), "owner": str(t["owner_id"] or ""),
            "name": t["name"] or str(t["city_id"]), "source": row["source"], "origin": source["city"],
            "total": t["total"], "trip": source["trip"]}


def reserve_workflow(ga, item):
    from apps.jobs.services.workflows import create_workflow
    wf = create_workflow(account=ga.account, node=ga.account.node, game_account=ga,
                         action_code=1008, status="waiting",
                         inputs={"city_id": item["city"], "city_name": item["name"]})
    item["workflow"] = str(wf.pk)
    return wf


def voyage(job, data, trip, now):
    """Where the current raid is: ``at`` goes from 0 (home port) to 100 (target), ``eta`` is when it gets there."""
    def number(key):
        try:
            return int(data.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    def place(share):
        return round(min(1, max(0, share)) * 100)

    phase = data.get("_phase") or "send"
    if data.get("_return_pending"):
        if data.get("_loading"):
            return {"stage": "loading", "label": "Carregando", "at": 100}
        eta = number("_return_eta")
        if eta > now and trip:
            return {"stage": "back", "label": "Voltando", "at": place((eta - now) / trip), "eta": eta}
        return {"stage": "back", "label": "Voltando", "at": 50}
    if phase == "check_battle":
        # The check is set for the arrival plus a margin; later checks are short battle cycles.
        eta = number("_poseidon_eta")
        if not eta and job.scheduled_for and trip and (job.scheduled_for - job.created_at).total_seconds() >= trip:
            eta = int(job.scheduled_for.timestamp()) - 120
        if eta > now and trip:
            return {"stage": "out", "label": "Indo", "at": place(1 - (eta - now) / trip), "eta": eta}
        return {"stage": "fight", "label": "No alvo", "at": 100}
    if phase == "wait_blockade":
        return {"stage": "fight", "label": "Abrindo o porto", "at": 100}
    if phase == "recall_fleet":
        return {"stage": "back", "label": "Recolhendo a frota", "at": 50}
    return {"stage": "port", "label": "No porto", "at": 0}


STAGE_ICONS = {"port": "bi-house-door-fill", "out": "bi-arrow-right", "fight": "bi-fire",
               "loading": "bi-box-seam-fill", "back": "bi-arrow-left"}


def edit_pending(job, data, city, action, to=None):
    queue = data["raid_queue"]
    i = next((i for i, item in enumerate(queue) if item["city"] == city), None)
    if i is None:
        return False
    if action == "remove":
        item = queue.pop(i)
        if item.get("workflow"):
            Workflow.objects.filter(pk=item["workflow"], game_account=job.game_account,
                                    root_job_id__isnull=True, status="waiting").update(
                status="cancelled", finished_at=timezone.now())
    else:
        if action == "move":
            index = int(to) if str(to).isdigit() else -1
        else:
            index = {"up": i - 1, "down": i + 1, "next": 0}[action]
        if not 0 <= index < len(queue):
            return False
        queue.insert(index, queue.pop(i))
    return True


def standalone_item(data, cities, names):
    target = str(data["target_city_id"])
    origin = str(data.get("_source_city_id") or data.get("source_city_id") or "")
    return {"city": target, "name": names.get(target) or f"Cidade {target}",
            "source": origin, "origin": cities.get(origin, origin)}


def attach_head(data):
    """Called only inside the locked confirmation, never while rendering the list."""
    data.update(raid_position=1, raid_queue=[])


def queue_errors(rows, organization, *, insert_next=False):
    ids = {r["account"]["ga_id"] for r in rows}
    errors = [f'{r["target"]["name"]} — {", ".join(r["missing"])}' for r in rows if r["missing"]]
    chars = GameAccount.objects.filter(account__organization=organization, pk__in=ids).select_related("account__node")
    if len(chars) != len(ids):
        errors.append("Personagem indisponível.")
    for ga in chars:
        if (parse_version(ga.account.node.agent_version) or ()) < (0, 10, 0):
            errors.append(f"{ga.name} precisa do agente 0.10.0 para executar em fila.")
    offsets = {}
    singles = {}
    for ga_id, raw in Job.objects.filter(game_account_id__in=ids, account__organization=organization,
            action_code=1008, status__in=ACTIVE).order_by("-created_at").values_list("game_account_id", "inputs_json"):
        data = _inputs(raw)
        if data.get("raid_position") and not data.get("_queue_successor"):
            offsets.setdefault(str(ga_id), data["raid_position"] + (0 if insert_next else len(data.get("raid_queue") or [])))
        elif data.get("target_city_id") and not data.get("_queue_successor"):
            singles[str(ga_id)] = singles.get(str(ga_id), 0) + 1
    for ga in chars:
        key = str(ga.pk)
        if key in singles and key not in offsets:
            if singles[key] > 1:
                errors.append(f"{ga.name} tem saques paralelos. Escolha qual inicia a fila em Alvos.")
            offsets[key] = 1
    for row in rows:
        row["position"] += offsets.get(row["account"]["ga_id"], 0)
    return errors


def queue_jobs(organization, server):
    return Job.objects.filter(account__organization=organization, game_account__server_id=server,
        action_code=1008, status__in=ACTIVE).select_related("game_account", "account", "node")


def queue_panel(jobs, stopped=()):
    """``stopped`` (N-473): [(job, inputs)] of the queues whose raid ended in an error."""
    from apps.espionage.services.sharing import readings
    from .raid_resume import why_stopped
    from .vacation import on_vacation
    heads = {}
    singles = {}
    for job in jobs:
        data = _inputs(job.inputs_json)
        if not data.get("target_city_id") or data.get("_queue_successor"):
            continue
        key = str(job.game_account_id)
        if data.get("raid_position"):
            heads.setdefault(key, (job, data))
        else:
            singles.setdefault(key, []).append((job, data))
    for key, candidates in singles.items():
        if key not in heads and len(candidates) == 1:
            heads[key] = candidates[0]
    extra = [(key, pair) for key, candidates in singles.items() if key not in heads for pair in candidates]
    halted = [(str(job.game_account_id), (job, data)) for job, data in stopped]
    if not heads and not extra and not halted:
        return []
    entries = [*heads.items(), *extra, *halted]
    capacity = capacities(list(set(heads) | set(singles) | {key for key, _ in halted}))
    cities, names = {}, {}
    unknown = [data["target_city_id"] for _, (_, data) in entries if not data.get("raid_target")]
    if unknown or any(data.get("_source_city_id") for _, (_, data) in entries):
        for pk, places in AccountSnapshot.objects.filter(game_account_id__in=capacity).values_list("game_account_id", "cities"):
            cities[str(pk)] = {str(c["id"]): c.get("name") for c in places or [] if c.get("id")}
    # Whose each city is and where, from its last reading: the job only keeps the city's name.
    first_job = entries[0][1][0]
    targets = {str(data["target_city_id"]) for _, (_, data) in entries}
    targets.update(str(item["city"]) for _, (_, data) in entries for item in data.get("raid_queue") or [])
    owners, coords = {}, {}
    for city, name, owner, x, y in readings(first_job.account.organization, first_job.game_account.server_id).filter(
            target_city_id__in=targets,
    ).order_by("created_at").values_list("target_city_id", "target_city_name", "target_owner", "target_x", "target_y"):
        if name:
            names[city] = name
        if owner:
            owners[city] = owner
        if x is not None and y is not None:
            coords[city] = f"{x}:{y}"
    away = on_vacation(first_job.account.organization, first_job.game_account.server_id, targets)
    panels = []
    now = timezone.now().timestamp()
    for number, (key, (job, data)) in enumerate(entries):
        halt = number >= len(entries) - len(halted)
        starts = None if halt or data.get("raid_paused") else now
        pos = data.get("raid_position") or 1
        trip_state = None
        first = data.get("raid_target") or standalone_item(data, cities.get(key, {}), names)
        actual = str(data.get("_source_city_id") or "")
        if actual and actual in cities.get(key, {}):
            first = {**first, "origin": cities[key][actual]}
        rows = []
        for idx, item in enumerate([first, *data.get("raid_queue", [])]):
            done = int(data.get("_trips_done", 0)) if not idx else 0
            collected = int(data.get("_looted_total", 0)) if not idx else 0
            trip = (data.get("_travel_seconds") if not idx else None) or item.get("trip")
            begins = starts if idx else None
            left = trips_left(item.get("total"), capacity.get(key), done, collected, 50 if idx else int(data.get("max_trips") or 50))
            city_away = str(item["city"]) in away
            if city_away and idx:
                left = 0                                         # on vacation now: the queue goes past it
            starts = starts + left * (2 * trip + LOADING) if starts and trip and left is not None else None
            if not idx:
                trip_state = voyage(job, data, trip, now)
                trip_state["icon"] = STAGE_ICONS[trip_state["stage"]]
                trip_state["rank"] = list(STAGE_ICONS).index(trip_state["stage"])
            city = str(item["city"])
            rows.append({**item, "owner": owners.get(city) or ("" if idx else data.get("target_owner") or ""), "coords": coords.get(city, ""),
                "position": pos + idx, "done": done, "collected": collected,
                "voyage": None if idx else trip_state, "vacation": city_away,
                "starts": datetime.fromtimestamp(begins, timezone.get_current_timezone()) if begins and not city_away else None,
                "looted_percent": min(100, round(100 * collected / item["total"])) if item.get("total") else 0,
                "workflow": item.get("workflow") if idx else str(job.workflow_id or ""),
                "estimate": estimate(item.get("total"), trip, capacity.get(key), done, collected)})
        panels.append({"job": job, "rows": rows, "current": rows[0], "waiting": rows[1:],
                       "ships": data.get("_transporters_sent"), "paused": data.get("raid_paused"), "skip": data.get("raid_skip"),
                       "stopped": why_stopped(job) if halt else "", "stopped_at": job.finished_at or job.updated_at if halt else None,
                       "nobody": halt and all(r["vacation"] for r in rows),
                       "single": not data.get("raid_position"), "parallel": key not in heads and not halt})
    # "Ícaro" goes with the I's, not after Z.
    return sorted(panels, key=lambda p: unicodedata.normalize("NFKD", p["job"].game_account.name.casefold()))


def queue_totals(panels):
    """How many characters are in each step, in the order of a trip."""
    count = {}
    for panel in panels:
        label = "Parada" if panel.get("stopped") else "Pausada" if panel["paused"] else panel["current"]["voyage"]["label"]
        count[label] = count.get(label, 0) + 1
    order = ["No porto", "Indo", "Abrindo o porto", "No alvo", "Carregando", "Voltando", "Recolhendo a frota", "Pausada", "Parada"]
    return [(label + "s" if label in ("Pausada", "Parada") and count[label] > 1 else label, count[label]) for label in order if label in count]


@transaction.atomic
def start_queues(rows, organization, *, insert_next=False):
    from apps.jobs.services.workflows import create_job_with_workflow
    from apps.telegram.api.webhook import _prepare_raid
    groups = {}
    for row in rows:
        groups.setdefault(row["account"]["ga_id"], []).append(target_item(row))
    locked = {str(g.pk): g for g in GameAccount.objects.select_for_update().filter(
        account__organization=organization, pk__in=groups).order_by("pk")}
    if len(locked) != len(groups):
        return [], ["Personagem indisponível."]
    heads = {}
    singles = {}
    for job in Job.objects.select_for_update().filter(game_account_id__in=groups, action_code=1008,
                                                      status__in=ACTIVE).order_by("pk"):
        key = str(job.game_account_id)
        data = _inputs(job.inputs_json)
        taken = {str(data.get("target_city_id")), *(t["city"] for t in data.get("raid_queue", []))}
        if any(t["city"] in taken for t in groups[key]):
            return [], ["Alvo já incluído. Atualize a lista."]
        if data.get("_queue_successor"):
            return [], ["A fila está avançando. Atualize e tente novamente."]
        if data.get("raid_position"):
            if key in heads or (job.status == "running" and not data.get("raid_queue")):
                return [], ["A fila está trocando de etapa. Atualize e tente novamente."]
            heads[key] = job, data
        elif data.get("target_city_id"):
            singles.setdefault(key, []).append((job, data))
    for key, candidates in singles.items():
        if key in heads:
            continue
        if len(candidates) != 1:
            return [], ["Há saques paralelos. Escolha qual inicia a fila em Alvos."]
        job, data = candidates[0]
        if job.status == "running":
            return [], ["Etapa em execução. Aguarde o próximo agendamento para incluir alvos."]
        attach_head(data)
        heads[key] = job, data
    created = []
    for key, targets in groups.items():
        ga = locked[key]
        for item in targets:
            reserve_workflow(ga, item)
        if key in heads:
            job, data = heads[key]
            queue = data.get("raid_queue", [])
            data["raid_queue"] = targets + queue if insert_next else queue + targets
            job.inputs_json = json.dumps(data)
            job.save(update_fields=["inputs_json"])
        else:
            first = targets[0]
            ok, prepared = _prepare_raid(first["city"], first["island"], key, first["source"])
            if not ok:
                transaction.set_rollback(True)
                return [], [prepared]
            try:
                job = create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node,
                    action_code=1008, inputs={**prepared[1], "raid_queue": targets[1:], "raid_position": 1,
                                              "raid_target": first},
                    explicit_workflow=Workflow.objects.get(pk=first["workflow"]), status="queued",
                    trigger_type="manual")
            except ValueError as exc:
                transaction.set_rollback(True)
                return [], [str(exc)]
        created.append(str(job.pk))
    return created, []


def _drop_reason(ga, item):
    """Why a confirmed city can no longer be raided ("" when it can). The stock reading may have expired while the
    queue worked: the target was already confirmed, and the raid stops by itself when the city has little left."""
    from .marks import friend_target
    from .targets import raid_targets
    if friend_target(ga, city_id=item["city"], owner_id=item["owner"]):
        return "o jogador é seu amigo"
    result = raid_targets(ga.account.organization, ga.server_id, min_total=0, city_ids=[item["city"]], expired=True)
    target = next((t for t in result["targets"] if str(t["city_id"]) == item["city"]), None)
    if not target:
        return "a cidade não existe mais" if item["city"] in result["gone"] else "sem relatório de estoque"
    if str(target["island_id"]) != item["island"] or str(target["owner_id"] or "") != item["owner"]:
        return "a cidade mudou de dono ou de ilha"
    if target["multi"]:
        return "jogador marcado como multi conta"
    if target["ignore_reasons"]:
        return "alvo ignorado"
    if target["vacation"]:
        return "o jogador está de férias"
    if not any(a["ga_id"] == str(ga.pk) and any(c["city_id"] == item["source"] for c in a["cities"])
               for a in target["accounts"]):
        return "a cidade de origem não está mais disponível"
    return ""


def advance(job, current):
    """Rebuild an order from the stored confirmation, never from the agent's proposed target. A city that can no
    longer be raided leaves the queue and the next one takes its place (N-403)."""
    from apps.jobs.models import JobLog
    from apps.telegram.api.webhook import _prepare_raid
    ga = job.game_account
    queue = list(current.get("raid_queue") or [])
    if not queue or not ga:
        raise ValueError("Fila sem próximo alvo.")
    position = current["raid_position"]
    while queue:
        item = queue.pop(0)
        position += 1
        reason, prepared = _drop_reason(ga, item), None
        if not reason:
            ok, prepared = _prepare_raid(item["city"], item["island"], str(ga.pk), item["source"])
            if not ok:
                raise ValueError(prepared)
            data = prepared[1]
            if current.get("raid_policy"):
                data["raid_policy"] = current["raid_policy"]
            return {**data, "raid_queue": queue, "raid_position": position, "raid_target": item}
        if item.get("workflow"):
            Workflow.objects.filter(pk=item["workflow"], game_account=ga, root_job_id__isnull=True,
                                    status="waiting").update(status="cancelled", finished_at=timezone.now())
        JobLog.objects.create(job=job, level="warn",
                              message=f"[Raid] {item.get('name') or item['city']} saiu da fila: {reason}.")
    raise ValueError("Fila encerrada: nenhum dos alvos restantes pode ser saqueado.")


def next_workflow(job, order):
    item = order["raid_target"]
    if not item.get("workflow"):  # queue confirmed on 0.31
        return reserve_workflow(job.game_account, item)
    wf = Workflow.objects.select_for_update().filter(pk=item["workflow"], game_account_id=job.game_account_id,
        account_id=job.account_id, status="waiting", root_job_id__isnull=True, archived_at__isnull=True).first()
    if not wf or str(_inputs(wf.scope_json).get("city_id")) != item["city"]:
        raise ValueError("O próximo workflow não está disponível. Confira a fila.")
    return wf
