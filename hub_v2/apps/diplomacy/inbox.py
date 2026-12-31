"""N-412: Diplomacia as a mailbox -- folders, messages read whole, answers, and friends as the address book.

The game shows one box where 9 of 10 entries are treaty offers. Here each entry is told apart by what it is for:
messages of players and circulars of the alliance are read; offers wait for an answer; the rest are notices.
"""
from __future__ import annotations

import random
import unicodedata
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone as utc

from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.jobs.services.eligibility import enabled_game_accounts, shown_records
from apps.piracy.flow import GAME_TZ

from .models import DiplomacyMessage as Message, DiplomacyReply as Reply, FriendsSnapshot

SEND = 31
READ = 30
FRESH = timedelta(minutes=5)         # read this recently: not read again
FRIENDS_AGENT = (0, 16, 0)          # the first agent that reads the friends
FULL_PAGE = 10                      # the game's box shows this many messages; with fewer, that is all there is
GAME_KEEPS = timedelta(days=7)      # and it erases what is older than this
PAGE = 40
ONLINE, OFFLINE, INACTIVE, VACATION, BANNED = "online", "offline", "inactive", "vacation", "banned"
ADDED = "added"                     # N-452: a friend put here by hand, whom no character has in the game

_ANSWERS = (("aceit", "accepted"), ("acept", "accepted"), ("accept", "accepted"), ("rejeit", "refused"), ("recus", "refused"),
            ("rechaz", "refused"), ("reject", "refused"), ("declin", "refused"), ("retir", "withdrawn"), ("withdr", "withdrawn"),
            ("cancel", "withdrawn"))
_OFFERS = ("oferec", "ofrec", "offer", "pedido", "solicit", "aplica", "applic", "candidatura", "request", "tratado", "treaty")
_TOPICS = (("treaty", ("tratado", "treaty", "cultura")), ("ip", ("partilha", "compartir", "sharing", " ip")),
           ("friend", ("amig", "friend")), ("alliance", ("candidatura", "aplica", "applic", "membro", "alian", "allian")))
TOPICS = {"treaty": ("Tratado cultural", "game/buildings/museum.png"), "ip": ("Partilha de IP", ""),
          "friend": ("Amizade", ""), "alliance": ("Aliança", "game/buildings/embassy.png"), "other": ("Pedido", "")}


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", (text or "").casefold()) if not unicodedata.combining(c)).strip()


def answer_of(subject: str) -> str:
    text = _plain(subject)
    return next((answer for start, answer in _ANSWERS if text.startswith(start)), "")


def topic_of(subject: str) -> str:
    text = " " + _plain(subject)
    return next((topic for topic, words in _TOPICS if any(w in text for w in words)), "other")


def kind_of(subject: str, has_actions: bool = False) -> str:
    """An unknown subject is a message: it shows up where people read, never hidden among notices."""
    text = _plain(subject)
    if has_actions:
        return Message.REQUEST
    if "circular" in text:
        return Message.CIRCULAR
    if answer_of(subject):
        return Message.NOTICE
    return Message.REQUEST if any(w in text for w in _OFFERS) else Message.MESSAGE


def game_time(text: str):
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d/%m/%y %H:%M", "%d.%m.%Y %H:%M"):
        try:
            return datetime.strptime((text or "").strip(), fmt).replace(tzinfo=GAME_TZ)
        except ValueError:
            continue
    return None


# ---- what the agent brings ------------------------------------------------------------------------------------------
def leave_inbox(ga, present: set[str]) -> None:
    """What the reading did not bring is out of the game's box; a full first page says nothing about the recent ones."""
    gone = Message._base_manager.filter(game_account=ga, in_inbox=True).exclude(game_msg_id__in=present)
    if len(present) >= FULL_PAGE:
        gone = gone.filter(created_at__lt=timezone.now() - GAME_KEEPS)
    gone.update(in_inbox=False)


def save_friends(ga, friends) -> None:
    if friends is not None:
        old = FriendsSnapshot._base_manager.filter(game_account=ga).values_list("friends", flat=True).first() or []
        if {str(f["id"]) for f in old} != {str(f["id"]) for f in friends}:
            from apps.worldintel.views import targets_changed
            targets_changed(ga.account.organization)        # a friend leaves the targets at once, not when the list expires
        FriendsSnapshot._base_manager.update_or_create(
            game_account=ga, defaults={"friends": [dict(f) for f in friends], "read_at": timezone.now()})


# ---- sending ----------------------------------------------------------------------------------------------------------
def keep_reply(ga, player_id, name: str, content: str, job, user=None) -> Reply:
    return Reply._base_manager.create(game_account=ga, player_id=str(player_id), player_name=name or "", content=content,
                                      job_id=job.pk, sent_by=user)


def send(ga, player_id: str, content: str, user, reply_to: str = "") -> Reply:
    """One text to one player, by the job queue. ValueError: why it was not queued."""
    from apps.jobs.services.workflows import create_job_with_workflow

    content = (content or "").strip()
    if not content:
        raise ValueError("Escreva a mensagem.")
    if not str(player_id).isdigit():
        raise ValueError("O jogo não informou como responder a este jogador.")
    if Reply._base_manager.filter(game_account=ga, player_id=player_id, content=content,
                                  created_at__gte=timezone.now() - timedelta(minutes=2)).exists():
        raise ValueError("Esta mensagem já foi enviada agora há pouco.")
    inputs = {"receiver_id": int(player_id), "msg_type": 50, "content": content}
    if str(reply_to).isdigit():
        inputs["reply_to"] = int(reply_to)
    job = create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node, action_code=SEND, inputs=inputs,
                                   status="queued", created_by=user)
    return keep_reply(ga, player_id, player_name(ga, player_id), content, job, user)


def settle(replies: list[Reply]) -> None:
    """The state of each text still waiting, from its job."""
    from apps.jobs.models import Job

    waiting = [r for r in replies if r.state == Reply.QUEUED]
    if not waiting:
        return
    status = {j.pk: j.status for j in Job._base_manager.filter(pk__in=[r.job_id for r in waiting]).only("status")}
    for r in waiting:
        new = {"finished": Reply.SENT, "error": Reply.FAILED, "cancelled": Reply.FAILED}.get(status.get(r.job_id))
        if new is None and r.job_id not in status:
            new = Reply.UNKNOWN                             # the job was deleted before anybody looked
        if new:
            r.state = new
            r.save(update_fields=["state", "updated_at"])


def of(chosen: str) -> Q:
    """The rows of what the selector says: a character (its id) or a whole world (its server); "" is everything."""
    if not chosen:
        return Q()
    try:
        return Q(game_account_id=uuid.UUID(chosen))
    except ValueError:
        return Q(game_account__server_id=chosen)


def worlds(accounts) -> list[dict]:
    """The characters by world, for the selector."""
    found: dict = {}
    for ga in accounts:
        found.setdefault(ga.server_id, []).append(ga)
    return [{"server": server, "accounts": found[server]} for server in sorted(found, key=lambda s: (-len(found[s]), s))]


# ---- the mailbox ------------------------------------------------------------------------------------------------------
def _shown():
    return Message.objects.filter(shown_records()).select_related("game_account")


_OPEN = (Q(kind=Message.REQUEST, in_inbox=True) & ~Q(status__in=("action_taken", "replied")) & ~Q(actions_json__in=("", "[]")))
FOLDERS = OrderedDict([                              # key: (label, icon, what is in it)
    ("entrada", ("Recebidas", "bi-inbox", Q(archived=False) & (Q(kind__in=(Message.MESSAGE, Message.CIRCULAR)) | _OPEN))),
    ("pedidos", ("Pedidos", "bi-hourglass-split", Q(archived=False) & _OPEN)),
    ("alianca", ("Aliança", "bi-megaphone", Q(archived=False, kind=Message.CIRCULAR))),
    ("enviadas", ("Enviadas", "bi-send", None)),
    ("avisos", ("Avisos", "bi-bell", Q(archived=False) & (Q(kind=Message.NOTICE) | (Q(kind=Message.REQUEST) & ~_OPEN)))),
    ("arquivadas", ("Arquivo", "bi-archive", Q(archived=True))),
])


def folder_counts(account: str = "") -> dict:
    """What waits in each folder: unread ones, and requests with no answer yet."""
    rows = Message.objects.filter(shown_records())
    rows = rows.filter(of(account))
    unread = {key: _distinct(rows.filter(FOLDERS[key][2], status="new")) for key in ("entrada", "alianca")}
    return {**unread, "pedidos": rows.filter(FOLDERS["pedidos"][2]).count()}


def _distinct(rows) -> int:
    return rows.values("sender", "game_date", "subject", "body").distinct().count()


def _decorate(m) -> None:
    m.at = m.sent_at or m.created_at
    m.topic = topic_of(m.subject) if m.kind in (Message.REQUEST, Message.NOTICE) else ""
    m.topic_label, m.image = TOPICS[m.topic] if m.topic else ("", "")
    m.open_request = m.kind == Message.REQUEST and m.in_inbox and m.has_actions and m.status not in ("action_taken", "replied")
    m.note = _note(m)
    m.title = _title(m)
    m.preview = m.note if m.topic else ""


def _title(m) -> str:
    """The line a person reads: the game's subject says only "Mensagem", and offers start in the middle of a sentence."""
    if m.kind in (Message.MESSAGE, Message.CIRCULAR):
        return " ".join(m.body.split()) or m.subject or "Sem texto"
    if m.kind == Message.REQUEST:
        return {"treaty": "Oferece um tratado cultural", "ip": "Oferece partilha de IP", "friend": "Pediu amizade",
                "alliance": "Quer entrar na aliança"}.get(m.topic, m.subject)
    verb = {"accepted": "Aceitou", "refused": "Recusou", "withdrawn": "Retirou"}.get(answer_of(m.subject))
    what = {"treaty": "o tratado cultural", "ip": "a partilha de IP", "friend": "a amizade", "alliance": "a candidatura"}.get(m.topic)
    return f"{verb} {what}" if verb and what else m.subject


def _note(m) -> str:
    """What the player wrote along with an offer or an answer: the game puts it after "enviou a mensagem:"."""
    _, sep, text = m.body.partition("mensagem:")
    return text.strip(" :\n") if sep else ""


def mailbox(folder: str, account: str = "", text: str = "", unread: bool = False, page: int = 1) -> dict:
    """One page of a folder, newest first. The same text received by several characters is one line."""
    start = (page - 1) * PAGE
    if folder == "enviadas":
        rows = Reply.objects.filter(shown_records()).select_related("game_account").order_by("-created_at")
        rows = rows.filter(of(account))
        if text:
            rows = rows.filter(Q(player_name__icontains=text) | Q(content__icontains=text))
        found = list(rows[start:start + PAGE + 1])
        settle(found)
        return {"rows": [{"id": f"e-{r.pk}", "who": r.player_name or r.player_id, "preview": "",
                          "at": r.created_at, "accounts": [r.game_account], "unread": False, "state": r.state, "ids": []} for r in found[:PAGE]],
                "more": len(found) > PAGE}
    rows = _shown().filter(FOLDERS[folder][2]).order_by("-sent_at", "-created_at")
    rows = rows.filter(of(account))
    if text:
        rows = rows.filter(Q(sender__icontains=text) | Q(body__icontains=text))
    if unread:
        rows = rows.filter(status="new")
    found, lines = list(rows[start:start + PAGE + 1]), OrderedDict()
    for m in found[:PAGE]:
        _decorate(m)
        line = lines.setdefault((m.game_account.server_id, m.sender, m.game_date, m.subject, m.body) if m.kind == Message.CIRCULAR else m.pk, {
            "id": str(m.pk), "who": m.sender or "Ikariam", "title": m.title, "preview": "" if m.preview == m.title else m.preview, "at": m.at,
            "accounts": [], "unread": False, "ids": [], "message": m, "ask": m.open_request})
        line["accounts"].append(m.game_account)
        line["ids"].append(str(m.pk))
        line["unread"] = line["unread"] or m.status == "new"
    return {"rows": list(lines.values()), "more": len(found) > PAGE}


def open_message(pk) -> dict | None:
    """The whole message, who got it, and what else was exchanged with that player. Opening it marks it read."""
    m = _shown().filter(pk=pk).first()
    if m is None:
        return None
    _decorate(m)
    copies = [m]
    if m.kind == Message.CIRCULAR:
        copies = list(_shown().filter(kind=m.kind, sender=m.sender, game_date=m.game_date, body=m.body, game_account__server_id=m.game_account.server_id))
    Message.objects.filter(pk__in=[c.pk for c in copies], status="new").update(status="read")
    player = _player_id(m)
    return {"message": m, "accounts": [c.game_account for c in copies], "ids": [str(c.pk) for c in copies], "player_id": player,
            "account": m.game_account, "who": m.sender, "thread": thread(m.game_account, player, m.sender, m),
            "can_reply": bool(player)}


def open_reply(pk) -> dict | None:
    r = Reply.objects.filter(shown_records(), pk=pk).select_related("game_account").first()
    if r is None:
        return None
    settle([r])
    return {"reply": r, "account": r.game_account, "accounts": [r.game_account], "who": r.player_name or r.player_id, "player_id": r.player_id,
            "thread": thread(r.game_account, r.player_id, r.player_name, r), "can_reply": True, "ids": []}


def _player_id(m) -> str:
    """Offers carry the player in their buttons; plain messages, in the reply link."""
    return m.receiver_id or next((str(a.get("receiver_id")) for a in m.actions if a.get("receiver_id")), "")


def thread(ga, player_id: str, name: str, opened) -> list[dict]:
    """The talk between this character and this player, oldest first, with the open message marked."""
    items = []
    if not isinstance(opened, Reply) and opened.kind != Message.MESSAGE:
        items.append({"at": opened.at, "text": opened.body, "mine": False, "message": opened, "now": True})
    if isinstance(opened, Reply) or opened.kind != Message.CIRCULAR:
        who = Q(sender=name) if name else Q(pk=None)
        if player_id:
            who |= Q(receiver_id=player_id)
        items += [{"at": m.sent_at or m.created_at, "text": m.body or m.subject, "mine": False, "now": m.pk == opened.pk}
                  for m in _shown().filter(who, game_account=ga, kind=Message.MESSAGE).order_by("-sent_at")[:50]]
        replies = list(Reply.objects.filter(game_account=ga, player_id=player_id).order_by("-created_at")[:50]) if player_id else []
        settle(replies)
        items += [{"at": r.created_at, "text": r.content, "mine": True, "reply": r, "now": r.pk == opened.pk} for r in replies]
    return sorted(items, key=lambda i: i["at"])


def find_players(ga, text: str, limit: int = 8) -> list[dict]:
    """Who a new message can go to: the character's friends first, then the newest reading of the world."""
    from apps.worldintel.models import WorldDumpPlayer
    from apps.worldintel.services.shared_map import newest

    wanted, found = _plain(text), OrderedDict()
    shot = FriendsSnapshot.objects.filter(game_account=ga).first()
    for f in shot.friends if shot else ():
        if wanted in _plain(f.get("name")):
            found[str(f["id"])] = {"id": str(f["id"]), "name": f["name"], "ally": f.get("ally", ""), "friend": True}
    dump = newest(ga.account.organization, ga.server_id)
    if dump and len(wanted) >= 2:
        for p in WorldDumpPlayer.objects.filter(dump=dump, owner_name__icontains=text.strip()).order_by("owner_name")[:limit]:
            found.setdefault(p.owner_id, {"id": p.owner_id, "name": p.owner_name, "ally": p.ally_tag, "friend": False})
    return list(found.values())[:limit]


def player_name(ga, player_id: str) -> str:
    """The name of a player the hub knows of in this world; "" when nobody told it."""
    from apps.worldintel.models import WorldDumpPlayer

    known = (Message.objects.filter(game_account=ga, receiver_id=player_id).exclude(sender="").order_by("-created_at")
             .values_list("sender", flat=True).first())
    if known:
        return known
    for snapshot in FriendsSnapshot.objects.filter(game_account__server_id=ga.server_id):
        for friend in snapshot.friends:
            if str(friend.get("id")) == str(player_id):
                return friend.get("name") or ""
    return (WorldDumpPlayer.objects.filter(owner_id=player_id, dump__game_account__server_id=ga.server_id)
            .order_by("-dump__captured_at").values_list("owner_name", flat=True).first() or "")


def act(pks: list[str], op: str) -> tuple[int, list[str]]:
    """Archive, bring back, mark, or answer requests. (how many, why the others were not)"""
    from apps.telegram.api.webhook import _create_diplomacy_send_job_from_uuid

    rows = Message.objects.filter(shown_records(), pk__in=pks)
    change = {"archive": {"archived": True}, "unarchive": {"archived": False}, "read": {"status": "read"}, "unread": {"status": "new"}}.get(op)
    if change:
        if op in ("read", "unread"):
            rows = rows.filter(status__in=("new", "notified", "read"))      # an answered one keeps saying so
        return rows.update(**change), []
    if op not in ("accept", "decline"):
        raise ValueError("Ação inválida.")
    done, refused = 0, []
    for m in rows.filter(_OPEN):
        ok, error = _create_diplomacy_send_job_from_uuid(str(m.pk), "yes" if op == "accept" else "no", "")
        if ok:
            Message.objects.filter(pk=m.pk).update(status="action_taken")
            done += 1
        else:
            refused.append(error)
    return done, refused


# ---- friends ----------------------------------------------------------------------------------------------------------
def _friend_state(f: dict) -> str:
    if f.get("banned"):
        return BANNED
    if f.get("vacation"):
        return VACATION
    if f.get("inactive") or f.get("state") == 4:
        return INACTIVE
    return ONLINE if f.get("state") == 1 else OFFLINE


def friends(organization, account: str = "", state: str = "", text: str = "") -> dict:
    """One card per player, with the characters that have that player as a friend."""
    accounts = list(GameAccount.objects.filter(enabled_game_accounts()).order_by("name"))
    shots = {s.game_account_id: s for s in FriendsSnapshot.objects.filter(game_account__in=accounts)}
    own = {(ga.server_id, ga.name.casefold()) for ga in accounts}
    people: dict = {}
    for ga in accounts:
        shot = shots.get(ga.pk)
        for f in shot.friends if shot else ():
            p = people.setdefault((ga.server_id, str(f["id"])), {"id": str(f["id"]), "server": ga.server_id, "of": [], "read_at": None})
            p["of"].append(ga)
            if p["read_at"] is None or shot.read_at > p["read_at"]:       # the newest reading says how the player is
                last = int(f.get("last_click") or 0)
                p.update(name=f.get("name") or "", ally=f.get("ally") or "", state=_friend_state(f), read_at=shot.read_at,
                         last_click=datetime.fromtimestamp(last, utc.utc) if last else None)
    for mark in _added(organization, {ga.server_id for ga in accounts}):
        p = next((p for key, p in people.items() if key[0] == mark.server_id and (key[1] == mark.owner_id
                  or p["name"].casefold() == mark.owner_name.casefold())), None)
        if p is None:                                                # not a friend in the game: nothing says if it is online
            p = people[(mark.server_id, mark.owner_id or f"+{mark.pk}")] = {
                "id": mark.owner_id, "server": mark.server_id, "of": [], "read_at": None, "name": mark.owner_name, "ally": "",
                "state": ADDED, "last_click": None}
        p["added"] = mark.pk
    partners = _partners()
    for p in people.values():
        p["own"] = (p["server"], p["name"].casefold()) in own
        p["sharing"] = partners.get((p["server"], p["name"].casefold()), [])
    everyone = [p for p in people.values() if not account or p["server"] == account or (p.get("added") and not p["of"] and account in {str(ga.pk) for ga in accounts if ga.server_id == p["server"]}) or any(str(ga.pk) == account for ga in p["of"])]
    counts = {s: sum(p["state"] == s for p in everyone) for s in (ONLINE, OFFLINE, INACTIVE, VACATION, BANNED)}
    _places(everyone)
    counts["all"], counts[ADDED] = len(everyone), sum(bool(p.get("added")) for p in everyone)
    shown = [p for p in everyone if (not state or p["state"] == state or (state == ADDED and p.get("added")))
             and (not text or _plain(text) in _plain(f"{p['name']} {p['ally']}"))]
    rank = {ONLINE: 0, OFFLINE: 1, VACATION: 2, ADDED: 3, INACTIVE: 4, BANNED: 5}
    shown.sort(key=lambda p: (rank[p["state"]], -(p["last_click"].timestamp() if p["last_click"] else 0), p["name"].casefold()))
    # a player exists in one world only: the same name in two worlds is two people
    blocks = [{"server": server, "friends": [p for p in shown if p["server"] == server]} for server in [w["server"] for w in worlds(accounts)] if any(p["server"] == server for p in shown)]
    for b in blocks:
        b["online"] = sum(p["state"] == ONLINE for p in b["friends"])
    allied = friend_alliances(organization, [w["server"] for w in worlds(accounts) if not account or account == w["server"]
                                             or any(str(ga.pk) == account for ga in w["accounts"])])
    return {"friends": shown, "blocks": blocks, "alliances": [a for a in allied if not text or _plain(text) in fold(a["tag"])], "counts": counts, "read_at": max((s.read_at for s in shots.values()), default=None),
            "missing": [ga for ga in accounts if ga.pk not in shots and (not account or account in (str(ga.pk), ga.server_id))]}


def _partners() -> dict:
    """{(world, name): our characters with an active IP sharing agreement with that player}"""
    from . import sharing

    found: dict = {}
    for row in sharing.pairs(list(sharing.accounts())):
        if row["state"] == "active":
            for one, other in ((row["a"], row["b"]), (row["b"], row["a"])):
                if getattr(one, "pk", None):
                    found.setdefault((row["server_id"], (other.name or "").casefold()), []).append(one.name)
    return found


def _places(people: list[dict]) -> None:
    """The cities of each friend in the newest world reading."""
    from apps.worldintel.models import WorldDumpCity
    from apps.worldintel.services.shared_map import in_use

    for p in people:
        p["cities"] = []
    for server in {p["server"] for p in people}:
        here = {p["id"]: p for p in people if p["server"] == server}
        dump = in_use(server)
        if dump:
            for c in WorldDumpCity.objects.filter(dump=dump, owner_id__in=list(here)).select_related("island").order_by("-level"):
                here[c.owner_id]["cities"].append({"name": c.name, "x": c.island.x, "y": c.island.y, "level": c.level})
                if here[c.owner_id]["state"] == ADDED:
                    here[c.owner_id]["ally"] = c.ally_tag


def _added(organization, servers) -> list:
    from apps.worldintel.models import PlayerMark

    if organization is None:
        return []
    return list(PlayerMark._base_manager.filter(organization=organization, kind=PlayerMark.KIND_FRIEND, server_id__in=servers))


def fold(text: str) -> str:
    """The tag as a person types it: the letters that alliances borrow count as the ones they look like."""
    return _plain(text).translate(str.maketrans({"đ": "d", "ð": "d", "ø": "o", "ł": "l", "σ": "e", "α": "a", "ο": "o", "ν": "v", "ħ": "h", "ŧ": "t"}))


def tags_of(dump) -> dict:
    """{tag: how many players} of the alliances of a map."""
    from django.core.cache import cache
    from django.db.models import Count
    from apps.worldintel.models import WorldDumpCity

    if dump is None:
        return {}
    key = f"friend-tags:{dump.pk}"
    found = cache.get(key)
    if found is None:
        found = dict(WorldDumpCity._base_manager.filter(dump=dump).exclude(ally_tag="").order_by().values("ally_tag")
                     .annotate(n=Count("owner_name", distinct=True)).values_list("ally_tag", "n"))
        cache.set(key, found, 10 * 60)
    return found


def friend_alliances(organization, servers) -> list[dict]:
    """N-453: the alliances added as friends, with how many players each has in the newest map."""
    from apps.worldintel.models import PlayerMark
    from apps.worldintel.services.shared_map import newest

    if organization is None:
        return []
    rows = list(PlayerMark._base_manager.filter(organization=organization, kind=PlayerMark.KIND_FRIEND_TAG, server_id__in=servers))
    sizes = {s: tags_of(newest(organization, s)) for s in {r.server_id for r in rows}}
    return [{"pk": r.pk, "tag": r.owner_name, "server": r.server_id, "n": sizes[r.server_id].get(r.owner_name, 0)} for r in rows]


def search_people(organization, server: str, text: str, limit: int = 8) -> dict:
    """N-452: who can be added by hand. One name (or a part of it), or several whole names parted by comma or line:
    {"people", "missing": names nobody has, "ours": the organization's own accounts, "several"}."""
    from apps.worldintel.models import WorldDumpPlayer
    from apps.worldintel.services.marks import friends as all_friends, is_marked
    from apps.worldintel.services.shared_map import newest

    names = [n.strip() for n in text.replace("\n", ",").split(",") if n.strip()][:60]
    dump = newest(organization, server) if names else None
    if dump is None:
        return {"people": [], "missing": names, "several": len(names) > 1, "tags": []}
    rows = WorldDumpPlayer._base_manager.filter(dump=dump).exclude(owner_id="").order_by("owner_name")
    if len(names) > 1:
        wanted = Q()
        for n in names:
            wanted |= Q(owner_name__iexact=n)
        rows = list(rows.filter(wanted))
        there = {r.owner_name.casefold() for r in rows}
        missing = [n for n in names if n.casefold() not in there]
    else:
        rows, missing = list(rows.filter(owner_name__icontains=names[0])[:limit + 20]) if len(names[0]) > 1 else [], []
        rows.sort(key=lambda r: (r.owner_name.casefold() != names[0].casefold(), r.owner_name.casefold()))
    mates = all_friends(organization, server)
    own = {n.casefold() for n in GameAccount._base_manager.filter(account__organization=organization, server_id=server).values_list("name", flat=True)}
    people = [{"id": r.owner_id, "name": r.owner_name, "ally": r.ally_tag, "friend": is_marked(r.owner_id, r.owner_name, mates)}
              for r in rows if r.owner_name.casefold() not in own]
    return {"people": people if len(names) > 1 else people[:limit], "missing": missing, "several": len(names) > 1,
            "ours": [r.owner_name for r in rows if r.owner_name.casefold() in own],
            "tags": search_tags(organization, server, dump, names[0]) if len(names) == 1 else []}


def search_tags(organization, server: str, dump, text: str, limit: int = 4) -> list[dict]:
    """The alliances whose tag looks like the text, the most alike and the largest first."""
    from apps.worldintel.models import PlayerMark
    from apps.worldintel.services.marks import marks_of

    wanted = fold(text)
    if len(wanted) < 2:
        return []
    added = set(marks_of(organization, server, PlayerMark.KIND_FRIEND_TAG).values_list("owner_name", flat=True))
    found = [{"tag": tag, "n": n, "friend": tag in added} for tag, n in tags_of(dump).items() if wanted in fold(tag)]
    return sorted(found, key=lambda t: (fold(t["tag"]).strip("-_.*[]() ") != wanted, -t["n"], t["tag"]))[:limit]


# ---- reading now -----------------------------------------------------------------------------------------------------
def _reading_jobs():
    from apps.jobs.models import Job

    return Job.objects.filter(action_code=READ, status__in=("queued", "scheduled", "running"))


def reading() -> int:
    """How many characters are about to be read or being read now (a recurring reading that waits its hour is not)."""
    soon = timezone.now() + timedelta(minutes=30)
    return sum(1 for status, at, raw in _reading_jobs().values_list("status", "scheduled_for", "inputs_json")
               if status != "scheduled" or ('"once"' in (raw or "") and at and at <= soon))


def refresh(chosen: str, user) -> dict:
    """"Atualizar agora": the reading each character already has comes forward; without one, a single reading is made.
    Logins are spread out. Returns how many were asked, already fresh, with an old agent, and unavailable."""
    from apps.game.models import AccountSnapshot
    from apps.jobs.services.workflows import create_job_with_workflow

    from .sharing import version_at_least

    now, out, line = timezone.now(), {"asked": 0, "fresh": 0, "old": 0, "away": 0}, {}
    values = [ga for ga in GameAccount.objects.filter(enabled_game_accounts()).select_related("account__node").order_by("name")
              if not chosen or chosen in (str(ga.pk), ga.server_id)]
    read = dict(FriendsSnapshot.objects.filter(game_account__in=values).values_list("game_account_id", "read_at"))
    jobs = {j.game_account_id: j for j in _reading_jobs().filter(game_account__in=values)}
    cities = dict(AccountSnapshot.objects.filter(game_account__in=values).values_list("game_account_id", "cities"))
    for ga in values:
        node, job = ga.account.node, jobs.get(ga.pk)
        city = next((str(c["id"]) for c in cities.get(ga.pk) or [] if isinstance(c, dict) and c.get("id")), "")
        if ga.pk in read and read[ga.pk] > now - FRESH or (job and job.status != "scheduled"):
            out["fresh"] += 1
        elif not node or not node.agent_last_seen_at or node.agent_last_seen_at < now - timedelta(minutes=3) or (
                ga.login_blocked_until and ga.login_blocked_until > now) or not (city or job):
            out["away"] += 1
        elif not version_at_least(node, FRIENDS_AGENT):
            out["old"] += 1
        else:
            line[node.pk] = at = line.get(node.pk, now) + timedelta(seconds=random.randint(8, 25))
            if job:
                Job = type(job)
                Job.objects.filter(pk=job.pk, status="scheduled", scheduled_for__gt=at).update(scheduled_for=at)
            else:
                create_job_with_workflow(account=ga.account, game_account=ga, node=node, action_code=READ, status="scheduled",
                                         inputs={"city_id": city, "interval_minutes": 60, "notify_telegram": False, "once": True},
                                         scheduled_for=at, created_by=user)
            out["asked"] += 1
    return out
