"""Game session gateway (N-72): the browser's side of a manual-control session.

Served on its own host name per session (``<token>.<gateway domain>``), so the game
keeps living at ``/`` and nothing in its pages has to be rewritten. Every request
for the game is handed to the agent that owns the session and answered with what
the game answered; the browser never sees the game's cookies, the proxy or any
internal address.

Runs as its own process (config.gateway_wsgi) with threads: a request here waits
for the game, and the hub's own workers must not be the ones waiting.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.csrf import csrf_exempt

from . import outside_images, panel, rpc, services
from .models import ManualControlSession

logger = logging.getLogger(__name__)

RESERVED = "/__ikabot/"
COOKIE_NAME = "ikabot_gate"
# How long the browser waits for the game through the agent.
REQUEST_TIMEOUT_SECONDS = 45
MAX_REQUEST_BODY = 8 * 1024 * 1024

# What the browser may tell the game. Never its cookies, its address or its identity:
# the agent's session supplies those, the same ones the automation uses.
FORWARDED_REQUEST_HEADERS = (
    "Accept", "Content-Type", "X-Requested-With", "If-None-Match", "If-Modified-Since", "Range",
)
# What the game may tell the browser. Set-Cookie stays in the agent.
FORWARDED_RESPONSE_HEADERS = (
    "Content-Type", "Cache-Control", "Expires", "ETag", "Last-Modified", "Content-Disposition",
    "Content-Range", "Accept-Ranges",
)
REWRITTEN_TYPES = ("text/html", "javascript", "json", "text/css", "text/plain", "xml")
# What a page of the game may load. Everything of the game itself comes through this
# session (and so through the account's proxy); the static image/script CDN is the one
# outside host allowed. Gameforge's tracking and consent scripts would otherwise run
# from the operator's own address, next to a session that lives on the proxy's.
STATIC_CDN = "https://*.geo.gfsrv.net"
BASE_PAGE_POLICY = (
    f"default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob: {STATIC_CDN}; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'self'"
)
YOUTUBE_ORIGIN = "https://www.youtube.com"
# N-146: the game's pages still name those blocked scripts; they are taken out of the page so the console does
# not fill with refusals. With the cinema's YouTube switched off (MANUAL_CINEMA_YOUTUBE=false) the page gets an
# empty YouTube stand-in so the game code does not stop on "YT is not defined".
BLOCKED_SCRIPT_TAG = re.compile(
    rb"<script\b[^>]*\bsrc=[\"'][^\"']*(?:pixelzirkus\.gameforge\.com|consent\.gameforge\.com|cookiebanner)[^\"']*[\"'][^>]*>\s*</script>",
    re.IGNORECASE,
)
HEAD_SCRIPT = (b"<script>window.YT=window.YT||{PlayerState:{UNSTARTED:-1,ENDED:0,PLAYING:1,PAUSED:2,BUFFERING:3,CUED:5},"
               b"Player:function(){var n=function(){};return{playVideo:n,pauseVideo:n,stopVideo:n,destroy:n,"
               b"addEventListener:n,getPlayerState:function(){return -1;}};}};</script>")
STATIC_PATH = re.compile(r"\.(css|js|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|eot|mp3|ogg|wav|map)$", re.IGNORECASE)

PAGE = """<!doctype html>
<html lang="pt-br"><head><meta charset="utf-8"><meta name="robots" content="noindex,nofollow">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f4ecda;
font-family:system-ui,-apple-system,Segoe UI,sans-serif;color:#3b2f1e}}main{{max-width:30rem;margin:1rem;padding:1.5rem 1.75rem;
background:#fffdf8;border:1px solid #e0d2b4;border-radius:.75rem;box-shadow:0 10px 30px rgba(59,47,30,.12)}}
h1{{font-size:1.05rem;margin:0 0 .5rem}}p{{font-size:.9rem;line-height:1.45;margin:.35rem 0;color:#5f5240}}</style></head>
<body><main><h1>{title}</h1>{body}</main></body></html>"""

# Added to the game's pages: tells the hub the tab is alive, and that it is leaving.
# A page change inside the game also says "leaving"; the next page takes the lease back. The two messages leave
# together and may arrive swapped, so the new page speaks again after 4 s and then every 10 s, always inside the
# 12 s a "leaving" gives (N-463).
MAP_TOUCH_SCRIPT = Path(__file__).with_name("map_touch.js").read_text(encoding="utf-8")

# N-474: the same object drives the panel (panel.js), which puts its own bar in the place of this tag; the tag is what
# stays when the panel is off or did not load.
PAGE_SCRIPT = """<script>(function(){if(window.__ikabotControl)return;var C=window.__ikabotControl={left:null,at:0,beat:beat,end:end,prefs:__PREFS__,bad:__BAD__},u='/__ikabot/';
var left=null,at=0,clock=null,warn=false,title='',label,go;
function beat(more){fetch(u+(more===true?'extend':'heartbeat'),{method:'POST',credentials:'same-origin',keepalive:true}).then(function(r){
if(r.status===410){location.replace(u+'ended');return;}
var n=r.headers.get('X-Idle-Left');if(r.ok){C.left=left=n===null?null:+n;C.at=at=Date.now();tick();}}).catch(function(){});}
function end(){fetch(u+'end',{method:'POST',credentials:'same-origin'}).then(function(){location.replace(u+'ended');});}
function button(text,css,act){var b=document.createElement('button');b.type='button';b.textContent=text;
b.style.cssText='border:0;border-radius:999px;font:inherit;cursor:pointer;background:#e8d9b5;color:#3b2f1e;white-space:nowrap;'+css;b.onclick=act;return b;}
function tick(){if(!clock||C.bar)return;var s=left===null?null:Math.max(0,Math.round(left-(Date.now()-at)/1000)),on=s!==null&&s<=300;
var t=s===null?'':Math.floor(s/60)+':'+('0'+s%60).slice(-2);
clock.style.display=s===null||on?'none':'';if(s!==null)clock.textContent='\u23F1 '+Math.ceil(s/60)+' min';
if(on!==warn){warn=on;if(on)title=document.title;else document.title=title;go.style.display=on?'':'none';}
label.textContent=on?'Sem uso \u00b7 encerra em '+t:__PILL_TEXT__;label.style.color=on?'#ffd98a':'';if(on)document.title='('+t+') '+title;}
setInterval(tick,1000);
beat();setTimeout(beat,4000);setInterval(function(){beat();},10000);
document.addEventListener('visibilitychange',function(){if(!document.hidden)beat();});
window.addEventListener('pageshow',function(e){if(e.persisted)beat();});
window.addEventListener('pagehide',function(){try{navigator.sendBeacon(u+'bye');}catch(e){}});
function pill(){if(C.bar||!document.body||document.getElementById('ikabot-control-pill'))return;var d=document.createElement('div');
d.id='ikabot-control-pill';d.style.cssText='font-variant-numeric:tabular-nums;position:fixed;left:8px;bottom:8px;z-index:2147483647;display:flex;gap:8px;align-items:center;'
+'padding:4px 10px;border-radius:999px;background:__PILL_BG__;color:#fff;font:600 11px system-ui,sans-serif;opacity:.85';
label=document.createElement('span');label.textContent=__PILL_TEXT__;d.appendChild(label);
clock=button('','padding:2px 8px;display:none',function(){beat(true);});clock.title='Tempo sem uso at\u00e9 a sess\u00e3o encerrar. Clique para renovar.';d.appendChild(clock);
go=button('Continuar','padding:2px 8px;display:none;background:#e0b56a',function(){beat(true);});d.appendChild(go);
d.appendChild(button('Encerrar','padding:2px 8px',end));
document.body.appendChild(d);tick();}
if(document.readyState==='loading'){document.addEventListener('DOMContentLoaded',show);}else{show();}
function show(){if(__PILL_AFTER__)setTimeout(pill,__PILL_AFTER__);else pill();}})();</script>"""


# N-331: the advisors in the game's top corner, drawn for the Ikabot in kits of four (one image per state the game
# gives them). The person picks the kit in the account card's customizer; the pictures are served by this session.
ADVISORS_DIR = Path(__file__).with_name("advisors")
ADVISOR_ROLES = {"mayor": "advCities", "general": "advMilitary", "scientist": "advResearch", "diplomat": "advDiplomacy"}
ADVISOR_STATES = {"": "normal", "_active": "normalactive", "_alert": "normalalert", "_premium": "premium",
                  "_premium_active": "premiumactive", "_premium_alert": "premiumalert"}
ADVISOR_FILE = re.compile(r"^advisors/([a-z]+)/((?:mayor|general|scientist|diplomat)(?:_premium)?(?:_active|_alert)?)\.png$")


def advisor_style(session: ManualControlSession) -> str:
    """The style that swaps the game's advisors for the chosen kit ("" for the game's own)."""
    from apps.game.services.card_prefs import advisor_kit

    kit = advisor_kit(session.user, session.game_account)
    if kit == "original" or not (ADVISORS_DIR / kit).is_dir():
        return ""
    rules = []
    for role, element in ADVISOR_ROLES.items():
        for suffix, css_class in ADVISOR_STATES.items():
            if (ADVISORS_DIR / kit / f"{role}{suffix}.png").is_file():
                rules.append(f"#header #advisors #{element} .{css_class}"
                             f"{{background-image:url({RESERVED}advisors/{kit}/{role}{suffix}.png)!important}}")
    return f"<style id=\"ikabot-advisors\">{''.join(rules)}</style>" if rules else ""


def _advisor_image(name: str) -> HttpResponse | None:
    """One advisor picture of a kit, or None when the name is not one of them."""
    match = ADVISOR_FILE.match(name)
    if not match:
        return None
    path = ADVISORS_DIR / match.group(1) / f"{match.group(2)}.png"
    if not path.is_file():
        return None
    response = HttpResponse(path.read_bytes(), content_type="image/png")
    response["Cache-Control"] = "public, max-age=86400"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def page_script(session: ManualControlSession) -> str:
    """The script added to the game's pages, with the tag that says the control is on and through which proxy."""
    summary = services.proxy_summary(session)
    text = "Controle manual · automação pausada" + (f" · {summary['short']}" if summary["short"] else "")
    if services.cinema_local_allowed():
        text += " · YouTube local autorizado"
    background = "rgba(170,35,25,.92)" if summary["level"] == "bad" else "rgba(40,30,15,.82)"
    with_panel = panel.enabled()
    return (
        advisor_style(session)
        + "<script>" + MAP_TOUCH_SCRIPT + "</script>"
        + PAGE_SCRIPT.replace("__PILL_TEXT__", json.dumps(text)).replace("__PILL_BG__", background)
        .replace("__PILL_AFTER__", "8000" if with_panel else "0").replace("__BAD__", "true" if summary["level"] == "bad" else "false")
        .replace("__PREFS__", json.dumps(panel.prefs(session)) if with_panel else "null")
        + (f'<script defer src="{RESERVED}panel/panel.js?v={panel.version()}"></script>' if with_panel else "")
    )


def _page(title: str, *lines: str, status: int = 200) -> HttpResponse:
    body = "".join(f"<p>{escape(line)}</p>" for line in lines)
    response = HttpResponse(PAGE.format(title=escape(title), body=body), status=status, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _ended_page(request, session: ManualControlSession, status: int = 410) -> HttpResponse:
    """The end of the control, on the hub's own page, which asks for the login; a plain notice when it cannot go there."""
    home = services.hub_url(session)
    if (home and request.method == "GET" and session.status != ManualControlSession.ACTIVE
            and request.headers.get("Sec-Fetch-Dest") == "document"):
        response = HttpResponseRedirect(home + reverse("manual_control:session", args=[session.pk], urlconf="config.urls"))
        response["Cache-Control"] = "no-store"
        return response
    return _page(
        "Controle manual encerrado",
        "Esta sessão do jogo foi encerrada e a automação da conta voltou.",
        "Para jogar de novo por aqui, use Assumir controle no painel da conta.",
        status=status,
    )


def session_token(request) -> str:
    """The session named by the host of this request ("" when it is not a session host)."""
    domain = services.gateway_domain()
    host = request.get_host().split(":", 1)[0].lower()
    if not domain or not host.endswith("." + domain):
        return ""
    label = host[: -len(domain) - 1]
    return label if label and "." not in label else ""


def _secure_cookie() -> bool:
    return str(getattr(settings, "MANUAL_GATEWAY_SCHEME", "") or "https") == "https"


@csrf_exempt
def serve(request, path: str = ""):
    full_path = "/" + path
    if full_path == RESERVED + "health":
        return HttpResponse("ok", content_type="text/plain")

    token = session_token(request)
    session = services.find_by_token(token) if token else None
    if session is None:
        return _page("Sessão não encontrada", "Este endereço não corresponde a uma sessão de controle manual.", status=404)

    if full_path.startswith(RESERVED):
        return _reserved(request, session, full_path[len(RESERVED):])

    if session.status != ManualControlSession.ACTIVE:
        return _ended_page(request, session)
    if services._is_expired(session):
        services.end(session, services._expiry_reason(session, services._now()))
        session.refresh_from_db()
        return _ended_page(request, session)
    if not services.cookie_ok(session, request.COOKIES.get(COOKIE_NAME, "")):
        return _page(
            "Entrada não autorizada",
            "Esta sessão só abre no navegador que a iniciou. Abra de novo pelo painel da conta (Assumir controle).",
            status=403,
        )
    return _forward(request, session)


def _reserved(request, session: ManualControlSession, name: str):
    if name.startswith("start/") and request.method == "GET":
        cookie = services.consume_start_key(session, name[len("start/"):])
        if cookie is None:
            return _page(
                "Link de entrada inválido",
                "Este link já foi usado ou a sessão terminou. Abra de novo pelo painel da conta (Assumir controle).",
                status=403,
            )
        response = HttpResponseRedirect("/")
        response.set_cookie(COOKIE_NAME, cookie, httponly=True, secure=_secure_cookie(), samesite="Lax", path="/")
        response["Cache-Control"] = "no-store"
        return response

    if name == "ended":
        return _ended_page(request, session, status=200)

    if name.startswith("advisors/") and request.method == "GET":
        image = _advisor_image(name)
        return image if image is not None else _page("Não encontrado", "Endereço desconhecido.", status=404)

    authorized = services.cookie_ok(session, request.COOKIES.get(COOKIE_NAME, ""))
    active = session.status == ManualControlSession.ACTIVE
    if name == "img" and request.method == "GET":       # a player's picture, fetched through the session's proxy
        if not (active and authorized):
            return HttpResponse(status=403)
        return outside_images.serve(request, session)
    if name.startswith("panel/"):
        if not (active and authorized):
            return HttpResponse(status=403)
        return _panel(request, session, name[len("panel/"):])
    if request.method != "POST" or name not in ("heartbeat", "extend", "bye", "end"):
        return _page("Não encontrado", "Endereço desconhecido.", status=404)
    if not active:
        return HttpResponse(status=410)
    if not authorized:
        return HttpResponse(status=403)
    if name in ("heartbeat", "extend"):
        if services._is_expired(session):
            services.end(session, services._expiry_reason(session, services._now()))
            return HttpResponse(status=410)
        services.touch(session, game_request=name == "extend")      # "extend": still here, count the idle time again
        response = HttpResponse(status=204)
        left = services.idle_left(session)
        if left is not None:
            response["X-Idle-Left"] = str(left)
        return response
    elif name == "bye":
        services.touch(session, closing=True)
    else:
        services.end(session, "closed")
    return HttpResponse(status=204)


def _file(body: bytes, content_type: str, seconds: int) -> HttpResponse:
    response = HttpResponse(body, content_type=content_type)
    response["Cache-Control"] = f"private, max-age={seconds}"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _panel(request, session: ManualControlSession, name: str) -> HttpResponse:
    """N-474: what the panel over the game reads and asks. None of it counts as use of the session."""
    missing = HttpResponse(status=404)
    if not panel.enabled():
        return missing
    try:
        if request.method == "GET":
            if name == "panel.js":
                return _file(panel.script(), "text/javascript; charset=utf-8", 30 * 86400)
            if name.startswith("img/"):
                body = panel.image(name[len("img/"):])
                return _file(body, "image/png", 7 * 86400) if body else missing
            if name in ("avatar", "theme"):
                found = panel.avatar(session) if name == "avatar" else panel.theme_image(session)
                return _file(found[1], found[0], 3600) if found else missing
            if name == "account":
                return _answer(panel.account(session), request)
            if name == "world":
                return _answer(panel.world(session), request, seconds=120)
            if name.startswith("plan/") and name[len("plan/"):] in panel.KINDS:
                return _answer(panel.plan(session, name[len("plan/"):], request.GET.get("city", "")[:32]))
        elif request.method == "POST":
            if request.headers.get("X-Requested-With") != "panel":       # another site cannot send this header
                return HttpResponse(status=403)
            if name == "prefs":
                panel.save_prefs(session, request.POST.get("prefs", ""))
                return HttpResponse(status=204)
            if name == "roof":
                panel.save_roof(session, request.POST.get("player", ""), request.POST.get("color", ""))
                return HttpResponse(status=204)
            if name.startswith("do/") and name[len("do/"):] in panel.KINDS:
                done = panel.create(session, name[len("do/"):], request.POST.get("city", "")[:32], request.POST.get("stamp", "")[:600])
                return _answer({"ok": done})
    except panel.Refused as exc:
        return _answer({"error": str(exc)})
    return missing


def _answer(data: dict, request=None, seconds: int = 0) -> HttpResponse:
    body = json.dumps(data, default=str, separators=(",", ":")).encode()
    packed = len(body) > 2000 and request is not None and "gzip" in request.headers.get("Accept-Encoding", "")
    response = HttpResponse(gzip.compress(body, 5) if packed else body, content_type="application/json")
    if packed:
        response["Content-Encoding"] = "gzip"
    response["Vary"] = "Accept-Encoding"
    response["Cache-Control"] = f"private, max-age={seconds}" if seconds else "no-store"
    return response


def _request_target(request) -> str:
    """Path and query exactly as the browser sent them."""
    raw = request.META.get("RAW_URI") or request.get_full_path()
    if not raw.startswith("/"):  # absolute-form request line
        rest = raw.split("://", 1)[-1]
        raw = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
    return raw


def _cinema_event(request, body: bytes) -> str:
    """Classify cinema requests without retaining video, reward or action tokens."""
    query = parse_qs(urlsplit(_request_target(request)).query, keep_blank_values=True)
    content_type = request.headers.get("Content-Type", "").lower()
    if body and "application/x-www-form-urlencoded" in content_type:
        form = parse_qs(body[:64 * 1024].decode("utf-8", errors="ignore"), keep_blank_values=True)
        query.update(form)

    view = str((query.get("view") or [""])[-1])
    action = str((query.get("action") or [""])[-1])
    function = str((query.get("function") or [""])[-1])
    if view == "cinema":
        return "opened"
    if action != "AdVideoRewardAction":
        return ""
    return function if function in ("watchVideo", "requestBonus") else ""


def _page_policy(allow_local_youtube: bool) -> str:
    if not allow_local_youtube:
        return BASE_PAGE_POLICY
    return (
        f"{BASE_PAGE_POLICY}; "
        f"script-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob: {STATIC_CDN} {YOUTUBE_ORIGIN}; "
        f"frame-src 'self' {YOUTUBE_ORIGIN}"
    )


def _forward(request, session: ManualControlSession):
    body = request.body
    if len(body) > MAX_REQUEST_BODY:
        return _page("Requisição grande demais", "O envio excede o limite desta sessão.", status=413)

    origin = services.session_origin(session)
    headers = {name: request.headers[name] for name in FORWARDED_REQUEST_HEADERS if name in request.headers}
    referer = request.headers.get("Referer", "")
    payload = services._agent_payload(session, "request")
    payload.update({
        "method": request.method,
        "target": _request_target(request),
        "headers": headers,
        # the agent turns these into the game's own origin; the public address never reaches the game
        "referer": referer[len(origin):] or "/" if referer.startswith(origin) else "",
        "origin": "Origin" in request.headers,
        "body": base64.b64encode(body).decode() if body else "",
    })

    cinema_event = _cinema_event(request, body)
    answer = rpc.call(session.node_id, payload, timeout=REQUEST_TIMEOUT_SECONDS)
    services.touch(session, game_request=True)
    if answer is None:
        return _page(
            "O agente não respondeu",
            "A requisição ao jogo passa pelo agente da conta, que não respondeu a tempo. Tente recarregar.",
            "Se continuar, encerre o controle pelo painel: a automação só volta quando esta sessão terminar.",
            status=504,
        )
    if not answer.get("ok"):
        logger.warning("Manual session %s: agent error: %s", session.pk, str(answer.get("error"))[:200])
        return _page("Falha ao falar com o jogo", str(answer.get("error") or "Erro no agente.")[:300], status=502)

    if cinema_event and int(answer.get("status") or 502) < 400:
        services.record_cinema_event(session, cinema_event)

    if not STATIC_PATH.search(request.path):
        services.count_request(session)
    return _game_response(answer, session=session, origin=origin, script=page_script(session))


def _game_response(
    answer: dict,
    *,
    session: ManualControlSession,
    origin: str,
    script: str = "",
) -> HttpResponse:
    game_origin = str(answer.get("origin") or "")
    game_host = game_origin.split("://", 1)[-1]
    policy = ""
    headers = {str(k).lower(): str(v) for k, v in (answer.get("headers") or {}).items()}
    body = base64.b64decode(answer.get("body") or "")
    status = int(answer.get("status") or 502)
    content_type = headers.get("content-type", "")
    allow_local_youtube = services.cinema_local_allowed()

    location = headers.get("location", "")
    if location:
        if game_origin and location.startswith(game_origin):
            location = location[len(game_origin):] or "/"
        elif game_host and location.startswith("//" + game_host):
            location = location[len(game_host) + 2:] or "/"
        elif "://" in location or location.startswith("//"):
            # the game is sending the browser somewhere else (the lobby): the session is gone
            return _page(
                "A sessão do jogo terminou",
                "O jogo encerrou esta sessão (logout ou expiração). Encerre o controle e abra de novo pelo painel.",
                status=502,
            )

    if body and game_host and any(kind in content_type.lower() for kind in REWRITTEN_TYPES):
        body = _rewrite(body, game_host=game_host, origin=origin)
        if any(kind in content_type.lower() for kind in ("text/html", "json")):
            body = outside_images.rewrite(body, session=session,
                                          keep_hosts={game_host.lower(), origin.split("://", 1)[-1].lower()})
        # only whole pages: the game answers its ajax calls as text/html too
        whole_page = body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html"))
        if status == 200 and "text/html" in content_type.lower() and whole_page:
            policy = _page_policy(allow_local_youtube)
            body = BLOCKED_SCRIPT_TAG.sub(b"", body)
            head = re.search(rb"<head\b[^>]*>", body, re.IGNORECASE)
            if head and not allow_local_youtube:
                body = body[:head.end()] + HEAD_SCRIPT + body[head.end():]
            marker = body.rfind(b"</body>")
            if marker != -1:
                body = body[:marker] + script.encode() + body[marker:]

    response = HttpResponse(body, status=status)
    del response["Content-Type"]
    for name in FORWARDED_RESPONSE_HEADERS:
        value = headers.get(name.lower())
        if value:
            response[name] = value
    if location:
        response["Location"] = location
    if policy:
        response["Content-Security-Policy"] = policy
        response["X-Ikabot-Cinema"] = "local-youtube" if allow_local_youtube else "blocked"
    response["X-Robots-Tag"] = "noindex, nofollow"
    # YouTube answers error 153 when the embed gets no Referer. strict-origin-when-cross-origin (what YouTube asks
    # for, and what the game's own iframe uses) sends YouTube only this session's host, while the game keeps
    # receiving the full page address through the agent. The player still puts the page address (path included)
    # in its own "forigin" parameter; that is YouTube's doing and no header changes it.
    response["Referrer-Policy"] = "strict-origin-when-cross-origin" if allow_local_youtube else "same-origin"
    response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


def _rewrite(body: bytes, *, game_host: str, origin: str) -> bytes:
    """Absolute addresses of the game inside a page become addresses of this session."""
    host = game_host.encode()
    ours = origin.encode()
    our_host = origin.split("://", 1)[-1].encode()
    escaped = ours.replace(b"/", b"\\/")
    for scheme in (b"https:", b"http:"):
        body = body.replace(scheme + b"//" + host, ours)
        body = body.replace(scheme + b"\\/\\/" + host, escaped)
    return body.replace(b"//" + host, b"//" + our_host)
