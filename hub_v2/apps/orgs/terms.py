"""N-122: whoever accepted an earlier version of the terms accepts the new one before going on, as the terms promise.
People who never accepted any (the installation's own users) are not stopped."""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from . import services

PATH = "/termos/aceitar/"
FREE = (PATH, "/sw.js", "/manifest.webmanifest", "/health/", "/login", "/logout", "/static/", "/media/", "/api/", "/pt/", "/en/", "/termos/", "/conta/dados/", "/stats/", "/ws/")
SEEN = "terms_accepted"

# What each version changed, shown with the new acceptance. Newest first.
CHANGES: dict[str, list[str]] = {
    "beta-2026-12-24": [
        "Condições do agente e dos proxies da plataforma, com reserva de 24 horas.",
        "A primeira cobrança já inclui os adicionais escolhidos.",
        "Desistência em até 7 dias pelo próprio sistema, com devolução de tudo.",
        "O que guardamos, por quanto tempo e como sair.",
    ],
}


def pending(user) -> bool:
    versions = set(user.terms_acceptances.values_list("version", flat=True))
    return bool(versions) and services.TERMS_VERSION not in versions


def is_page(request) -> bool:
    """N-426: a page the person opened, not something the browser fetches by itself (the app's file, an image, a poll)."""
    if request.method != "GET":
        return False
    mode = request.headers.get("Sec-Fetch-Mode")
    return mode == "navigate" if mode else "text/html" in request.headers.get("Accept", "")


def next_page(request) -> str:
    target = request.session.pop("terms_next", "/")
    if not url_has_allowed_host_and_scheme(target, allowed_hosts=None) or target.startswith(FREE):
        return "/"
    return target


class TermsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if (user is None or not user.is_authenticated or request.path.startswith(FREE)
                or request.session.get(SEEN) == services.TERMS_VERSION):
            return self.get_response(request)
        if not pending(user):
            request.session[SEEN] = services.TERMS_VERSION
            return self.get_response(request)
        if request.headers.get("HX-Request") == "true":
            return HttpResponse(status=204, headers={"HX-Redirect": PATH})
        if is_page(request):
            request.session["terms_next"] = request.get_full_path()
        return redirect(PATH)


class AcceptTermsView(LoginRequiredMixin, View):
    def get(self, request, error=""):
        if not pending(request.user):
            return redirect("/")
        return render(request, "orgs/terms_accept.html", {"version": services.TERMS_VERSION, "error": error,
                                                          "changes": CHANGES.get(services.TERMS_VERSION, [])})

    def post(self, request):
        from apps.audit.services import client_ip, record

        if pending(request.user):
            if request.POST.get("accept_terms") != "1":
                return self.get(request, error="Marque o aceite para continuar.")
            request.user.terms_acceptances.create(version=services.TERMS_VERSION, ip=client_ip(request),
                                                  user_agent=request.META.get("HTTP_USER_AGENT", "")[:200])
            record("terms.accepted", user=request.user, details={"termos": services.TERMS_VERSION})
            messages.success(request, "Termos aceitos.")
        request.session[SEEN] = services.TERMS_VERSION
        return redirect(next_page(request))
