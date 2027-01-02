"""What each log line says, in the words of someone who plays (N-465).

The agents write for themselves: "remaining_risk=6.0 mas missao 5 ainda segura (24.0% < 35%)".
Each rule here knows one of those lines and tells it again: the sentence, a quieter note, the
amounts under their icons, or a small table. A line without a rule goes through the general
formatter (log_format), so nothing is ever lost, and the original text stays one click away.

A rule gets the match and the LogContext and returns a dict with any of:
    text   the sentence (safe html, made with the helpers below)
    note   what explains it, in a quieter tone
    cells  [(icon, label, value)] in columns
    table  {"head": [...], "rows": [[...]], "mark": index of the chosen row, "fold": summary when closed}
    icon / image   what the line is about
    level  another level, when the agent's own is misleading
    calm   True when the agent's "warn" is only a wait: nothing went wrong
    when   seconds from the line to what it announces: the note becomes that time of the day

Each action has its own file, and a job is read with the lines of its action plus the common ones.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.templatetags.static import static
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

MISSIONS = {
    1: "Enviar espião", 3: "Nível de pesquisa", 5: "Inspecionar armazém", 6: "Guarnição militar", 7: "Tropas e frotas",
    8: "Chamar espião", 10: "Observar comunicação", 21: "Ver estado", 23: "Produção militar", 24: "Cargo na aliança",
    25: "Forma de governo", 26: "Invenções", 27: "Colônias",
}
PHASES = {
    "accumulating": "juntar espiões no alvo", "infiltrating_only": "só infiltrar", "executing": "fazer as missões",
    "recall": "chamar os espiões de volta", "recalling": "chamar os espiões de volta", "done": "encerrar",
}
ICONS = {
    "wood": "wood", "wine": "wine", "marble": "marble", "crystal": "glass", "glass": "glass", "sulfur": "sulfur", "gold": "gold",
}
# the other spellings the agents use, by the key above
SPELLED = {
    "madeira": "wood", "vinho": "wine", "mármore": "marble", "marmore": "marble", "cristal": "crystal", "vidro": "crystal", "glass": "crystal",
    "glas": "crystal", "enxofre": "sulfur", "ouro": "gold",
}
RESOURCE_NAMES = {"wood": "Madeira", "wine": "Vinho", "marble": "Mármore", "crystal": "Cristal", "glass": "Cristal", "sulfur": "Enxofre", "gold": "Ouro"}
SPY, HOME, CITY = "game/buildings/safehouse.png", "game/buildings/safehouse.png", "game/buildings/townhall.png"

RULES: dict[str, list] = {}
# "Plano de construcao falhou: ...": what comes after is the reason
FAILURE = re.compile(r"(?:\[\w+\] )?[^:]{0,60}(?:falh(?:ou|a)|failed|erro)\b[^:]{0,60}: (.+)", re.I | re.S)
# what the agents and the libraries write, as it is told
REASONS = (
    (r"host='(?![^']*(?:ikariam|gameforge))[^']+'.*timed? ?out", "o IkaHub não respondeu na hora"),
    (r"Blackbox|ikabotapi", "o login não ficou pronto a tempo"),
    (r"CREDENTIALS_INVALID", "o jogo não aceitou o e-mail ou a senha"),
    (r"imediatamente ap[oó]s (?:o )?login", "a sessão caiu logo depois de entrar"),
    (r"No piracy JS params|fortaleza veio sem os dados", "a tela da fortaleza veio sem os dados"),
    (r"No waiting spy group", "nenhum espião esperando no alvo"),
    (r"requires? captcha|Captcha required|Captcha detected", "o jogo pediu a imagem de verificação"),
    (r"Colonization form", "a tela de colonizar não abriu"),
    (r"timed? ?out", "o jogo demorou demais para responder"),
    (r"ConnectionPool|ConnectionError|ProxyError|Max retries|RemoteDisconnected|Connection (?:aborted|reset)", "a conexão caiu no meio do caminho"),
    (r"\b5\d\d (?:Server )?Error", "o IkaHub não respondeu na hora"),
    (r"\b4\d\d Client Error|unexpected keyword argument|positional argument|has no attribute|object is not|not subscriptable", "erro interno"),
)


def line(pattern, *, icon="", image="", level="", calm=False):
    """Registers the rule under the file it is written in ("spy", "transport", "common"...)."""
    def keep(function):
        base = {"icon": icon, "image": image, "level": level, "calm": calm}
        group = function.__module__.rsplit(".", 1)[-1]
        RULES.setdefault(group, []).append((re.compile(pattern, re.S), function, {key: value for key, value in base.items() if value}))
        return function
    return keep


def tell(message: str, context, groups) -> dict | None:
    """The line told by the first rule of `groups` that knows it, or None."""
    text = str(message or "").strip()
    for group in groups:
        for pattern, function, base in RULES.get(group, ()):
            match = pattern.match(text)
            if not match:
                continue
            told = function(match, context)
            if told is None:
                return None
            told = {**base, **(told if isinstance(told, dict) else {"text": told})}
            failed = FAILURE.match(text) if "note" not in told else None
            if failed and why(failed[1]):
                told["note"] = why(failed[1])
            return told
    return None


# --- pieces of a sentence -------------------------------------------------------------------------

def b(value) -> SafeString:
    return format_html("<b>{}</b>", value)


def num(value) -> str:
    """6644 and "6,644" -> 6.644; what is not a number stays as it is."""
    digits = str(value).replace(",", "").replace(".", "")
    return f"{int(digits):,}".replace(",", ".") if digits.lstrip("-").isdigit() else str(value)


def pct(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return (f"{number:.0f}" if number == int(number) else f"{number:.1f}".replace(".", ",")) + "%"


def time(seconds) -> str:
    from ..log_format import human_duration

    total = int(float(seconds))
    if total >= 600:
        total = round(total / 60) * 60          # past ten minutes, the seconds say nothing
    return human_duration(total)


def many(count, one, more) -> str:
    return f"{num(count)} {one if int(str(count).replace(',', '')) == 1 else more}"


def spies(count) -> str:
    return many(count, "espião", "espiões")


def res(name, amount="") -> SafeString:
    key = str(name).strip().lower()
    key = SPELLED.get(key, key)
    if key not in ICONS:
        return format_html("{} {}", num(amount), name)
    return format_html(
        '<span class="ikl-res"><img src="{}" alt="{}">{}</span>',
        static(f"game/resources/icon_{ICONS[key]}.png"), RESOURCE_NAMES[key], num(amount),
    )


def resources(pairs) -> SafeString:
    return format_html_join(" ", "{}", ((res(name, amount),) for name, amount in pairs))


def amounts(text) -> SafeString:
    """"marble=5986, wood=300" or "madeira=672 | mármore=525" -> each one under its icon."""
    return resources([(name, amount) for name, amount in re.findall(r"([A-Za-zÀ-ú]+)=([\d.,]*\d)", text or "") if name.lower() in ICONS or name.lower() in SPELLED])


def cells(text) -> list:
    """The same amounts in columns, for the lines where they are the news."""
    found = []
    for name, amount in re.findall(r"([A-Za-zÀ-ú]+)=([\d.,]*\d)", text or ""):
        key = SPELLED.get(name.lower(), name.lower())
        if key in ICONS:
            found.append((static(f"game/resources/icon_{ICONS[key]}.png"), RESOURCE_NAMES[key], num(amount)))
    return found


def pairs(text) -> list:
    """The agent's {'wood': 3050, 'marble': 1000} as [(name, amount)]."""
    return re.findall(r"'(\w+)': (\d+)", text or "")


def units(found, *, ships=False) -> SafeString:
    """Troops or ships as [(code or number, amount)]: the picture, its name on it, and the amount ("ram" is one thing at sea, another on land)."""
    from apps.game.services.movements import SHIPS, TROOPS
    from core.catalogs import TRAINING_UNITS, UNIT_ICON_MAP
    from core.contracts import get_unit_info

    numbered = {str(unit["id"]): unit["name"] for group in TRAINING_UNITS.values() for unit in group}
    told = []
    for code, amount in found:
        if str(code) in numbered:
            name = numbered[str(code)]
            told.append((static(UNIT_ICON_MAP.get(name) or get_unit_info(name)["icon"]), name, name, num(amount)))
            continue
        info = get_unit_info(code)
        name, icon = (SHIPS if ships else TROOPS).get(code.lower()) or (info["name"], info["icon"])
        told.append((static(icon), name, name, num(amount)))
    return format_html_join(" ", '<span class="ikl-res"><img src="{}" alt="{}" title="{}">{}</span>', told)


def action(code) -> str:
    from core.actions import ACTION_CATALOG

    return (ACTION_CATALOG.get(int(code)) or {}).get("name") or f"Ação {code}"


def dur(text) -> str:
    """The agent's "1h 05m" and "40m 43s" in the site's way: "1h 5min", "40min 43s"."""
    return re.sub(r"\b0(\d)", r"\1", re.sub(r"(\d+)m\b", r"\1min", str(text).strip()))


def hour(moment, left) -> str:
    """The site's clock "1h 04min 10s" after the moment of the line."""
    seconds = sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit] for n, unit in re.findall(r"(\d+)\s*([dhms])", str(left)))
    return timezone.localtime(moment + timedelta(seconds=seconds)).strftime("%H:%M")


def building(name) -> tuple[str, str]:
    """(name as it is written, picture) of a building called by its name or by its code in the game."""
    from ..log_format import _building

    return _building(str(name).strip())


def work(name, level) -> SafeString:
    """"Templo", 18 -> Templo 18, in bold."""
    return b(f"{building(name)[0]} {level}".strip())


def cargo(context, total, detail="") -> SafeString:
    """The load under its icons: what the line says ("wood=900 wine=100"), or what the job carries
    when the sum is exactly that; otherwise only the total, never a guess."""
    pairs = [(name, int(amount.replace(",", ""))) for name, amount in re.findall(r"(\w+)=([\d,]+)", detail or "") if name in ICONS]
    if not pairs:
        carried = [(name, amount) for name, amount in context.carries if amount]
        if sum(amount for _, amount in carried) == int(str(total).replace(",", "")):
            pairs = carried
    return resources([(name, amount) for name, amount in pairs if amount]) if pairs else b(num(total))


def route(origin, target) -> SafeString:
    return format_html("{} → {}", b(origin), b(target))


def clock(iso) -> str:
    """"2027-01-02T03:10:00+00:00" -> "às 00:10 de 02/01", in the site's time."""
    from datetime import datetime

    from django.utils import timezone

    try:
        return timezone.localtime(datetime.fromisoformat(str(iso).strip().rstrip("."))).strftime("às %H:%M de %d/%m")
    except ValueError:
        return ""

def missions(text) -> str:
    """"[26, 5]" -> "Invenções e Inspecionar armazém"."""
    names = [MISSIONS.get(int(item), f"missão {item}") for item in re.findall(r"\d+", str(text or ""))]
    return ", ".join(names[:-1]) + (" e " if len(names) > 1 else "") + names[-1] if names else ""


def island(context, island_id) -> str:
    """The island by its coordinates, when the account has a city there."""
    found = context.islands.get(str(island_id))
    return f"ilha {found}" if found else "ilha sem cidade da conta"


def troops(text) -> SafeString:
    """"300 Hoplita, 5× Cozinheiro" -> each unit under its picture; one without a picture goes by its name."""
    from core.catalogs import UNIT_ICON_MAP

    told = []
    for amount, name in re.findall(r"([\d.]+)×? ([^\d,][^,]*)", text or ""):
        icon = UNIT_ICON_MAP.get(name.strip())
        told.append((format_html('<span class="ikl-res"><img src="{0}" alt="{1}" title="{1}">{2}</span>', static(icon), name.strip(), num(amount)) if icon else f"{num(amount)} {name.strip()}",))
    return format_html_join(" ", "{}", told) if told else format_html("{}", text or "")


def why(error) -> str:
    """The reason of a failure as someone who plays reads it: what the game said, or what broke on the way."""
    text = re.sub(r"<[^>]+>", " ", str(error or "")).strip()
    for known, told in REASONS:
        if re.search(known, text, re.I):
            return told
    if re.fullmatch(r"\w*(?:Error|Exception)|'[^']*'", text):       # the name of a failure says nothing to who plays
        return "erro interno"
    said = re.search(r"Server errors for action .*?: \[(.*)\]", text, re.S) or re.search(r"Game error: (.*)", text, re.S)
    if said:
        text = said[1].strip(" '\"")
    text = re.sub(r"\s*\(cidade de origem \d+\)|^\w*(?:Error|Exception): ", "", text)
    return re.sub(r"\s+", " ", re.sub(r"https?://\S+", "", text)).strip(" .")[:200]


def place(context, city_id) -> str:
    """The name of the city, never its number (which stays in the original text)."""
    return context.city(city_id) or "uma cidade que não está mais na conta"
