"""HTTP client for hub API communication."""

import logging
import time
import json
import platform
from datetime import timedelta
from typing import Any

import requests

from .config import settings

RESCHEDULE_RETRY_WAIT = (3, 10)      # seconds before the 2nd and 3rd try of a reschedule

logger = logging.getLogger(__name__)

# limit of an ordinary hub call; the blackbox token has its own budget (N-73)
HUB_TIMEOUT = 15


class BlackboxError(Exception):
    """The hub could not hand over a blackbox token. Never carries the token itself."""

    is_timeout = False


class BlackboxUnavailable(BlackboxError):
    """Hub or ikabotapi could not be reached: fails fast, worth trying again shortly."""


class BlackboxTimeout(BlackboxError):
    """The token was not ready within the time budget: nothing is left running."""

    is_timeout = True


class BlackboxRejected(BlackboxError):
    """The hub refused the request itself (e.g. a locale that is not one): asking again changes nothing."""

    is_final = True


# N-74: what the agent has always presented to the lobby. Used when the hub has no
# regional context configured, is too old to have the endpoint, or cannot be reached.
LEGACY_LOGIN_CONTEXT = {
    "locale_configured": False,
    "locale": "en-GB",
    "gf_lang": "en",
    "accept_language": "en-US,en;q=0.5",
    "timezone_id": "",
}
LOGIN_CONTEXT_TTL = 300      # seconds a fetched context is reused
_login_context_cache: dict = {"at": 0.0, "value": None}


def _agent_image_identity() -> str:
    image = str(settings.agent_image or "").strip()
    digest = str(settings.agent_image_digest or "").strip()
    if image and digest:
        return f"{image}@{digest}"
    if digest:
        return digest
    return image


class HubSession(requests.Session):
    """A pooled connection the hub has just closed (idle keep-alive, a renewed worker) fails with
    "Connection reset" when reused; a read is simply sent again, once. A timeout is not a closed connection.

    N-336: the hub renews each process after ~1000 requests (N-132) and the requests that process had accepted
    but not started are dropped: the proxy answers 502 at once and the hub never ran them. A write answered
    502/503 that fast is sent again once too (a log line failing that way ended ~40 jobs a day as errors).
    A slow 502 or a 504 may mean the hub was still working on it, so a write is never repeated then."""

    _RETRY_METHODS = frozenset({"GET", "HEAD"})
    # the proxy in front of the hub answers these while the hub restarts or renews a process (N-136)
    _RETRY_STATUSES = frozenset({502, 503, 504})
    _WRITE_RETRY_STATUSES = frozenset({502, 503})
    _WRITE_RETRY_WITHIN_SECONDS = 5.0
    _RETRY_PAUSE_SECONDS = 2.0

    @classmethod
    def _dropped_unread(cls, response) -> bool:
        """The proxy answered without the hub running the request: 502/503 within a few seconds."""
        if response.status_code not in cls._WRITE_RETRY_STATUSES:
            return False
        elapsed = getattr(response, "elapsed", None)
        return isinstance(elapsed, timedelta) and elapsed.total_seconds() < cls._WRITE_RETRY_WITHIN_SECONDS

    def request(self, method, url, *args, **kwargs):
        is_read = str(method).upper() in self._RETRY_METHODS
        try:
            response = super().request(method, url, *args, **kwargs)
        except requests.ConnectionError as exc:
            if not is_read or isinstance(exc, requests.Timeout):
                raise
            logger.info("Hub connection dropped on %s %s; sending it again once", method, url.split("?")[0])
            return super().request(method, url, *args, **kwargs)
        if (is_read and response.status_code in self._RETRY_STATUSES) or (not is_read and self._dropped_unread(response)):
            logger.info("Hub answered %s on %s %s; sending it again once", response.status_code, method, url.split("?")[0])
            time.sleep(self._RETRY_PAUSE_SECONDS)
            return super().request(method, url, *args, **kwargs)
        return response


class HubClient:
    """All agent-to-hub communication goes through here."""

    def __init__(self):
        self.base_url = settings.hub_url.rstrip("/")
        self.session = HubSession()
        self.session.headers["X-Agent-Token"] = settings.agent_token
        self.session.headers["X-Agent-Node-ID"] = settings.agent_node_id
        self.session.headers["Content-Type"] = "application/json"

    # ── Registration & Heartbeat ──

    def require_operation(self) -> None:
        from .operation import OperationBlocked
        # No positive cache: expiration/revocation applies at the next outbound
        # game request, including a runner that already holds credentials.
        data = self._get("/api/agent/operation/")
        if data.get("operation_allowed") is not True:
            raise OperationBlocked("Operação bloqueada pelo Hub: " + str(data.get("reason") or "autorização indisponível"))

    def register(self) -> dict:
        """POST /api/agent/register"""
        return self._post("/api/agent/register", {
            "node_id": settings.agent_node_id,
            "agent_name": settings.agent_name,
            "agent_host": platform.node(),
            "agent_version": settings.agent_version,
            "agent_image": _agent_image_identity(),
        })

    def heartbeat(self, external_ip: str = "") -> dict:
        """POST /api/agent/heartbeat"""
        payload: dict = {
            "node_id": settings.agent_node_id,
            "agent_name": settings.agent_name,
            "agent_host": platform.node(),
            "agent_version": settings.agent_version,
            "agent_image": _agent_image_identity(),
        }
        if external_ip:
            payload["external_ip"] = external_ip
        return self._post("/api/agent/heartbeat", payload)

    # ── HTTPS transport (N-106 3b-2): no broker, the hub hands out this node's work ──

    def claim_jobs(self, slots: int) -> dict:
        """POST /api/agent/jobs/claim/ — the node's due jobs (at most ``slots``) and whether manual control is on."""
        return self._post("/api/agent/jobs/claim/", {"node_id": settings.agent_node_id, "slots": max(0, int(slots))})

    def manual_next(self, wait: int = 20) -> dict:
        """GET /api/agent/manual/next/ — waits on the hub up to ``wait`` seconds for a manual-control request."""
        resp = self.session.get(
            self._url("/api/agent/manual/next/"),
            params={"node_id": settings.agent_node_id, "wait": int(wait)},
            timeout=(5, int(wait) + 15),
        )
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def manual_answer(self, request_id: str, answer: dict) -> dict:
        """POST /api/agent/manual/answer/ — the answer to a manual-control request of this node."""
        return self._post("/api/agent/manual/answer/", {"node_id": settings.agent_node_id, "id": request_id, "answer": answer})

    def get_config(self) -> dict:
        """GET /api/agent/config"""
        config = self._get("/api/agent/config", params={"node_id": settings.agent_node_id})
        from core import switches

        switches.update(config)                # N-461
        return config

    # ── Job Lifecycle ──

    def report_status(
        self,
        job_id: str,
        status: str,
        exit_code: int | None = None,
        agent: str = "",
        progress: dict[str, Any] | None = None,
    ) -> dict:
        """POST /api/agent/jobs/{job_id}/status"""
        data: dict[str, Any] = {"status": status}
        if exit_code is not None:
            data["exit_code"] = exit_code
        if agent:
            data["agent"] = agent
        if progress is not None:
            data["progress"] = progress
        return self._post(f"/api/agent/jobs/{job_id}/status", data)

    def report_log(self, job_id: str, level: str, message: str) -> dict:
        """POST /api/agent/jobs/{job_id}/logs"""
        return self._post(f"/api/agent/jobs/{job_id}/logs", {"level": level, "message": message})

    def report_logs(self, job_id: str, logs: list[dict]) -> dict:
        """POST /api/agent/jobs/{job_id}/logs (bulk)"""
        return self._post(f"/api/agent/jobs/{job_id}/logs", logs)

    def reschedule_job(
        self,
        job_id: str,
        delay_seconds: int,
        inputs: dict | None = None,
    ) -> dict:
        """POST /api/agent/jobs/{job_id}/reschedule"""
        payload: dict[str, Any] = {"delay_seconds": delay_seconds}
        if inputs is not None:
            payload["inputs"] = inputs
        # N-377: a 500 or a lost answer here ended the job in error with the action already done in the game
        # (spies on the way). The hub answers a repeated reschedule with the job it already created, so trying
        # again is safe.
        for attempt in range(3):
            try:
                return self._post(f"/api/agent/jobs/{job_id}/reschedule", payload)
            except requests.HTTPError as exc:
                status = getattr(exc.response, "status_code", 0) or 0
                if status < 500 or attempt == 2:
                    raise
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
            logger.warning("Reagendamento de %s falhou no hub; tentando de novo (%d/3)", job_id, attempt + 2)
            time.sleep(RESCHEDULE_RETRY_WAIT[attempt])

    def spawn_job(
        self,
        parent_job_id: str,
        *,
        action_code: int,
        inputs: dict,
        delay_seconds: int = 0,
        timeout_sec: int | None = None,
        game_account_id: str | None = None,
        node_id: str | None = None,
    ) -> dict:
        """POST /api/agent/jobs/{parent_job_id}/spawn/

        Optional game_account_id overrides the parent's GA for the child job.
        Must share the same server_id. Used by WorldSpyRunner to spawn ac=15 jobs
        from different safehouse accounts.

        Optional node_id explicitly routes the child job to a specific node.
        Use when the child account belongs to a different node than the parent.
        """
        payload: dict[str, Any] = {
            "action_code": action_code,
            "inputs": inputs,
            "delay_seconds": max(0, int(delay_seconds)),
        }
        if timeout_sec is not None:
            payload["timeout_sec"] = timeout_sec
        if game_account_id:
            payload["game_account_id"] = str(game_account_id)
        if node_id:
            payload["node_id"] = str(node_id)
        return self._post(f"/api/agent/jobs/{parent_job_id}/spawn", payload)

    def get_job_info(self, job_id: str) -> dict:
        """GET /api/agent/jobs/{job_id}/info/ — returns {job_id, status, action_code, finished}."""
        return self._get(f"/api/agent/jobs/{job_id}/info")

    def notify_parent(self, root_job_id: str, child_done: dict) -> dict:
        """POST /api/agent/jobs/{root_job_id}/notify/

        Mailbox pattern: filho notifica o job raiz da campanha.
        Hub resolve o current_runner_id do root e acorda o fallback atual.
        """
        return self._post(f"/api/agent/jobs/{root_job_id}/notify", {"child_done": child_done})

    def get_construction_support(self, job_id: str) -> dict:
        """GET /api/agent/jobs/{job_id}/construction-support/."""
        return self._get(f"/api/agent/jobs/{job_id}/construction-support")

    def get_transport_support(self, job_id: str) -> dict:
        """GET /api/agent/jobs/{job_id}/construction-support/.

        Reuses the existing root-chain endpoint to inspect active transport jobs.
        """
        return self._get(f"/api/agent/jobs/{job_id}/construction-support")

    def get_construction_reservations(
        self,
        *,
        game_account_id: str,
        city_ids: list[str] | None = None,
        lacking: bool = False,
    ) -> dict:
        params: dict[str, Any] = {}
        if city_ids:
            params["city_ids"] = ",".join(str(city_id).strip() for city_id in city_ids if str(city_id).strip())
        if lacking:
            params["lacking"] = "1"
        return self._get(f"/api/agent/game-accounts/{game_account_id}/construction-reservations", params=params)

    def get_login_cooldown(self, *, game_account_id: str) -> dict:
        return self._get(f"/api/agent/game-accounts/{game_account_id}/login-cooldown")

    def record_login_400(self, *, game_account_id: str, reason: str = "") -> dict:
        return self._post(
            f"/api/agent/game-accounts/{game_account_id}/login-cooldown",
            {"mode": "record_400", "reason": reason},
        )

    def record_login_conflict(self, *, game_account_id: str, reason: str = "") -> dict:
        """GitHub #3: the lobby answered 409 (account busy elsewhere): a short wait that grows (10, 20, 40, 60 min)."""
        return self._post(
            f"/api/agent/game-accounts/{game_account_id}/login-cooldown",
            {"mode": "record_conflict", "reason": reason},
        )

    def clear_login_cooldown(self, *, game_account_id: str) -> dict:
        return self._post(
            f"/api/agent/game-accounts/{game_account_id}/login-cooldown",
            {"mode": "clear"},
        )

    def record_login_vacation(self, *, game_account_id: str) -> dict:
        """The game refused the login because the account is on vacation (N-68)."""
        return self._post(
            f"/api/agent/game-accounts/{game_account_id}/login-cooldown",
            {"mode": "vacation"},
        )

    def record_login_proxy_failure(self, *, game_account_id: str, reason: str = "") -> dict:
        return self._post(
            f"/api/agent/game-accounts/{game_account_id}/login-cooldown",
            {"mode": "record_proxy", "reason": reason},
        )

    def report_exit_ips(self, records: list[dict]) -> dict:
        """N-297: the addresses the game sessions left through, with how many jobs used each."""
        return self._post("/api/agent/exit-ips/", {"records": records})

    def reserve_lobby_proxies(self, *, account_id: str, limit: int = 3, failed: list[str] | None = None) -> dict:
        """N-327: ``failed`` names the lobby proxies a login could not go through; the hub checks them and,
        when none of the lobby's proxies works, attaches the next one (up to 3)."""
        payload = {"limit": max(1, int(limit or 1))}
        if failed:
            payload["failed"] = list(failed)
        return self._post(f"/api/agent/accounts/{account_id}/lobby-proxies", payload)

    def report_lobby_user(self, *, account_id: str, email: str, validated: bool, gameforge_id: str) -> dict:
        """N-409: the e-mail the lobby has for this account."""
        return self._post(f"/api/agent/accounts/{account_id}/lobby-user",
                          {"email": email, "validated": validated, "gameforge_id": gameforge_id})

    def sync_construction_reservations(
        self,
        *,
        job_id: str,
        reservations: dict[str, dict[str, dict[str, int]]],
    ) -> dict:
        return self._post(
            f"/api/agent/jobs/{job_id}/construction-reservations/sync",
            {"mode": "refresh_remaining", "reservations": reservations},
        )

    def apply_construction_reservation_arrival(
        self,
        *,
        job_id: str,
        city_id: str | int,
        resources: dict[str, int],
    ) -> dict:
        return self._post(
            f"/api/agent/jobs/{job_id}/construction-reservations/sync",
            {"mode": "apply_arrival", "city_id": str(city_id), "resources": resources},
        )

    def send_notification(
        self,
        *,
        event: str,
        game_account_id: str | None = None,
        account_id: str | None = None,
        title: str = "",
        body: str = "",
        agent_name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "event": event,
            "title": title,
            "body": body,
            "agent_name": agent_name,
            "metadata": metadata or {},
        }
        if game_account_id:
            payload["game_account_id"] = game_account_id
        if account_id:
            payload["account_id"] = account_id
        return self._post("/api/agent/notify", payload)

    # ── Game Data ──

    def update_snapshot(self, account_id: str, data: dict, game_account_id: str | None = None) -> dict:
        """POST /api/agent/snapshots"""
        payload = {"account_id": account_id, **data}
        if game_account_id:
            payload["game_account_id"] = game_account_id
        return self._post("/api/agent/snapshots", payload)

    def patch_snapshot_building(
        self,
        game_account_id: str,
        city_id: int | str,
        position: int,
        patch: dict,
    ) -> dict:
        """PATCH /api/agent/snapshots/patch-building/ — update one building in the snapshot."""
        return self._patch("/api/agent/snapshots/patch-building", {
            "game_account_id": game_account_id,
            "city_id": str(city_id),
            "position": position,
            "patch": patch,
        })

    def patch_snapshot_resources(
        self,
        game_account_id: str,
        city_id: int | str,
        resources: dict[str, int] | None = None,
        incoming_delta: dict[str, int] | None = None,
    ) -> dict:
        """PATCH /api/agent/snapshots/patch-resources/ - update one city's resource stock."""
        return self._patch("/api/agent/snapshots/patch-resources", {
            "game_account_id": game_account_id,
            "city_id": str(city_id),
            "resources": resources or {},
            "incoming_delta": incoming_delta or {},
        })

    def patch_snapshot_base(
        self,
        game_account_id: str,
        patch: dict[str, Any],
    ) -> dict:
        """PATCH /api/agent/snapshots/patch-base/ - update base_snapshot fields."""
        return self._patch("/api/agent/snapshots/patch-base", {
            "game_account_id": game_account_id,
            "patch": patch or {},
        })

    def patch_snapshot_ships(
        self,
        game_account_id: str,
        *,
        delta_transporters: int = 0,
        delta_freighters: int = 0,
    ) -> dict:
        """PATCH /api/agent/snapshots/patch-ships/ - atomic delta on ship counts.
        Negative pra despachar, positive pra liberar.
        """
        return self._patch("/api/agent/snapshots/patch-ships", {
            "game_account_id": game_account_id,
            "delta_transporters": int(delta_transporters),
            "delta_freighters": int(delta_freighters),
        })

    def patch_snapshot_gold(
        self,
        game_account_id: str,
        *,
        delta_gold: int,
        op_key: str = "",
    ) -> dict:
        """PATCH /api/agent/snapshots/patch-gold/ - atomic gold delta.

        Negative debita (compra), positive credita (venda). op_key torna a
        operacao idempotente em retries.
        """
        return self._patch("/api/agent/snapshots/patch-gold", {
            "game_account_id": game_account_id,
            "delta_gold": int(delta_gold),
            "op_key": str(op_key or ""),
        })

    def retime_root_followup_job(
        self,
        *,
        root_job_id: str,
        action_code: int,
        delay_seconds: int,
        exclude_job_id: str | None = None,
    ) -> dict:
        return self._post("/api/agent/jobs/retime-followup", {
            "root_job_id": root_job_id,
            "action_code": int(action_code),
            "delay_seconds": max(0, int(delay_seconds)),
            "exclude_job_id": exclude_job_id or "",
        })

    def get_snapshot(self, *, game_account_id: str | None = None, account_id: str | None = None) -> dict:
        """GET /api/agent/snapshots/current"""
        params: dict[str, Any] = {}
        if game_account_id:
            params["game_account_id"] = game_account_id
        if account_id:
            params["account_id"] = account_id
        return self._get("/api/agent/snapshots/current", params=params)

    def save_world_dump(
        self,
        *,
        account_id: str,
        islands: list[dict[str, Any]],
        game_account_id: str | None = None,
        source_job_id: str | None = None,
        scope_mode: str = "own_islands",
        title: str = "",
        filters: dict[str, Any] | None = None,
        dump_status: str = "complete",
    ) -> dict:
        payload: dict[str, Any] = {
            "account_id": account_id,
            "scope_mode": scope_mode,
            "title": title,
            "filters": filters or {},
            "islands": islands,
            "dump_status": dump_status,
        }
        if game_account_id:
            payload["game_account_id"] = game_account_id
        if source_job_id:
            payload["source_job_id"] = source_job_id
        return self._post("/api/agent/world-dumps", payload)

    def refresh_island(self, game_account_id: str, island: dict[str, Any]) -> dict:
        """POST /api/agent/worldintel/islands/refresh/ — replace island in latest dump."""
        try:
            return self._post(
                "/api/agent/worldintel/islands/refresh",
                {"game_account_id": game_account_id, "island": island},
            )
        except Exception as e:
            logger.warning("Failed to refresh island: %s", e)
            return {}

    def append_world_dump(
        self,
        dump_id: str,
        islands: list[dict[str, Any]],
        is_final: bool = False,
    ) -> dict:
        return self._post(
            f"/api/agent/world-dumps/{dump_id}/append",
            {"islands": islands, "is_final": is_final},
        )

    def replace_world_dump_islands(
        self,
        dump_id: str,
        islands: list[dict[str, Any]],
    ) -> dict:
        return self._post(
            f"/api/agent/world-dumps/{dump_id}/replace-islands",
            {"islands": islands},
        )

    # ── Session Persistence ──

    def report_session(
        self, game_account_id: str, cookies: dict, lobby_token: str = "", user_agent: str = "",
    ) -> dict:
        """POST /api/agent/sessions/ — persist game session cookies to hub.

        ``user_agent`` is only ever written by the hub when it doesn't have one yet
        for this game account (see N-38) — safe to pass on every call.
        """
        payload: dict[str, Any] = {
            "game_account_id": game_account_id,
            "cookies": cookies,
        }
        if lobby_token:
            payload["lobby_token"] = lobby_token
        if user_agent:
            payload["user_agent"] = user_agent
        try:
            return self._post("/api/agent/sessions", payload)
        except Exception as e:
            logger.warning("Failed to report session: %s", e)
            return {}

    # ── Diplomacy ──

    def get_spy_targets(
        self,
        *,
        only_inactive: bool = True,
        x_min: int | None = None,
        x_max: int | None = None,
        y_min: int | None = None,
        y_max: int | None = None,
        max_total_score: int = 0,
        max_army_score: int = 0,
        skip_if_valid: bool = False,
        missions: list[int] | None = None,
        limit: int = 50,
        game_account_id: str = "",
        intel_ttl_hours: int = 0,
        source_cities: list[str] | None = None,
        pass_since: str = "",
        covered_owners: list[str] | None = None,
        deferred_targets: list[str] | None = None,
        prioritize: bool = False,
        rich_threshold: int = 0,
    ) -> dict:
        """GET /api/agent/worldintel/spy-targets/

        Returns list of WorldDumpCity targets suitable for espionage.
        Automatically excludes own accounts' cities.

        intel_ttl_hours: override TTL for skip_if_valid check (0 = use AppSetting).
        Response: {"targets": [...], "dump_id": "...", "total": N, "busy_source_cities": [...]}
        """
        params: dict[str, Any] = {
            "only_inactive": "1" if only_inactive else "0",
            "limit": limit,
            "skip_if_valid": "1" if skip_if_valid else "0",
        }
        if x_min is not None:
            params["x_min"] = x_min
        if x_max is not None:
            params["x_max"] = x_max
        if y_min is not None:
            params["y_min"] = y_min
        if y_max is not None:
            params["y_max"] = y_max
        if max_total_score:
            params["max_total_score"] = max_total_score
        if max_army_score:
            params["max_army_score"] = max_army_score
        if missions:
            params["missions"] = ",".join(str(m) for m in missions)
        if game_account_id:
            params["game_account_id"] = game_account_id
        if intel_ttl_hours and intel_ttl_hours > 0:
            params["intel_ttl_hours"] = intel_ttl_hours
        if source_cities:
            params["source_cities"] = ",".join(source_cities)
        # N-163: the campaign's pass, the players it already covered, value first
        if pass_since:
            params["pass_since"] = pass_since
        if deferred_targets:
            params["deferred_targets"] = ",".join(deferred_targets)
        if covered_owners:
            params["covered_owners"] = ",".join(covered_owners)
        if prioritize:
            params["prioritize"] = "1"
        if rich_threshold:
            params["rich_threshold"] = rich_threshold
        # the covered players do not fit in a URL (400 from the server): the parameters go in the body
        return self._post("/api/agent/worldintel/spy-targets", params)

    def recommend_combat_force(
        self,
        *,
        enemy_units: dict,
        available_units: dict,
        wall_level: int = 15,
        town_hall_level: int = 1,
        attacker_upgrades: dict | None = None,
        defender_upgrades: dict | None = None,
        max_loss_pct: float = 30.0,
        reserve_pct: float = 25.0,
    ) -> dict:
        """POST /api/agent/combat/recommend/ — fonte única de simulação.
        Mesma lógica do Telegram (battle_land.recommend_attack_force).
        Retorna {can_win, recommended, simulation, note}.
        """
        return self._post("/api/agent/combat/recommend", {
            "enemy_units":       {str(k): v for k, v in (enemy_units or {}).items()},
            "available_units":   {str(k): v for k, v in (available_units or {}).items()},
            "wall_level":        wall_level,
            "town_hall_level":   town_hall_level,
            "attacker_upgrades": attacker_upgrades or {},
            "defender_upgrades": defender_upgrades or {},
            "max_loss_pct":      max_loss_pct,
            "reserve_pct":       reserve_pct,
        }) or {}

    def save_combat_report(self, game_account_id: str, report: dict) -> dict:
        """POST /api/agent/combat/reports/ — save/update a combat report.

        report dict fields (see CombatReport model):
            combat_id, combat_type, result, combat_date, total_rounds,
            source_city_id, source_city_name, target_city_id, target_city_name,
            target_owner, target_owner_id, loot_json, attacker_losses,
            defender_losses, summary_html, detailed_html
        """
        return self._post("/api/agent/combat/reports", {
            "game_account_id": game_account_id,
            **report,
        })

    def plan_barbarian_attack(self, payload: dict) -> dict:
        """POST /api/agent/combat/barbarians/plan/ — the best army against a barbarian village, from the simulator (N-182)."""
        # the simulator tries a few thousand armies: give it more time than the usual calls
        resp = self.session.post(self._url("/api/agent/combat/barbarians/plan/"), json=payload, timeout=90)
        resp.raise_for_status()
        try:
            return resp.json() if resp.content else {}
        except json.JSONDecodeError:
            return {}

    def reinforce_barbarian_battle(self, payload: dict) -> dict:
        """POST /api/agent/combat/barbarians/reinforce/ — a battle against a barbarian village under way: what to send
        so it ends well, from the simulator taking the battle up from its last round (N-182)."""
        resp = self.session.post(self._url("/api/agent/combat/barbarians/reinforce/"), json=payload, timeout=90)
        resp.raise_for_status()
        try:
            return resp.json() if resp.content else {}
        except json.JSONDecodeError:
            return {}

    def raid_training(self, job_id: str, **data) -> dict:
        return self._post(f"/api/agent/jobs/{job_id}/raid-training/", data)

    def get_raid_share(self, job_id: str) -> dict:
        """GET /api/agent/jobs/<id>/raid-share/ (N-378) — {"raids": n, "targets": [...]}: the raids the job's character
        has going, the asking one included, so each takes its part of the merchant ships."""
        return self._get(f"/api/agent/jobs/{job_id}/raid-share/")

    def sea_decision(self, job_id: str, data: dict) -> dict:
        """POST /api/agent/jobs/<id>/sea-decision/ (N-434) — asked right before ships leave: {"activate": [{"name",
        "city_id"}], "state", "left", "reason"}: the miracles to activate first, if any."""
        return self._post(f"/api/agent/jobs/{job_id}/sea-decision/", data)

    def sea_departure(self, job_id: str, data: dict) -> dict:
        """POST /api/agent/jobs/<id>/sea-departure/ (N-434) — ships left: time with and without the bonus, and why."""
        return self._post(f"/api/agent/jobs/{job_id}/sea-departure/", data)

    def get_ships_held(self, game_account_id: str, exclude_job_id: str = "") -> dict:
        """GET /api/agent/ships/held/ (N-378) — {"held": n}: merchant ships in port that are a raid's part; no other
        job loads them (the asking raid's own part left out)."""
        return self._get("/api/agent/ships/held/", {"game_account_id": game_account_id, "exclude_job_id": exclude_job_id})

    def get_troop_reservations(self, game_account_id: str, exclude_job_id: str = "") -> dict:
        """GET /api/agent/troops/reserved/ (N-194) — {"reserved": {city_id: {unit_id: count}}, "islands": {workflow:
        [island ids]}}: the troops no job may use or move (the assault team) and the islands other barbarian jobs farm."""
        return self._get("/api/agent/troops/reserved/", {"game_account_id": game_account_id, "exclude_job_id": exclude_job_id})

    def get_piracy_next(self, game_account_id: str, crew: int | None = None, points: int | None = None) -> dict:
        """GET /api/agent/piracy/next/ — N-211: the month's plan for this account: {"route": {...} | None, "hold": bool}.
        N-254: with the strength and points just read, so the hub decides on the numbers of now."""
        params = {"game_account_id": game_account_id}
        if crew is not None:
            params["crew"] = int(crew)
        if points is not None:
            params["points"] = int(points)
        return self._get("/api/agent/piracy/next/", params)

    def report_piracy_route(self, route_id: str, status: str, message: str = "", seconds: int | None = None) -> dict:
        """POST /api/agent/piracy/routes/<id>/ — N-211: sent | done | failed. N-263: with "sent", the seconds until the
        raid lands on its target."""
        body = {"status": status, "message": message[:250]}
        if seconds:
            body["seconds"] = int(seconds)
        return self._post(f"/api/agent/piracy/routes/{route_id}/", body)

    def piracy_step(self, game_account_id: str, job_id: str, state: dict) -> dict:
        """POST /api/agent/piracy/step/ — N-441: with what was just read in the game, the place wanted in the ranking, how
        many points to convert, whom to raid and what the temporary colonies need."""
        return self._post("/api/agent/piracy/step/", {"game_account_id": game_account_id, "job_id": job_id, "state": state})

    def piracy_report(self, game_account_id: str, job_id: str, report: dict) -> dict:
        """POST /api/agent/piracy/step/ — N-441: what was done: founding, not_founded, founded, fortress, raid, gone, failed."""
        return self._post("/api/agent/piracy/step/", {"game_account_id": game_account_id, "job_id": job_id, "report": report})

    def get_player_marks(self, game_account_id: str) -> dict:
        """GET /api/agent/worldintel/player-marks/ — players the organization marked on that server (N-174/N-175):
        {"multi": [names], "pirate_target": [names]}."""
        return self._get("/api/agent/worldintel/player-marks/", {"game_account_id": game_account_id})

    def update_city_state(
        self,
        game_city_id: str = "",
        state: str = "",
        game_account_id: str | None = None,
        reason: str = "",
        owner_id: str = "",
    ) -> dict:
        """POST /api/agent/worldintel/cities/update-state/

        Update the state of a city in the WorldDump when the spy detects
        the player changed state (vacation, gone, etc.) after the dump was captured.
        Use owner_id to update ALL cities of a player at once.
        state: "vacation" | "inactive_banned" | "gone" | "active" | "inactive"
        """
        payload: dict[str, Any] = {
            "state": state,
            "reason": reason,
        }
        if game_city_id:
            payload["game_city_id"] = game_city_id
        if owner_id:
            payload["owner_id"] = owner_id
        if game_account_id:
            payload["game_account_id"] = game_account_id
        return self._post("/api/agent/worldintel/cities/update-state", payload)

    def update_military_movements(
        self,
        game_account_id: str,
        movements: dict,
        *,
        probe_key: str = "",
    ) -> dict:
        """POST /api/agent/military-movements/ — persist military advisor state."""
        try:
            payload = {
                "game_account_id": game_account_id,
                "movements": movements,
            }
            if probe_key:
                payload["probe_key"] = probe_key
            return self._post("/api/agent/military-movements", payload)
        except Exception as e:
            logger.warning("Failed to update military movements: %s", e)
            return {}

    def get_military_movements(self, game_account_id: str) -> dict:
        """GET /api/agent/military-movements/?game_account_id=<uuid>."""
        try:
            return self._get("/api/agent/military-movements", {
                "game_account_id": game_account_id,
            })
        except Exception as e:
            logger.warning("Failed to get military movements: %s", e)
            return {}

    def scan_raid_alerts(
        self,
        game_account_id: str,
        threshold: int = 50000,
        raid_source_city: str = "",
        raid_transporters: int = 0,
        raid_max_trips: int = 5,
        intel_ttl_hours: int = 24,
    ) -> dict:
        """POST /api/agent/espionage/scan-raid-alerts/

        Hub varre todos reports válidos do server e dispara alertas Telegram
        para cidades acima do threshold que ainda não foram alertadas (ou que
        têm report novo desde último alerta). Idempotente — pode ser chamado
        a cada execução do world spy sem spam.
        """
        try:
            return self._post("/api/agent/espionage/scan-raid-alerts", {
                "game_account_id":   game_account_id,
                "threshold":         threshold,
                "raid_source_city":  raid_source_city,
                "raid_transporters": raid_transporters,
                "raid_max_trips":    raid_max_trips,
                "intel_ttl_hours":   intel_ttl_hours,
            })
        except Exception as e:
            logger.warning("Failed to scan raid alerts: %s", e)
            return {}

    def lookup_city(self, city_id: str, game_account_id: str) -> dict:
        """GET /api/agent/worldintel/city-lookup/ — resolve island_id pra cidade no dump."""
        try:
            return self._get("/api/agent/worldintel/city-lookup",
                             params={"city_id": city_id, "ga_id": game_account_id}) or {}
        except Exception:
            return {}

    # ── N-377: interactions with other players (IP sharing rule) ─────────────
    def interaction_check(self, game_account_id: str, *, city_ids=(), player_ids=(), attack: bool = False,
                          allies: bool = False) -> dict:
        """{key: verdict} -- verdict {ok, code, reason, by, until, player_id, player}. Empty on a hub error
        (the caller goes on: the worst case is a refusal of the game, which is handled)."""
        try:
            resp = self._post("/api/agent/interactions/check", {
                "game_account_id": game_account_id, "city_ids": [str(c) for c in city_ids if c],
                "player_ids": [str(p) for p in player_ids if p], **({"purpose": "attack"} if attack else {}),
                **({"allies": True} if allies else {})})
            return dict((resp or {}).get("verdicts") or {})
        except Exception:
            return {}

    def interaction_record(self, game_account_id: str, kind: str, *, city_id: str = "", player_id: str = "",
                           name: str = "", job_id: str = "", until: str = "") -> None:
        try:
            self._post("/api/agent/interactions/record", {
                "game_account_id": game_account_id, "kind": kind, "city_id": str(city_id or ""),
                "player_id": str(player_id or ""), "name": name, "job_id": job_id or None, "until": until or None})
        except Exception:
            pass

    def interaction_refused(self, game_account_id: str, *, city_id: str = "", player_id: str = "",
                            name: str = "", message: str = "", job_id: str = "") -> dict:
        try:
            return self._post("/api/agent/interactions/refused", {
                "game_account_id": game_account_id, "city_id": str(city_id or ""), "player_id": str(player_id or ""),
                "name": name, "message": message, "job_id": job_id or None}) or {}
        except Exception:
            return {}

    def save_safehouse(self, game_account_id: str, city_id: str, city_name: str, groups: list[dict]) -> None:
        """N-377: what the hideout showed (every spy group of that city) -- the page is already open."""
        try:
            self._post("/api/agent/espionage/safehouse", {
                "game_account_id": game_account_id, "city_id": str(city_id), "city_name": city_name,
                "groups": [{k: g.get(k) for k in ("owner", "city_name", "target_city_id", "count_in_use", "is_waiting",
                                                  "is_travelling", "is_returning", "return_timestamp")}
                           for g in groups or [] if isinstance(g, dict)]})
        except Exception:
            pass

    def list_active_spy_targets(self, game_account_id: str) -> list[dict]:
        """GET /api/agent/jobs/active-spy-targets/?ga_id=X
        Lista alvos com jobs ac=15 ativos pro GA. Usado pra detectar grupos órfãos.
        Retorna: [{target_owner, target_owner_id, target_city_name, target_city_id}, ...]
        """
        try:
            resp = self._get("/api/agent/jobs/active-spy-targets", params={"ga_id": game_account_id})
            return list((resp or {}).get("targets") or [])
        except Exception:
            return []

    def get_missions_covered(
        self,
        target_city_id: str,
        target_owner_id: str = "",
        target_owner: str = "",
        game_account_id: str = "",
        intel_ttl_hours: int = 0,
    ) -> list[int]:
        """GET /api/agent/espionage/missions-covered/ — missions already covered by valid recent reports."""
        params: dict[str, Any] = {"target_city_id": target_city_id}
        if target_owner_id:
            params["target_owner_id"] = target_owner_id
        if target_owner:
            params["target_owner"] = target_owner
        if game_account_id:
            params["game_account_id"] = game_account_id
        if intel_ttl_hours:
            params["intel_ttl_hours"] = intel_ttl_hours
        try:
            resp = self._get("/api/agent/espionage/missions-covered", params=params)
            return [int(m) for m in (resp or {}).get("covered", [])]
        except Exception:
            return []

    def get_latest_spy_intel(
        self,
        target_city_id: str,
        game_account_id: str | None = None,
    ) -> dict:
        """GET /api/agent/espionage/intel/?target_city_id=X

        Returns consolidated intel for the target city from the latest spy reports:
        {
            "resources": {"wood": N, "wine": N, ...},
            "troops":    {"315": 4, "301": 1},
            "fleet":     {"210": 2},
            "wall_level": N,
            "last_updated": "ISO datetime",
        }
        Returns {} if no intel available.
        """
        params: dict[str, Any] = {"target_city_id": target_city_id}
        if game_account_id:
            params["game_account_id"] = game_account_id
        return self._get("/api/agent/espionage/intel", params=params)

    def save_spy_reports(
        self,
        game_account_id: str,
        reports: list[dict],
        job_id: str | None = None,
        action_job_id: str | None = None,
    ) -> dict:
        """POST /api/agent/espionage/reports/

        Upserts a batch of spy reports captured from the safehouse.
        job_id (opcional): vincula os reports ao Job que os capturou.
        Returns {"saved": N, "new_count": N}.
        """
        payload = {"game_account_id": game_account_id, "reports": reports}
        if job_id:
            payload["job_id"] = str(job_id)
        if action_job_id:
            payload["action_job_id"] = str(action_job_id)
        return self._post("/api/agent/espionage/reports", payload)

    def save_diplomacy_messages(self, game_account_id: str, messages: list[dict], friends: list[dict] | None = None) -> dict:
        """POST /api/agent/diplomacy/messages/

        Upserts a batch of diplomacy messages captured from the inbox.
        Each message dict must have at minimum a 'game_msg_id' key.
        Returns {"saved": N, "new_count": N}.
        """
        payload = {"game_account_id": game_account_id, "messages": messages}
        if friends is not None:
            payload["friends"] = friends                    # N-412: absent = not read, [] = no friends
        return self._post("/api/agent/diplomacy/messages", payload)

    # ── Internal Market ──

    def market_order_sell_complete(
        self,
        order_id: str,
        *,
        unit_price: int | None = None,
        price_min: int | None = None,
        price_max: int | None = None,
    ) -> dict:
        """POST /api/agent/market/orders/<uuid>/sell-complete/

        Called by Runner 802 after placing the sell offer in-game.
        Hub creates the buy_job (801) on the buyer's node.
        """
        payload: dict[str, Any] = {}
        if unit_price is not None:
            payload["unit_price"] = unit_price
        if price_min is not None:
            payload["price_min"] = price_min
        if price_max is not None:
            payload["price_max"] = price_max
        return self._post(f"/api/agent/market/orders/{order_id}/sell-complete", payload)

    def market_order_complete(self, order_id: str) -> dict:
        """POST /api/agent/market/orders/<uuid>/complete/

        Called by Runner 801 after the purchase is confirmed in-game.
        """
        return self._post(f"/api/agent/market/orders/{order_id}/complete", {})

    def market_order_fail(self, order_id: str, note: str = "") -> dict:
        """POST /api/agent/market/orders/<uuid>/fail/

        Called by Runner 801 when the purchase failed terminally (e.g. gold
        exhausted after retries) so the order doesn't linger in jobs_running.
        """
        return self._post(f"/api/agent/market/orders/{order_id}/fail", {"note": str(note or "")})

    def create_market_order(
        self,
        game_account_id: str,
        resource_idx: int,
        amount: int,
        unit_price: int = 12,
        preferred_buyer_city_id: int | None = None,
        target_city_id: int | None = None,
        source_job_id: str | None = None,
        source_action_code: int | None = None,
        source_reason: str = "",
        reason_detail: str = "",
        production_eta_seconds: int | None = None,
        missing_resource_keys: str = "",
    ) -> dict:
        """POST /api/agent/market/orders/create/

        Request the hub to create an InternalMarketOrder (matching + sell_job).
        """
        payload = {
            "game_account_id": game_account_id,
            "resource_idx": resource_idx,
            "amount": amount,
            "unit_price": unit_price,
        }
        if preferred_buyer_city_id is not None:
            payload["preferred_buyer_city_id"] = preferred_buyer_city_id
        if target_city_id is not None:
            payload["target_city_id"] = target_city_id
        if source_job_id:
            payload["source_job_id"] = source_job_id
        if source_action_code is not None:
            payload["source_action_code"] = source_action_code
        if source_reason:
            payload["source_reason"] = source_reason
        if reason_detail:
            payload["reason_detail"] = reason_detail
        if production_eta_seconds is not None:
            payload["production_eta_seconds"] = production_eta_seconds
        if missing_resource_keys:
            payload["missing_resource_keys"] = missing_resource_keys
        return self._post("/api/agent/market/orders/create", payload)

    def request_market_intervention(
        self,
        *,
        game_account_id: str,
        source_job_id: str | None,
        payload: dict[str, Any],
    ) -> dict:
        body = dict(payload or {})
        body["game_account_id"] = game_account_id
        if source_job_id:
            body["source_job_id"] = source_job_id
        return self._post("/api/agent/market/interventions/request", body)

    def get_public_market_terms(self, game_account_id: str) -> dict:
        """N-350: {open, internal_open, max_price, min_gold} -- the account's general and internal market terms."""
        return self._get(f"/api/agent/market/public-terms/{game_account_id}")

    def allowed_public_offers(self, *, game_account_id: str, offers: list[dict]) -> list[int]:
        """N-350: the offer cities that belong to no account registered in the hub."""
        body = {"game_account_id": game_account_id,
                "offers": [{"city_id": o.get("city_id"), "player_name": o.get("player_name", "")} for o in offers]}
        return list(self._post("/api/agent/market/public-offers/allowed", body).get("allowed_city_ids") or [])

    def public_offer_limits(self, *, game_account_id: str, offers: list[dict], resource_idx: int) -> dict:
        """N-360: allowed_city_ids without the sellers set aside, and taken = {seller city: what is ours already}."""
        body = {"game_account_id": game_account_id, "resource_idx": int(resource_idx),
                "offers": [{"city_id": o.get("city_id"), "player_name": o.get("player_name", "")} for o in offers]}
        return self._post("/api/agent/market/public-offers/allowed", body) or {}

    def create_public_market_order(self, *, game_account_id: str, target_city_id: int, resource_idx: int,
                                   amount_needed: int, amount_target: int, source_job_id: str | None,
                                   purpose: str = "") -> dict:
        """N-350: a construction plan asks to buy a resource for a city in the general market (N-354: a city of the same
        Branch Office joins the open order; purpose = what asked for it)."""
        return self._post("/api/agent/market/public-orders/create", {
            "game_account_id": game_account_id, "target_city_id": target_city_id, "resource_idx": resource_idx,
            "amount_needed": amount_needed, "amount_target": amount_target, "source_job_id": source_job_id,
            "purpose": purpose,
        })

    def get_public_market_order(self, order_id: str) -> dict:
        """N-354: {status, amount_target, amount_bought, amount_delivered, buyer_city_id, targets} of a general market
        order (it grows when another city joins it)."""
        return self._get(f"/api/agent/market/public-orders/{order_id}")

    def public_market_purchase(self, order_id: str, data: dict) -> dict:
        return self._post(f"/api/agent/market/public-orders/{order_id}/purchase", data)

    def public_market_purchase_update(self, order_id: str, purchase_id: str, data: dict) -> dict:
        return self._post(f"/api/agent/market/public-orders/{order_id}/purchases/{purchase_id}", data)

    def public_market_order_finish(self, order_id: str, *, status: str, reason: str = "") -> dict:
        return self._post(f"/api/agent/market/public-orders/{order_id}/finish", {"status": status, "reason": reason})

    def surplus_sale_state(self, sale_id: str) -> dict:
        """N-356: {status, amount_max, amount_sold, gold_target, gold_received, min_unit_price} of a surplus sale."""
        return self._get(f"/api/agent/market/surplus-sales/{sale_id}")

    def surplus_sale_record(self, sale_id: str, data: dict) -> dict:
        """N-356: one buyer served {buyer_city_id, buyer_city, buyer_player, amount, unit_price, ships}."""
        return self._post(f"/api/agent/market/surplus-sales/{sale_id}", data)

    def surplus_sale_finish(self, sale_id: str, *, status: str, reason: str = "") -> dict:
        return self._post(f"/api/agent/market/surplus-sales/{sale_id}/finish", {"status": status, "reason": reason})

    def save_bm_offer(
        self,
        *,
        game_account_id: str,
        job_id: str,
        city_id: int,
        city_name: str,
        unit_id: int,
        unit_name: str,
        amount: int,
        unit_price: int,
        offer_resource: int = 5,
        game_offer_id: int | None = None,
    ) -> dict:
        """POST /api/agent/market/bm-offers/ — persist a newly listed BM offer."""
        payload = {
            "game_account_id": game_account_id,
            "job_id": job_id,
            "city_id": city_id,
            "city_name": city_name,
            "unit_id": unit_id,
            "unit_name": unit_name,
            "amount": amount,
            "unit_price": unit_price,
            "offer_resource": offer_resource,
        }
        if game_offer_id is not None:
            payload["game_offer_id"] = game_offer_id
        return self._post("/api/agent/market/bm-offers", payload)

    def close_bm_offer(self, offer_hub_id: str) -> dict:
        """POST /api/agent/market/bm-offers/<id>/close/ — mark offer cancelled after removeOffer."""
        return self._post(f"/api/agent/market/bm-offers/{offer_hub_id}/close", {})

    def sync_bm_offers(
        self,
        *,
        game_account_id: str,
        city_id: int,
        active_unit_ids: list[int],
        active_offers: list[dict[str, Any]] | None = None,
    ) -> dict:
        """POST /api/agent/market/bm-offers/sync/ — reconcile active offers."""
        return self._post("/api/agent/market/bm-offers/sync", {
            "game_account_id": game_account_id,
            "city_id": city_id,
            "active_unit_ids": active_unit_ids,
            "active_offers": active_offers or [],
        })

    def save_bm_quotes(
        self,
        *,
        game_account_id: str,
        job_id: str,
        city_id: int,
        city_name: str,
        quotes: list[dict[str, Any]],
    ) -> dict:
        """POST /api/agent/market/bm-quotes/ â€” persist BM unit ranges for one execution."""
        return self._post("/api/agent/market/bm-quotes", {
            "game_account_id": game_account_id,
            "job_id": job_id,
            "city_id": city_id,
            "city_name": city_name,
            "quotes": quotes,
        })

    def get_bm_prices(self) -> list[dict]:
        """GET /api/agent/market/bm-offers/prices/ — return avg price per unit."""
        resp = self._get("/api/agent/market/bm-offers/prices")
        return resp.get("prices", [])

    def save_public_market_scan(self, *, game_account_id: str, job_id: str, scans: list[dict]) -> dict:
        """POST /api/agent/market/public-scan/ — replace what each scanned market sees (N-84)."""
        return self._post("/api/agent/market/public-scan", {
            "game_account_id": game_account_id,
            "job_id": job_id,
            "scans": scans,
        })

    def save_bm_available_offers(
        self,
        *,
        game_account_id: str,
        job_id: str,
        buyer_city_id: int,
        offers: list[dict],
    ) -> dict:
        """POST /api/agent/market/bm-available-offers/ — replace scanned offers for buyer city."""
        return self._post("/api/agent/market/bm-available-offers", {
            "game_account_id": game_account_id,
            "job_id": job_id,
            "buyer_city_id": buyer_city_id,
            "offers": offers,
        })

    # ── Blackbox & Captcha (proxied via hub → ikabotapi) ──

    def get_login_context(self) -> dict:
        """GET /api/agent/login-context — locale, language and timezone every login presents (N-74).

        {"locale_configured", "locale", "gf_lang", "accept_language", "timezone_id"}

        Reused for a few minutes. Any failure (hub unreachable, a hub from before this
        endpoint, an answer that is not what is expected) falls back to what the agent
        always sent: a login never fails because of this call.
        """
        import time as _time

        cached = _login_context_cache["value"]
        if cached is not None and _time.monotonic() - _login_context_cache["at"] < LOGIN_CONTEXT_TTL:
            return dict(cached)
        context = dict(LEGACY_LOGIN_CONTEXT)
        try:
            resp = self.session.get(self._url("/api/agent/login-context"), timeout=HUB_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json() or {}
                if isinstance(data, dict) and isinstance(data.get("locale"), str) and data["locale"].strip():
                    locale = data["locale"].strip()
                    configured = bool(data.get("locale_configured"))
                    context = {
                        "locale_configured": configured,
                        "locale": locale if configured else LEGACY_LOGIN_CONTEXT["locale"],
                        "gf_lang": (str(data.get("gf_lang") or "").strip() or locale.split("-")[0]) if configured else LEGACY_LOGIN_CONTEXT["gf_lang"],
                        "accept_language": (str(data.get("accept_language") or "").strip() or locale) if configured else LEGACY_LOGIN_CONTEXT["accept_language"],
                        "timezone_id": str(data.get("timezone_id") or "").strip(),
                    }
        except Exception as exc:  # noqa: BLE001 - the legacy context is always a valid answer
            logger.warning("Contexto regional do login indisponivel (%s); usando o padrao de sempre", type(exc).__name__)
            return context          # not cached: ask again next time
        _login_context_cache.update({"at": _time.monotonic(), "value": dict(context)})
        return context

    def get_blackbox_token(self, user_agent: str, locale: str = "", timezone_id: str = "") -> str:
        """GET /api/agent/blackbox/token — the login token, generated by ikabotapi behind the hub.

        `locale` / `timezone_id` (N-74): the browser context the token must be generated
        in, the same one presented to the lobby. Empty means ikabotapi's own defaults.

        Has its own time budget (N-73): generating it can take longer than an ordinary
        call. The agent tells the hub how long it will wait (`wait`) and the hub gives
        ikabotapi a little less than that, so the hub always answers first and no
        request is left running after the agent gave up.

        Raises BlackboxUnavailable (could not reach hub/ikabotapi), BlackboxTimeout
        (not ready within the budget) or BlackboxRejected (the hub refused the request,
        e.g. an invalid locale or timezone).
        """
        read_timeout = max(1, int(settings.blackbox_timeout))
        connect_timeout = max(1, int(settings.blackbox_connect_timeout))
        params = {"user_agent": user_agent, "wait": read_timeout}
        if locale:
            params["locale"] = locale
        if timezone_id:
            params["timezone_id"] = timezone_id
        try:
            resp = self.session.get(
                self._url("/api/agent/blackbox/token"),
                params=params,
                timeout=(connect_timeout, read_timeout),
            )
        except requests.exceptions.ConnectionError as exc:      # includes ConnectTimeout
            raise BlackboxUnavailable(f"hub inacessivel ({type(exc).__name__})") from None
        except requests.exceptions.Timeout:
            raise BlackboxTimeout(f"o hub nao respondeu em {read_timeout}s") from None
        if resp.status_code in (502, 503, 504):
            detail = self._error_detail(resp)
            if resp.status_code == 504:
                raise BlackboxTimeout(detail or "ikabotapi nao gerou o blackbox a tempo")
            raise BlackboxUnavailable(detail or f"ikabotapi indisponivel (HTTP {resp.status_code})")
        if resp.status_code == 400:
            raise BlackboxRejected(self._error_detail(resp) or "o hub recusou o pedido do blackbox (HTTP 400)")
        resp.raise_for_status()
        data = resp.json()
        if (locale or timezone_id) and data.get("context_applied") is False:
            logger.warning("Blackbox gerado sem o idioma/fuso pedidos: o ikabotapi em uso nao aceita esses parametros")
        return data.get("token", "")

    @staticmethod
    def _error_detail(resp) -> str:
        """The hub's own explanation of an error answer, when it sent one."""
        try:
            return str((resp.json() or {}).get("error") or "").strip()
        except Exception:
            return ""

    def solve_captcha(self, captcha_type: str, images: dict) -> dict:
        """POST /api/agent/captcha/solve"""
        return self._post("/api/agent/captcha/solve", {"type": captcha_type, "images": images})

    def create_captcha_challenge(
        self,
        captcha_type: str,
        image_b64: str,
        game_account_id: str = "",
        *,
        display_type: str = "",
        extra_data: dict | None = None,
    ) -> dict:
        """Create a captcha challenge. Returns {"solution": str|None, "challenge_id": int|None}."""
        return self._post("/api/agent/captcha/challenge", {
            "type": captcha_type,
            "image_b64": image_b64,
            "game_account_id": game_account_id or "",
            "display_type": display_type or "",
            "extra_data": extra_data or {},
        })

    def report_captcha_result(self, challenge_id: int, accepted: bool) -> dict:
        """POST /api/agent/captcha/challenge/{id}/result — N-164: whether the game took the answer."""
        return self._post(f"/api/agent/captcha/challenge/{int(challenge_id)}/result", {"accepted": bool(accepted)})

    def report_captcha_seen(self, captcha_type: str, game_account_id: str = "") -> dict:
        """POST /api/agent/captcha/seen — N-164: a captcha shown that did not block the action."""
        return self._post("/api/agent/captcha/seen", {"type": captcha_type, "game_account_id": game_account_id or ""})

    def poll_captcha_solution(self, challenge_id: int, timeout_sec: int = 120, interval: int = 10) -> str:
        """Poll until challenge solved or timeout. Returns solution string or empty."""
        import time
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            result = self._get(f"/api/agent/captcha/challenge/{challenge_id}")
            if result.get("status") == "solved":
                return str(result.get("solution") or "")
            if result.get("status") in ("failed", "expired"):
                return ""
            time.sleep(interval)
        return ""

    # ── Generals Bank ──

    def bank_get_config(self, bank_config_id: str) -> dict:
        """GET /api/agent/generals-bank/configs/<id>/"""
        return self._get(f"/api/agent/generals-bank/configs/{bank_config_id}")

    def bank_create_cycle(
        self,
        bank_config_id: str,
        mode: str,
        target_units: dict | None = None,
        manager_job_id: str | None = None,
    ) -> dict:
        """POST /api/agent/generals-bank/cycles/create/"""
        payload: dict[str, Any] = {
            "bank_config_id": bank_config_id,
            "mode": mode,
            "target_units": target_units or {},
        }
        if manager_job_id:
            payload["manager_job_id"] = manager_job_id
        return self._post_answer("/api/agent/generals-bank/cycles/create", payload)

    def bank_get_cycle_status(self, cycle_id: str) -> dict:
        """GET /api/agent/generals-bank/cycles/<id>/status/"""
        return self._get(f"/api/agent/generals-bank/cycles/{cycle_id}/status")

    def bank_update_task(self, task_id: str, *, status: str = "", quantity_done: int | None = None,
                         unit_price: int | None = None, unit_name: str = "", sell_job_id: str = "",
                         failure_reason: str = "", baseline_count: int | None = None) -> dict:
        """POST /api/agent/generals-bank/tasks/<id>/update/"""
        payload: dict[str, Any] = {}
        if status:
            payload["status"] = status
        if quantity_done is not None:
            payload["quantity_done"] = quantity_done
        if unit_price is not None:
            payload["unit_price"] = unit_price
        if unit_name:
            payload["unit_name"] = unit_name
        if sell_job_id:
            payload["sell_job_id"] = sell_job_id
        if failure_reason:
            payload["failure_reason"] = failure_reason[:500]
        if baseline_count is not None:
            payload["baseline_count"] = int(baseline_count)
        return self._post_answer(f"/api/agent/generals-bank/tasks/{task_id}/update", payload)

    def bank_buy_complete(self, cycle_id: str, purchases: list[dict], failed: list[dict] | None = None) -> dict:
        """POST /api/agent/generals-bank/cycles/<id>/buy-complete/ (N-184: with the offers not bought and why)"""
        return self._post(f"/api/agent/generals-bank/cycles/{cycle_id}/buy-complete",
                          {"purchases": purchases, "failed": failed or []})

    def bank_cycle_complete(self, cycle_id: str) -> dict:
        """POST /api/agent/generals-bank/cycles/<id>/complete/"""
        return self._post(f"/api/agent/generals-bank/cycles/{cycle_id}/complete", {})

    def bank_cycle_fail(self, cycle_id: str, note: str) -> dict:
        """POST /api/agent/generals-bank/cycles/<id>/fail/"""
        return self._post(f"/api/agent/generals-bank/cycles/{cycle_id}/fail", {"note": note})

    # ── Internal ──

    def _url(self, path: str) -> str:
        """Ensure trailing slash for Django's APPEND_SLASH."""
        if not path.endswith("/"):
            path += "/"
        return f"{self.base_url}{path}"

    def _post_answer(self, path: str, data: Any) -> dict:
        """N-184: like _post, but the hub's answer to a refused request (400, 404, 409: an active cycle, no composition)
        comes back to the runner, which decides what to do, instead of an exception it never read."""
        resp = self.session.post(self._url(path), json=data, timeout=HUB_TIMEOUT)
        if 400 <= resp.status_code < 500:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            return {**(body if isinstance(body, dict) else {}), "ok": False, "http_status": resp.status_code,
                    "error": (body or {}).get("error") if isinstance(body, dict) and body.get("error") else f"http_{resp.status_code}"}
        resp.raise_for_status()
        return resp.json()

    def _get(self, path: str, params: dict | None = None) -> dict:
        resp = self.session.get(self._url(path), params=params, timeout=HUB_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def _patch(self, path: str, data: Any) -> dict:
        resp = self.session.patch(self._url(path), json=data, timeout=HUB_TIMEOUT)
        resp.raise_for_status()
        if not resp.content:
            return {}
        try:
            return resp.json()
        except json.JSONDecodeError:
            return {}

    def _post(self, path: str, data: Any) -> dict:
        resp = self.session.post(self._url(path), json=data, timeout=HUB_TIMEOUT)
        resp.raise_for_status()
        if not resp.content:
            return {}
        try:
            return resp.json()
        except json.JSONDecodeError:
            return {}
