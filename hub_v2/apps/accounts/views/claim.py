"""N-409: the page behind the confirmation e-mail. Opening it changes nothing (mail scanners open links); the button does."""
from django.shortcuts import render
from django.views import View

from ..services.claim import confirm, find


class ClaimConfirmView(View):
    """GET/POST /confirmar-conta/<token>/ -- public: the link itself is the proof."""

    template_name = "accounts/claim_confirm.html"

    def get(self, request, token):
        claim = find(token)
        return self._page(request, "ask" if claim else "invalid", claim)

    def post(self, request, token):
        claim = find(token)
        return self._page(request, "done" if claim and confirm(token) else "invalid", claim)

    def _page(self, request, step, claim):
        characters = [] if step == "invalid" else [
            {"name": ga.name or ga.server_id, "server": ga.server_id}
            for ga in claim.account.game_accounts.model._base_manager.filter(account=claim.account).order_by("server_number", "name")]
        page = render(request, self.template_name, {"step": step, "characters": characters},
                      status=410 if step == "invalid" else 200)
        page["Referrer-Policy"] = "same-origin"      # the link never leaves the site; "no-referrer" makes browsers refuse the button
        page["Cache-Control"] = "no-store"
        return page
