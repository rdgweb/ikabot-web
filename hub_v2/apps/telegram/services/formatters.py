"""
Message formatters for Telegram notifications.

Uses customizable templates stored in NotificationTemplate model.
Templates have separate title_template and body_template fields
with variables like {action_name}, {ga_name}, {server_id}, etc.

Supported HTML tags: <b>, <i>, <u>, <s>, <code>, <pre>, <a href="">
"""

import html
import logging

logger = logging.getLogger(__name__)


def format_message(event_key: str, game_account=None, *, table: str = "", after: str = "", **kwargs) -> str:
    """The text of the notice; N-449: `table` goes below it with its columns aligned, and `after` below the table."""
    text = _format(event_key, game_account, **kwargs)
    if table:
        text += f"\n\n<pre>{html.escape(table)}</pre>"
    return text + ("\n" + html.escape(after) if after else "")


def _format(event_key: str, game_account=None, **kwargs) -> str:
    """
    Format a notification message for a given event type.

    Loads the NotificationTemplate from DB and renders with context: the text the
    account has of its own (N-104) when there is one, else the global text.
    Falls back to a richer generic format if no template exists.
    """
    if event_key == "combat_report":
        from .combat import combat_context

        kwargs = combat_context(kwargs)
    if event_key == "island_monitor":
        from .digests import island_context

        kwargs = island_context(kwargs)

    try:
        from apps.telegram.models import NotificationTemplate

        tpl = NotificationTemplate.for_event(event_key, game_account)
        if tpl:
            return tpl.render(**kwargs)
    except Exception as exc:
        logger.warning("Failed to load template for %s: %s", event_key, exc)

    def _e(v): return html.escape(str(v)) if v else ""

    action_name = _e(kwargs.get("action_name") or event_key)
    ga_name = _e(kwargs.get("ga_name") or "")
    server_id = _e(kwargs.get("server_id") or "")
    account_name = _e(kwargs.get("account_name") or "")
    node_name = _e(kwargs.get("node_name") or "")
    body = _e(kwargs.get("body") or "")
    status = _e(kwargs.get("status") or "")
    exit_code = _e(kwargs.get("exit_code") or "")
    error = _e(kwargs.get("error") or "")
    job_id = _e(kwargs.get("job_id") or "")

    title_map = {
        "attack_alert": ("Alerta de ataque", "\u26a0\ufe0f"),
        "job_failed": (f"{action_name} falhou", "\u274c"),
        "job_done": (f"{action_name} concluido", "\u2705"),
        "build_complete": ("Construcao concluida", "\U0001f3d7\ufe0f"),
        "research_complete": ("Pesquisa concluida", "\U0001f4a1"),
        "low_wine": ("Vinho baixo", "\U0001f377"),
        "daily_summary": ("Resumo diario", "\U0001f4ca"),
        "diplomacy_message": ("Mensagem de diplomacia", "\U0001f4e8"),
        "cinema_available": ("Cineteatro disponivel", "\U0001f3ac"),
        "combat_report": (_e(kwargs.get("headline")) or "Relatório de combate", "⚔️"),
        "proxy_change": ("Proxies: verificacao automatica", "\U0001f501"),
        "barbarian_farm": (_e(kwargs.get("title")) or "Bárbaros: reforço", "\u2694\ufe0f"),
        "piracy_cycle": (_e(kwargs.get("title")) or "Ciclo de pirataria", "\U0001f3f4\u200d\u2620\ufe0f"),
        "raid_ended": (_e(kwargs.get("title")) or "Roubo encerrado", "\U0001f3f3\ufe0f"),
    }
    title, icon = title_map.get(event_key, (action_name, "\U0001f514"))
    if event_key == "combat_report":
        body = _e("\n".join(str(part) for part in (kwargs.get("versus"), kwargs.get("losses"), kwargs.get("loot_line")) if part))

    lines = [f"{icon} <b>{title}</b>"]
    meta_line = " | ".join(part for part in [ga_name or account_name, server_id, node_name] if part)
    if meta_line:
        lines.append(meta_line)
    if body:
        lines.extend(line for line in body.splitlines() if line.strip())
    if status:
        lines.append(f"Status: <code>{status}</code>")
    if exit_code:
        lines.append(f"Exit: <code>{exit_code}</code>")
    if error:
        lines.append(f"Erro: <code>{error}</code>")
    if job_id:
        lines.append(f"Job: <code>{job_id}</code>")
    return "\n".join(lines)
