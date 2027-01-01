from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect, render
from django.views import View

from . import proxy_saving


class ProxySavingView(LoginRequiredMixin, View):
    """N-461: POST - what the agents may read less of; answers with the card itself."""

    def post(self, request):
        account_id = request.POST.get("account", "").strip()
        card = proxy_saving.card()
        mine = {str(pk) for pk, _, _ in card["accounts"]}
        if account_id not in mine:              # "none", or a character this person does not see: another's choice stays
            account_id = "" if card["account"] in mine else card["account"]
        proxy_saving.save(one_page=request.POST.get("one_page") == "1", shared_ships=request.POST.get("shared_ships") == "1",
                          account_id=account_id)
        if not request.headers.get("HX-Request"):
            return redirect("settings_app:list")
        return render(request, "settings_app/partials/proxy_saving.html", {"px": proxy_saving.card()})
