"""N-323: the hub as an installable app (PWA).

The service worker caches nothing of the hub's pages or data: every request goes to the network as before.
It only keeps a static "sem conexão" page to show when the network is gone, so an installed app never shows
someone's numbers from an old copy."""
import json

from django.conf import settings
from django.http import HttpResponse
from django.shortcuts import redirect
from django.templatetags.static import static
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET


@require_GET
@cache_control(max_age=3600, public=True)
def manifest(request):
    data = {
        "name": "IkaHub",
        "short_name": "IkaHub",
        "description": "Painel do IkaHub: contas, cidades e ações do jogo.",
        "lang": "pt-BR",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#2d2a24",
        "theme_color": "#3a3225",
        "icons": [
            {"src": static("pwa/icon-192.png"), "sizes": "192x192", "type": "image/png"},
            {"src": static("pwa/icon-512.png"), "sizes": "512x512", "type": "image/png"},
            {"src": static("pwa/icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return HttpResponse(json.dumps(data, ensure_ascii=False), content_type="application/manifest+json; charset=utf-8")


SERVICE_WORKER = """// N-323: network only -- nothing of the hub is cached; a static page when there is no connection
const CACHE = "ikabot-offline-%(version)s";
const OFFLINE = "%(offline)s";
self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.add(OFFLINE)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET" || request.mode !== "navigate") return;   // everything else: the browser as usual
  event.respondWith(fetch(request).catch(() => caches.match(OFFLINE)));
});
"""


@require_GET
def service_worker(request):
    if request.headers.get("Sec-Fetch-Mode") == "navigate":      # N-426: a person who ends up here goes to the hub
        return redirect("/")
    body = SERVICE_WORKER % {"version": settings.VERSION, "offline": static("pwa/offline.html")}
    response = HttpResponse(body, content_type="application/javascript; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["Service-Worker-Allowed"] = "/"
    return response
