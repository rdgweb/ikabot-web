"""Hub pages of the manual control (N-72): the button, the preparation page, the end."""

import random

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.accounts.models import GameAccount

from . import services
from .models import ManualControlSession

# how the control ended: (title, what it means for the account)
END_REASONS = {
    "closed": ("Controle manual encerrado", "A automação da conta voltou."),
    "expired": ("Controle manual encerrado", "A aba do jogo deixou de responder. A automação da conta voltou."),
    "idle": ("Controle manual encerrado", "Ficou sem uso. A automação da conta voltou."),
    "cancelled": ("Controle manual cancelado", "A automação da conta continua."),
    "error": ("Não foi possível abrir o jogo", "A automação da conta continua."),
}


def _owns(session: ManualControlSession, user) -> bool:
    return bool(user.is_superuser or session.user_id is None or session.user_id == user.pk)


def _ending(session: ManualControlSession) -> dict | None:
    """What the page says of a session that is over: how it ended and for how long the person played."""
    if session.status != ManualControlSession.ENDED:
        return None
    title, detail = END_REASONS.get(session.end_reason) or END_REASONS["closed"]
    played = ""
    if session.activated_at and session.ended_at:
        minutes = int((session.ended_at - session.activated_at).total_seconds() // 60)
        played = f"{minutes // 60}h {minutes % 60:02d}min" if minutes >= 60 else f"{minutes} min" if minutes else "menos de 1 min"
    return {"title": title, "detail": (session.error if session.end_reason == "error" else "") or detail,
            "bad": session.end_reason == "error", "played": played}


def _account_label(session: ManualControlSession) -> str:
    game_account = session.game_account
    return f"{game_account.name or game_account.server_id} ({game_account.server_id})"


def _scene(user, game_account, seed="") -> dict:
    """N-463: what the opening screen shows of the character: its picture, and behind it the picture of its card;
    a card without one takes turns among the pictures the person has uploaded (the same one during a session)."""
    from django.templatetags.static import static

    from apps.accounts.avatars import avatar_url
    from apps.game.models import CardImage, DashboardCardPref
    from apps.game.services.card_prefs import THEMES, clean_settings, image_url

    pref = DashboardCardPref.objects.filter(user=user, game_account=game_account).select_related("image").first()
    chosen = clean_settings(pref.settings if pref else {})
    background = ""
    if chosen["background"] == "image":
        theme = THEMES[chosen["theme"]]["image"]
        background = image_url(pref.image) or (static(theme) if theme else "")
    if not background:
        mine = list(CardImage.objects.filter(user=user).order_by("pk"))
        background = image_url(random.Random(str(seed) or None).choice(mine)) if mine else ""
    return {
        "name": chosen["display_name"] or game_account.name or game_account.server_id,
        "server": game_account.server_id,
        "portrait": avatar_url(game_account) or static("game/conselheiros/ikabot_governadora.png"),
        "background": background or static(THEMES["nautical"]["image"]),
    }


class StartControlView(LoginRequiredMixin, View):
    """POST: take the account over. Opened in a new tab, which then becomes the game."""

    def post(self, request, game_account_id):
        game_account = get_object_or_404(GameAccount.objects.select_related("account__node"), pk=game_account_id)
        try:
            session = services.request_control(game_account, request.user)
        except services.ControlRefused as exc:
            return render(request, "manual_control/session.html", {
                "refused": str(exc),
                "account_label": f"{game_account.name or game_account.server_id} ({game_account.server_id})",
                "scene": _scene(request.user, game_account),
            }, status=409)
        return redirect("manual_control:session", session_id=session.pk)


class SessionPageView(LoginRequiredMixin, View):
    def get(self, request, session_id):
        session = get_object_or_404(ManualControlSession.objects.select_related("game_account"), pk=session_id)
        return render(request, "manual_control/session.html", {
            "session": session,
            "ending": _ending(session) if _owns(session, request.user) else None,
            "account_label": _account_label(session),
            "scene": _scene(request.user, session.game_account, session.pk),
        })


class SessionStatusView(LoginRequiredMixin, View):
    """GET: one step of the preparation and what to show; the way in once it is ready."""

    def get(self, request, session_id):
        session = get_object_or_404(ManualControlSession, pk=session_id)
        if not _owns(session, request.user):
            return JsonResponse({"state": "ended", "message": "Esta sessão pertence a outro usuário."}, status=403)
        state = services.advance(session.pk)
        if state["state"] == "active":
            session.refresh_from_db()
            state["url"] = services.new_start_url(session)
        elif state["state"] == "ended":
            state["message"], state["detail"] = END_REASONS.get(state.get("reason") or "") or END_REASONS["closed"]
        return JsonResponse(state)


class EndControlView(LoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_object_or_404(ManualControlSession, pk=session_id)
        if not _owns(session, request.user):
            return JsonResponse({"ok": False}, status=403)
        reason = "cancelled" if session.status == ManualControlSession.PAUSING else "closed"
        services.end(session, reason)
        if request.headers.get("HX-Request"):
            return _chip(request, session.game_account_id)
        return JsonResponse({"ok": True})


class ControlChipView(LoginRequiredMixin, View):
    """GET: the control button/state of one account, for the account header."""

    def get(self, request, game_account_id):
        return _chip(request, game_account_id)


def _chip(request, game_account_id):
    services.sweep_expired(game_account_id=game_account_id)
    session = services.open_session_for(game_account_id)
    return render(request, "manual_control/chip.html", {
        "game_account_id": str(game_account_id),
        "control_enabled": services.gateway_enabled(),
        "control_session": session,
        "control_state": services.control_state(game_account_id) if session else "automation",
        "control_proxy": services.proxy_summary(session) if session and session.status == ManualControlSession.ACTIVE else None,
    })
