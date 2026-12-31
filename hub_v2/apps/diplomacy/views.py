"""
Diplomacy views — the mailbox, the friends and the IP sharing agreements.
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views import View

from apps.accounts.models import GameAccount
from apps.jobs.services.eligibility import enabled_game_accounts

from . import inbox


def _toast(response, message: str, kind: str = "success", **events):
    response["HX-Trigger"] = json.dumps({"toast": {"type": kind, "message": message}, **events})
    return response


def _accounts():
    return GameAccount.objects.filter(enabled_game_accounts()).order_by("name")


def _can_manage(request) -> bool:
    from apps.access_control.policy import allowed
    return allowed(request.user, "organization.diplomacy.manage", request.organization)


class MailboxView(LoginRequiredMixin, View):
    """N-412: the mailbox. `part`: "" the page, "list" the middle column, "pane" the open message."""
    part = ""

    def get(self, request):
        folder = request.GET.get("pasta") if request.GET.get("pasta") in inbox.FOLDERS else "entrada"
        accounts = list(_accounts())
        account = request.GET.get("conta", "")
        account = account if any(account in (str(ga.pk), ga.server_id) for ga in accounts) else ""
        worlds = inbox.worlds(accounts)
        page = max(1, int(request.GET["p"])) if request.GET.get("p", "").isdigit() else 1
        text, unread = request.GET.get("q", "").strip()[:80], request.GET.get("novas") == "1"
        keep = {k: v for k, v in (("pasta", folder if folder != "entrada" else ""), ("conta", account), ("q", text), ("novas", "1" if unread else "")) if v}
        ctx = {"folder": folder, "folder_label": inbox.FOLDERS[folder][0], "account": account, "accounts": accounts, "worlds": worlds, "text": text, "unread": unread,
               "page": page, "query": urlencode(keep), "can_manage": _can_manage(request), "active": "mail"}
        if self.part != "list":
            ctx["pane"] = pane(request, account)
        if self.part != "pane":
            ctx["box"] = inbox.mailbox(folder, account, text, unread, page)
        counts = inbox.folder_counts(account)               # after the open message was marked read
        ctx["folders"] = [{"key": k, "label": label, "icon": icon, "count": counts.get(k, 0)} for k, (label, icon, _q) in inbox.FOLDERS.items()]
        ctx["part_counts"] = bool(self.part)
        ctx.update(pane_part=self.part == "pane", says={"unread": counts["entrada"], "asks": counts["pedidos"]})
        template = {"": "diplomacy/inbox.html", "list": "diplomacy/partials/mail_list.html", "pane": "diplomacy/partials/mail_pane.html"}[self.part]
        return render(request, template, ctx)


def pane(request, account: str = "") -> dict | None:
    """What the reading column shows, from the address: a message, a sent text, or a new one."""
    chosen = request.GET.get("m", "")
    try:
        if chosen.startswith("e-"):
            return inbox.open_reply(chosen[2:])
        if chosen:
            return inbox.open_message(chosen)
    except (ValueError, ValidationError):
        return None
    if request.GET.get("escrever"):
        ga = next((ga for ga in _accounts() if str(ga.pk) == account), None)
        player = request.GET.get("para", "")
        player = player if player.isdigit() else ""
        return {"write": True, "account": ga, "player_id": player, "who": inbox.player_name(ga, player) if ga and player else ""}
    return None


class MailDoView(LoginRequiredMixin, View):
    """POST: archive, mark or answer the chosen messages."""

    def post(self, request):
        op = request.POST.get("op", "")
        ids = [i for i in ",".join(request.POST.getlist("ids")).split(",") if i][:200]
        try:
            count, errors = inbox.act(ids, op)
        except (ValueError, ValidationError):
            return _toast(HttpResponse(status=400), "Ação inválida.", "error")
        if errors or (not count and op in ("accept", "decline")):
            text, kind = (errors[0] if errors else "Este pedido não está mais aberto."), "warning"
        else:
            s = "s" if count != 1 else ""
            text, kind = {"archive": f"{count} arquivada{s}.", "unarchive": f"{count} de volta à caixa.", "read": f"{count} marcada{s} como lida{s}.",
                          "unread": f"{count} marcada{s} como não lida{s}.", "accept": f"Aceitando {count} pedido{s}.",
                          "decline": f"Recusando {count} pedido{s}."}[op], "success"
        response = render(request, "diplomacy/partials/mail_pane.html", {
            "pane": inbox.open_message(ids[0]) if ids and op in ("accept", "decline") else None, "can_manage": True})
        return _toast(response, text, kind, mailChanged=True)


class MailSendView(LoginRequiredMixin, View):
    """POST: an answer or a new message, by the job queue."""

    def post(self, request):
        ga = get_object_or_404(_accounts(), pk=request.POST.get("conta") or None)
        try:
            reply = inbox.send(ga, request.POST.get("para", ""), request.POST.get("texto", "")[:5000], request.user, request.POST.get("resposta_a", ""))
        except ValueError as exc:
            return _toast(HttpResponse(status=400), str(exc), "warning")
        response = render(request, "diplomacy/partials/mail_pane.html", {"pane": inbox.open_reply(reply.pk), "can_manage": True})
        return _toast(response, "Mensagem na fila de envio.", mailChanged=True)


class MailPlayersView(LoginRequiredMixin, View):
    """The names offered while writing the recipient."""

    def get(self, request):
        ga = _accounts().filter(pk=request.GET.get("conta") or None).first()
        text = request.GET.get("nome", "").strip()
        return render(request, "diplomacy/partials/mail_players.html", {"players": inbox.find_players(ga, text) if ga and text else [], "text": text})


class FriendsView(LoginRequiredMixin, View):
    """N-412: the address book: the friends of every character, one card per player."""

    def post(self, request):
        """"Atualizar agora": by the job queue, one login after another."""
        if not _can_manage(request):
            raise PermissionDenied
        done = inbox.refresh(request.POST.get("conta", ""), request.user)
        parts = [f"{n} {one if n == 1 else many}" for n, one, many in (
            (done["asked"], "conta será lida", "contas serão lidas"), (done["fresh"], "já em dia", "já em dia"),
            (done["old"], "com agente antigo", "com agente antigo"), (done["away"], "indisponível agora", "indisponíveis agora")) if n]
        return _toast(self.page(request, request.POST), " · ".join(parts) or "Nenhuma conta para ler.",
                      "success" if done["asked"] else "info")

    def get(self, request):
        return self.page(request, request.GET)

    def page(self, request, data_in):
        accounts = list(_accounts())
        account = data_in.get("conta", "")
        account = account if any(account in (str(ga.pk), ga.server_id) for ga in accounts) else ""
        state = data_in.get("situacao", "")
        text = data_in.get("q", "").strip()[:80]
        data = inbox.friends(request.organization, account=account, state=state, text=text)
        ctx = {**data, "accounts": accounts, "worlds": inbox.worlds(accounts), "account": account, "state": state, "text": text, "active": "friends",
               "filters": [("", "Todos", data["counts"]["all"]), ("online", "Online", data["counts"]["online"]), ("inactive", "Inativos", data["counts"]["inactive"]),
                           ("vacation", "Férias", data["counts"]["vacation"]), ("added", "Adicionados", data["counts"]["added"])], "reading": inbox.reading(), "can_manage": _can_manage(request)}
        part = ctx["part"] = data_in.get("lista") and request.headers.get("HX-Request") == "true"
        return render(request, "diplomacy/partials/friend_cards.html" if part else "diplomacy/friends.html", ctx)


class FriendAddView(LoginRequiredMixin, View):
    """N-452/N-453: friends put here by hand, not in the game. GET finds the players and the alliances of the world; POST
    adds or removes."""

    def _server(self, data):
        servers = [w["server"] for w in inbox.worlds(list(_accounts()))]
        return data.get("mundo") if data.get("mundo") in servers else (servers or [""])[0]

    def get(self, request):
        server = self._server(request.GET)
        found = inbox.search_people(request.organization, server, request.GET.get("nome", "")[:2000])
        return render(request, "diplomacy/partials/friend_found.html", {
            **found, "server": server, "new": [p for p in found["people"] if not p["friend"]]})

    def post(self, request):
        from apps.worldintel.models import PlayerMark, WorldDumpPlayer
        from apps.worldintel.services.marks import add_friends
        from apps.worldintel.services.shared_map import newest
        from apps.worldintel.views import targets_changed

        if not _can_manage(request) or request.organization is None:
            raise PermissionDenied
        if request.POST.get("remover"):
            mark = get_object_or_404(PlayerMark._base_manager, pk=request.POST["remover"], organization=request.organization,
                                     kind__in=(PlayerMark.KIND_FRIEND, PlayerMark.KIND_FRIEND_TAG))
            name = mark.owner_name
            mark.delete()
            message = f"{name} saiu dos amigos adicionados."
        elif request.POST.get("alianca"):
            server, tag = self._server(request.POST), request.POST["alianca"]
            if tag not in inbox.tags_of(newest(request.organization, server)):
                return _toast(HttpResponse(status=400), "Aliança não encontrada neste mundo.", "warning")
            PlayerMark._base_manager.get_or_create(organization=request.organization, server_id=server, owner_name=tag,
                                                   kind=PlayerMark.KIND_FRIEND_TAG, defaults={"created_by": request.user.get_username()[:150]})
            message = f"Aliança {tag} adicionada."
        else:
            server = self._server(request.POST)
            dump = newest(request.organization, server)
            players = list(WorldDumpPlayer._base_manager.filter(dump=dump, owner_id__in=request.POST.getlist("jogador")[:60])
                           .exclude(owner_id="").values_list("owner_id", "owner_name")) if dump else []
            if not players:
                return _toast(HttpResponse(status=400), "Jogador não encontrado neste mundo.", "warning")
            add_friends(request.organization, server, players, request.user.get_username())
            message = f"{players[0][1]} adicionado." if len(players) == 1 else f"{len(players)} amigos adicionados."
        targets_changed(request.organization)
        return _toast(FriendsView().page(request, {"lista": "1"}), message, friendsChanged=True)


class IPSharingView(LoginRequiredMixin, View):
    def get(self, request):
        from . import sharing
        panel = request.GET.get("panel") and request.headers.get("HX-Request") == "true"
        template = "diplomacy/partials/ip_sharing_panel.html" if panel else "diplomacy/ip_sharing.html"
        context = sharing.panel_context(request.user, request.organization)
        if not panel:
            from .exit_ips import open_alerts
            context["ip_history_alerts"] = open_alerts()      # N-297: the red count on the Histórico button
        return render(request, template, context)

    def post(self, request):
        from django.contrib import messages
        from django.shortcuts import redirect
        from . import sharing
        kind, message, manual_sync_count = "info", "", None
        try:
            mode = request.POST.get("mode")
            if mode == "sync":
                count = sharing.request_sync(sharing.accounts(), request.user, force=request.POST.get("force") == "1")
                if request.POST.get("manual") == "1":
                    manual_sync_count = count
                    message = "Atualizando os acordos em segundo plano." if count else ""
            elif mode == "close":
                created, skipped = sharing.close(request.POST.get("server", ""), request.user)
                message = f"Fechando {created} acordo{'s' if created != 1 else ''}. Aguarde a confirmação do jogo."
                if skipped:
                    kind, message = "warning", message + " Ficaram de fora: " + "; ".join(skipped) + "."
            else:
                sharing.queue(request.POST.get("game_account"), mode, request.POST.get("target") or None,
                              request.user, peer_id=request.POST.get("peer_id"))
                message = {"cancel":"Desfazendo o acordo. Aguarde a confirmação do jogo.",
                           "decline":"Recusando o pedido. Aguarde a confirmação do jogo.",
                           "accept":"Aceitando o pedido. Aguarde a confirmação do jogo.",
                           "invite":"Enviando o pedido de partilha."}.get(mode, "Atualizando os acordos.")
        except (ValueError, ValidationError, GameAccount.DoesNotExist) as exc:
            kind, message = "warning", str(exc) if isinstance(exc, ValueError) else "Conta não encontrada."
        context = sharing.panel_context(request.user, request.organization)
        if manual_sync_count == 0:
            waiting = {item["status"] for item in context["sharing_waiting"]}
            if "upgrade" in waiting:
                kind, message = "warning", "Há agentes que precisam ser atualizados para consultar os acordos. Veja os detalhes de sincronização."
            elif "offline" in waiting:
                kind, message = "warning", "Há agentes desconectados. Os dados anteriores foram preservados."
            elif "cooldown" in waiting:
                kind, message = "warning", "Há contas com login em espera. Os horários aparecem na sincronização."
            elif context["sharing_busy"]:
                message = "A consulta ao jogo já está em andamento."
            elif waiting:
                kind, message = "warning", "A consulta ainda não foi concluída. Veja os detalhes de sincronização."
            else:
                message = "A leitura do jogo já é recente."
        if request.headers.get("HX-Request") == "true":
            response = render(request, "diplomacy/partials/ip_sharing_panel.html", context)
            if message:
                response["HX-Trigger"] = json.dumps({"toast":{"type":kind, "message":message}})
            return response
        if message:
            messages.add_message(request, messages.WARNING if kind == "warning" else messages.INFO, message)
        return redirect("diplomacy:ip-sharing")


class IPHistoryView(LoginRequiredMixin, View):
    """N-297: by which address each account left for the game, and the crossings between owners."""

    def get(self, request):
        from . import exit_ips

        full = request.GET.get("full") == "1" and request.user.is_superuser      # the whole address: admin only
        context = exit_ips.history_context(period=request.GET.get("period", "30"), server=request.GET.get("server", ""),
                                           lobby=request.GET.get("lobby", ""), full=full)
        context["can_see_full"] = request.user.is_superuser
        return render(request, "diplomacy/ip_history.html", context)


class IPCrossingAckView(LoginRequiredMixin, View):
    """N-297: "Ciente" on a crossing — it stays in the history, no longer as an open warning."""

    def post(self, request, pk):
        from django.contrib import messages
        from django.shortcuts import redirect
        from django.utils import timezone
        from apps.access_control.policy import allowed
        from .models import ExitIPCrossing

        if not allowed(request.user, "organization.diplomacy.manage", request.organization):
            messages.warning(request, "Sem permissão para marcar o aviso.")
        else:
            crossing = get_object_or_404(ExitIPCrossing, pk=pk)
            crossing.acknowledged_at, crossing.acknowledged_by = timezone.now(), request.user
            crossing.save(update_fields=["acknowledged_at", "acknowledged_by", "updated_at"])
        return redirect(request.POST.get("next") or "diplomacy:ip-history")
