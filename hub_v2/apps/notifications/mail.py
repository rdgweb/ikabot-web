"""N-439: every e-mail of the hub leaves here, in one look and with the person's name.

Callers write plain text, which also goes as the text version. Blank lines separate blocks; in the HTML version
- a block whose last line is an address of this site becomes a button (the line above it, "Criar conta:", is its label);
- lines starting with "• " and written "Rótulo: valor" become a small table.
Anything else is a paragraph, escaped. Only this site's own addresses ever become a button.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings
from django.core.mail import send_mail as deliver
from django.template.loader import render_to_string

TONES = {"info": "#2f6690", "plan": "#a67c2e", "win": "#4d7a3a", "alert": "#a8442f"}
WORDS = {
    "pt": {"hello": "Olá, {}!", "open": "Abrir no IkaHub", "to": "Enviado para {}", "org": "Organização {}", "site": "Abrir o IkaHub",
           "help": "Suporte"},
    "en": {"hello": "Hello, {}!", "open": "Open in IkaHub", "to": "Sent to {}", "org": "Organization {}", "site": "Open IkaHub",
           "help": "Support"},
}


def _site() -> str:
    return (getattr(settings, "SITE_URL", "") or getattr(settings, "HUB_PUBLIC_URL", "") or "").rstrip("/")


def _own_address(line: str, site: str) -> bool:
    if not line.startswith(("http://", "https://")) or any(c.isspace() for c in line):
        return False
    found, own = urlsplit(line), urlsplit(site)
    return bool(own.netloc) and (found.scheme, found.netloc) == (own.scheme, own.netloc)


def blocks_of(text: str, site: str, open_label: str) -> list[dict]:
    out = []
    for part in str(text or "").replace("\r\n", "\n").split("\n\n"):
        lines = [line.strip() for line in part.split("\n") if line.strip()]
        if not lines:
            continue
        if all(line.startswith("• ") and ": " in line for line in lines):
            out.append({"kind": "facts", "rows": [line[2:].split(": ", 1) for line in lines]})
        elif _own_address(lines[-1], site):
            label = lines[-2].rstrip(":") if len(lines) > 1 and lines[-2].endswith(":") and len(lines[-2]) <= 40 else ""
            before = lines[:-2] if label else lines[:-1]
            if before:
                out.append({"kind": "text", "text": "\n".join(before)})
            out.append({"kind": "button", "url": lines[-1], "label": label or open_label})
        else:
            out.append({"kind": "text", "text": "\n".join(lines)})
    return out


def person_name(user) -> str:
    return " ".join(str(getattr(user, "first_name", "") or user.get_username()).split())[:60] if user is not None else ""


def one_line(value) -> str:
    """A name chosen by somebody, safe inside a sentence of the message."""
    return " ".join(str(value or "").split())[:120]


def send_mail(subject, text, from_email, to, *, user=None, name="", organization=None, title="", label="", tone="info",
              lang="pt", footer="", links=(), site="") -> int:
    """Django's send_mail with the hub's look. `user` (or `name`) is greeted; the site's address may come from the request."""
    lang = "pt" if str(lang or "pt").lower().startswith("pt") else "en"
    words, site = WORDS[lang], (site or _site()).rstrip("/")
    name = name or person_name(user)
    greeting = words["hello"].format(name) if name else ""
    org = one_line(getattr(organization, "name", organization))
    subject = one_line(subject)
    title = one_line(title) or subject
    blocks = blocks_of(text, site, words["open"])
    signed = footer or " · ".join(part for part in (words["to"].format(name) if name else "", words["org"].format(org) if org else "") if part)
    shown = list(links) or [(words["site"], "/"), (words["help"], "/suporte/")]
    logo = f"{site}{settings.STATIC_URL}pwa/icon-192.png" if site.startswith("https://") and settings.STATIC_URL.startswith("/") else ""
    html = render_to_string("email/message.html", {
        "html_lang": "pt-BR" if lang == "pt" else "en", "title": title, "greeting": greeting, "blocks": blocks, "label": label,
        "color": TONES.get(tone, TONES["info"]), "logo": logo, "footer": signed,
        "preview": next((b["text"] for b in blocks if b["kind"] == "text"), "")[:140],
        "links": [(text_, f"{site}{path}") for text_, path in shown] if site else []})
    plain = "\n\n".join(part for part in (greeting, str(text or "").strip(), signed, "IkaHub") if part)
    return deliver(subject, plain, from_email, to, html_message=html)
