"""
Agent API views: account snapshots, blackbox token proxy, captcha proxy.

All endpoints require X-Agent-Token authentication.
"""

import logging

import requests as http_requests
from django.conf import settings
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, inline_serializer
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import serializers as drf_serializers

from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent
from apps.accounts.models import Account, GameAccount
from apps.game.models import AccountSnapshot, AccountSnapshotHistory
from apps.game.services.dashboard_cache import bump_dashboard_cache_version
from apps.game.services.login_context import InvalidLoginContext, clean_locale, clean_timezone, login_context

from .serializers import (
    CaptchaSolveSerializer,
    CurrentSnapshotResponseSerializer,
    SnapshotResponseSerializer,
    SnapshotUpdateSerializer,
)

logger = logging.getLogger(__name__)

# Timeout for proxied requests to the ikabotapi container (captcha solving)
_IKABOTAPI_TIMEOUT = 90

# Blackbox token (N-73): one time budget shared by agent, hub and ikabotapi.
BLACKBOX_CONNECT_TIMEOUT = 5      # ikabotapi down or unreachable must fail fast
BLACKBOX_DEFAULT_BUDGET = 45      # seconds ikabotapi gets to produce the token (usually ~3s)
BLACKBOX_MAX_BUDGET = 100         # must stay below the HTTP server worker timeout (gunicorn --timeout 120)
BLACKBOX_MIN_BUDGET = 3
BLACKBOX_ANSWER_MARGIN = 8        # the hub answers this long before the agent stops waiting


def blackbox_budget(agent_wait=None) -> int:
    """Seconds ikabotapi gets to produce a token for this request.

    The system setting `blackbox_timeout_seconds` is the hub's own limit. An agent
    that says how long it will wait (`wait`) gets an answer a little before that,
    so it never abandons a generation that is still running.
    """
    from apps.settings_app.utils import get_int_setting

    budget = max(BLACKBOX_MIN_BUDGET, min(BLACKBOX_MAX_BUDGET, get_int_setting("blackbox_timeout_seconds", BLACKBOX_DEFAULT_BUDGET)))
    try:
        wait = int(agent_wait)
    except (TypeError, ValueError):
        wait = 0
    if wait > 0:
        budget = max(BLACKBOX_MIN_BUDGET, min(budget, wait - BLACKBOX_ANSWER_MARGIN))
    return budget

_IMAGE_MAGICS = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def _is_image_bytes(raw: bytes) -> bool:
    """A captcha must be a real image: an agent once sent the game's JSON answer
    as the picture, and thousands of those broke the solver and Telegram (N-83)."""
    return bool(raw) and any(raw.startswith(magic) for magic in _IMAGE_MAGICS)

# Helper: resolve Telegram chat_id for a game_account (or global fallback)


def _resolve_telegram_chat_id(game_account=None) -> str | None:
    """The chat of the game account, else its organization's (N-106: never another organization's)."""
    from apps.telegram.services.config import config_for, destination_chat, platform_bot

    if game_account:
        return destination_chat(game_account) or None
    if not platform_bot().is_active:
        return None
    config = config_for()
    return (config.chat_id or None) if config else None


class UpdateSnapshotView(APIView):
    """
    POST /api/agent/snapshots/

    Agent sends the latest game state for an account.
    Creates or updates the current ``AccountSnapshot`` and appends
    a record to ``AccountSnapshotHistory`` for analytics.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = SnapshotUpdateSerializer

    @extend_schema(
        request=SnapshotUpdateSerializer,
        responses={200: SnapshotResponseSerializer, 201: SnapshotResponseSerializer},
    )
    def post(self, request):
        serializer = SnapshotUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        game_account = None
        account = None

        # Resolve game_account and account from the payload
        game_account_id = data.get("game_account_id")
        account_id = data.get("account_id")

        if game_account_id:
            try:
                game_account = GameAccount.objects.select_related(
                    "account__node"
                ).get(pk=game_account_id)
                account = game_account.account
            except GameAccount.DoesNotExist:
                return Response(
                    {"error": "GameAccount not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        elif account_id:
            # Backward compat: old agents send only account_id
            try:
                account = Account.objects.select_related("node").get(
                    pk=account_id,
                )
            except Account.DoesNotExist:
                return Response(
                    {"error": "Account not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        else:
            return Response(
                {"error": "Either account_id or game_account_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        base_snapshot = dict(data["base_snapshot"] or {})
        short_read = base_snapshot.pop("short_read", None)      # N-461: a count for Configurações, not account data
        if short_read and game_account:
            from apps.settings_app.proxy_saving import record_comparison

            record_comparison(game_account.pk, short_read)
        cities = data["cities"]
        military = data.get("military", {})
        source_job_id = data.get("source_job_id")

        from django.utils import timezone as _tz
        lookup = {"game_account": game_account} if game_account else {"account": account, "game_account__isnull": True}
        existing_snapshot = AccountSnapshot.objects.filter(**lookup).first()
        existing_base_snapshot = dict(getattr(existing_snapshot, "base_snapshot", {}) or {})

        # Preserve incremental fields populated by specialized runners when a full
        # check_status payload does not include them.
        if "unit_improvements" not in base_snapshot and existing_base_snapshot.get("unit_improvements"):
            base_snapshot["unit_improvements"] = existing_base_snapshot["unit_improvements"]
        # N-329: the barracks/shipyard queues come only from the training jobs (the military view has no queue)
        # N-332: and so do the unit costs those jobs read in the barracks/shipyard (citizens included)
        # N-347: and the Workshop reading comes only from 1203/1205
        for key in ("training_queue_troops", "training_queue_fleet", "unit_costs_troops", "unit_costs_fleet", "workshop"):
            if key not in base_snapshot and existing_base_snapshot.get(key):
                base_snapshot[key] = existing_base_snapshot[key]

        # Alliance readings have their own clock and are scoped to the character.
        base_snapshot.pop("embassy", None)
        base_snapshot.pop("alliance_forms", None)
        if existing_base_snapshot.get("alliance_forms"):
            base_snapshot["alliance_forms"] = existing_base_snapshot["alliance_forms"]       # N-351: screens read by 704
        if "embassy" in existing_base_snapshot:
            from apps.game.alliance_sync import current
            base_snapshot["embassy"] = current({**base_snapshot, "embassy": existing_base_snapshot["embassy"]})

        # Upsert current snapshot
        snapshot, created = AccountSnapshot.objects.update_or_create(
            **lookup,
            defaults={
                "account": account,
                "game_account": game_account,
                "base_snapshot": base_snapshot,
                "cities": cities,
                "military": military,
                "source_job_id": source_job_id,
                # Full check_status snapshot — mark this as a complete refresh
                "full_snapshot_updated_at": _tz.now(),
            },
        )

        if game_account and base_snapshot.get("free_transporters"):
            from apps.jobs.services.raid_ships import recheck_waiting_colony, recheck_waiting_raids
            try:
                recheck_waiting_raids(game_account.pk, base_snapshot["free_transporters"])
            except Exception:
                logger.exception("Could not advance merchant retry for %s", game_account.pk)
            try:
                recheck_waiting_colony(game_account.pk, base_snapshot["free_transporters"])
            except Exception:
                logger.exception("Could not advance the waiting colony of %s", game_account.pk)

        # Append to history for resource tracking
        from django.utils import timezone

        AccountSnapshotHistory.objects.create(
            account=account,
            game_account=game_account,
            base_snapshot={k: v for k, v in base_snapshot.items() if k not in ("embassy", "alliance_forms")},
            cities=cities,
            military=military,
            captured_at=timezone.now(),
        )
        bump_dashboard_cache_version()

        logger.info(
            "Snapshot %s for %s (created=%s)",
            "created" if created else "updated",
            game_account.pk if game_account else account.pk,
            created,
        )

        return Response(
            SnapshotResponseSerializer({
                "ok": True,
                "account_id": str(account.pk),
                "created": created,
            }).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PatchSnapshotBuildingView(APIView):
    """PATCH /api/agent/snapshots/patch-building/

    Surgically updates one building entry in the snapshot after a construction
    action, so the snapshot immediately reflects the ongoing build without
    waiting for the next full check_status run.

    Body: {game_account_id, city_id, position, patch: {building, level, is_upgrading, construction_end_at}}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def patch(self, request):
        from django.utils import timezone

        game_account_id = str(request.data.get("game_account_id") or "").strip()
        city_id = str(request.data.get("city_id") or "").strip()
        position = request.data.get("position")
        patch = request.data.get("patch") or {}

        if not game_account_id or not city_id or position is None:
            return Response(
                {"error": "game_account_id, city_id and position are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            position = int(position)
        except (TypeError, ValueError):
            return Response({"error": "position must be an integer"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            snapshot = AccountSnapshot.objects.get(game_account__id=game_account_id)
        except AccountSnapshot.DoesNotExist:
            return Response({"error": "snapshot not found"}, status=status.HTTP_404_NOT_FOUND)

        cities = snapshot.cities or []
        patched = False
        for city in cities:
            if str(city.get("id") or "") == city_id:
                for building in city.get("buildings") or []:
                    if int(building.get("position", -1)) == position:
                        building.update({k: v for k, v in patch.items() if v is not None})
                        patched = True
                        break
                break

        if not patched:
            return Response({"error": "city or building position not found"}, status=status.HTTP_404_NOT_FOUND)

        snapshot.cities = cities
        snapshot.updated_at = timezone.now()
        snapshot.save(update_fields=["cities", "updated_at"])
        bump_dashboard_cache_version()

        logger.info("Snapshot building patched: ga=%s city=%s pos=%d", game_account_id, city_id, position)
        return Response({"ok": True, "patched": True})


class PatchSnapshotResourcesView(APIView):
    """PATCH /api/agent/snapshots/patch-resources/

    Updates resource fields for one city without running a full check_status.
    Body: {
      game_account_id, city_id,
      resources: {wood, wine, marble, crystal, sulfur},
      incoming_delta: {wood, wine, marble, crystal, sulfur}
    }
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    RESOURCE_KEYS = ("wood", "wine", "marble", "crystal", "sulfur")
    CURRENT_RESOURCE_KEYS = {
        "wood": "resource",
        "wine": "1",
        "marble": "2",
        "crystal": "3",
        "sulfur": "4",
    }

    def patch(self, request):
        from django.db import transaction
        from django.utils import timezone

        game_account_id = str(request.data.get("game_account_id") or "").strip()
        city_id = str(request.data.get("city_id") or "").strip()
        resources = request.data.get("resources") or {}
        incoming_delta = request.data.get("incoming_delta") or {}

        if not game_account_id or not city_id:
            return Response(
                {"error": "game_account_id and city_id are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(resources, dict):
            return Response({"error": "resources must be an object"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(incoming_delta, dict):
            return Response({"error": "incoming_delta must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        patch: dict[str, int] = {}
        for key in self.RESOURCE_KEYS:
            if key not in resources:
                continue
            try:
                patch[key] = max(0, int(float(resources.get(key) or 0)))
            except (TypeError, ValueError):
                return Response({"error": f"{key} must be numeric"}, status=status.HTTP_400_BAD_REQUEST)

        incoming_patch: dict[str, int] = {}
        for key in self.RESOURCE_KEYS:
            if key not in incoming_delta:
                continue
            try:
                incoming_patch[key] = int(float(incoming_delta.get(key) or 0))
            except (TypeError, ValueError):
                return Response({"error": f"incoming_delta.{key} must be numeric"}, status=status.HTTP_400_BAD_REQUEST)

        if not patch and not incoming_patch:
            return Response({"error": "no resource fields to patch"}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            try:
                snapshot = AccountSnapshot.objects.select_for_update().get(game_account__id=game_account_id)
            except AccountSnapshot.DoesNotExist:
                return Response({"error": "snapshot not found"}, status=status.HTTP_404_NOT_FOUND)

            cities = snapshot.cities or []
            patched = False
            for city in cities:
                if str(city.get("id") or "") != city_id:
                    continue
                city.update(patch)
                current_resources = city.get("current_resources")
                if not isinstance(current_resources, dict):
                    current_resources = {}
                    city["current_resources"] = current_resources
                for key, amount in patch.items():
                    current_resources[self.CURRENT_RESOURCE_KEYS[key]] = amount
                incoming_resources = city.get("incoming_resources")
                if not isinstance(incoming_resources, dict):
                    incoming_resources = {}
                    city["incoming_resources"] = incoming_resources
                for key, delta in incoming_patch.items():
                    incoming_resources[key] = max(0, int(incoming_resources.get(key) or 0) + int(delta))
                patched = True
                break

            if not patched:
                return Response({"error": "city not found"}, status=status.HTTP_404_NOT_FOUND)

            snapshot.cities = cities
            snapshot.updated_at = timezone.now()
            snapshot.save(update_fields=["cities", "updated_at"])
            bump_dashboard_cache_version()

        logger.info(
            "Snapshot resources patched: ga=%s city=%s resources=%s",
            game_account_id,
            city_id,
            {"resources": sorted(patch.keys()), "incoming_delta": incoming_patch},
        )
        return Response({"ok": True, "patched": True, "resources": patch, "incoming_delta": incoming_patch})


class PatchSnapshotBaseView(APIView):
    """PATCH /api/agent/snapshots/patch-base/

    Updates selected base_snapshot fields without running a full check_status.
    Body: {game_account_id, patch: {gold, income, ...}}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def patch(self, request):
        from django.db import transaction
        from django.utils import timezone

        game_account_id = str(request.data.get("game_account_id") or "").strip()
        patch = request.data.get("patch") or {}

        if not game_account_id:
            return Response({"error": "game_account_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(patch, dict) or not patch:
            return Response({"error": "patch must be a non-empty object"}, status=status.HTTP_400_BAD_REQUEST)

        normalized_patch: dict[str, object] = {}
        for key, value in patch.items():
            if key in {"gold", "income", "upkeep", "scientists_upkeep", "god_gold_result", "bad_tax_accountant"}:
                try:
                    normalized_patch[key] = int(float(value or 0))
                except (TypeError, ValueError):
                    return Response({"error": f"{key} must be numeric"}, status=status.HTTP_400_BAD_REQUEST)
            else:
                normalized_patch[key] = value

        with transaction.atomic():
            try:
                snapshot = AccountSnapshot.objects.select_for_update().get(game_account__id=game_account_id)
            except AccountSnapshot.DoesNotExist:
                return Response({"error": "snapshot not found"}, status=status.HTTP_404_NOT_FOUND)

            base_snapshot = dict(snapshot.base_snapshot or {})
            if ("embassy" in normalized_patch or "alliance_forms" in normalized_patch) and \
                    str(snapshot.account.node_id) != getattr(request._request, "agent_node_id", ""):
                return Response({"error": "wrong node"}, status=403)
            if "alliance_forms" in normalized_patch:
                # N-351: one screen per action -- each patch replaces only the actions it brings
                forms = normalized_patch["alliance_forms"]
                normalized_patch["alliance_forms"] = {**(base_snapshot.get("alliance_forms") or {}),
                                                      **(forms if isinstance(forms, dict) else {})}
            if "embassy" in normalized_patch:
                new = normalized_patch["embassy"]
                old = base_snapshot.get("embassy") or {}
                pending = old.get("request")
                if new and pending and new.get("completed") != pending["token"]:
                    new["request"] = pending
            base_snapshot.update(normalized_patch)
            snapshot.base_snapshot = base_snapshot
            snapshot.updated_at = timezone.now()
            snapshot.save(update_fields=["base_snapshot", "updated_at"])
            bump_dashboard_cache_version()

        if isinstance(normalized_patch.get("piracy_highscore"), dict):
            # N-441: the ranking of the day, kept apart from the snapshot (which only has the last reading)
            from apps.piracy import ranking
            try:
                ranking.record(snapshot.game_account, normalized_patch["piracy_highscore"])
            except Exception:
                logger.exception("Piracy ranking not kept: ga=%s", game_account_id)

        logger.info("Snapshot base patched: ga=%s keys=%s", game_account_id, sorted(normalized_patch.keys()))
        return Response({"ok": True, "patched": True, "base_snapshot": normalized_patch})


class PatchSnapshotShipsView(APIView):
    """PATCH /api/agent/snapshots/patch-ships/

    Aplica deltas atomicamente nos contadores free_transporters/free_freighters
    do base_snapshot. Permite refletir dispatches/retornos sem esperar ac=100.

    Body: {game_account_id, delta_transporters: int, delta_freighters: int}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def patch(self, request):
        from django.db import transaction
        from django.utils import timezone

        ga_id = str(request.data.get("game_account_id") or "").strip()
        try:
            delta_t = int(request.data.get("delta_transporters") or 0)
            delta_f = int(request.data.get("delta_freighters") or 0)
        except (TypeError, ValueError):
            return Response({"error": "deltas must be int"}, status=status.HTTP_400_BAD_REQUEST)
        if not ga_id:
            return Response({"error": "game_account_id required"}, status=status.HTTP_400_BAD_REQUEST)
        if delta_t == 0 and delta_f == 0:
            return Response({"ok": True, "no_change": True})

        with transaction.atomic():
            try:
                snapshot = AccountSnapshot.objects.select_for_update().get(game_account__id=ga_id)
            except AccountSnapshot.DoesNotExist:
                return Response({"error": "snapshot not found"}, status=status.HTTP_404_NOT_FOUND)

            base = dict(snapshot.base_snapshot or {})
            free_t = max(0, int(base.get("free_transporters") or 0) + delta_t)
            free_f = max(0, int(base.get("free_freighters") or 0) + delta_f)
            max_t = int(base.get("max_transporters") or 0)
            max_f = int(base.get("max_freighters") or 0)
            # Clamp to max
            if max_t > 0:
                free_t = min(free_t, max_t)
            if max_f > 0:
                free_f = min(free_f, max_f)
            base["free_transporters"] = free_t
            base["free_freighters"] = free_f
            snapshot.base_snapshot = base
            snapshot.updated_at = timezone.now()
            snapshot.save(update_fields=["base_snapshot", "updated_at"])
            bump_dashboard_cache_version()

        logger.info("Snapshot ships patched: ga=%s dt=%+d df=%+d → t=%d f=%d",
                    ga_id, delta_t, delta_f, free_t, free_f)
        return Response({"ok": True, "free_transporters": free_t, "free_freighters": free_f})


class PatchSnapshotGoldView(APIView):
    """PATCH /api/agent/snapshots/patch-gold/

    Aplica delta atomico no ouro do base_snapshot (compra interna debita o
    comprador, venda credita o vendedor) sem esperar um check_status completo.

    Idempotente por op_key: a mesma operacao (ex. mesma leg de compra em retry)
    nao aplica o delta duas vezes.

    Body: {game_account_id, delta_gold: int, op_key: str}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    _MAX_OP_KEYS = 30

    def patch(self, request):
        from django.db import transaction
        from django.utils import timezone

        ga_id = str(request.data.get("game_account_id") or "").strip()
        op_key = str(request.data.get("op_key") or "").strip()
        try:
            delta_gold = int(request.data.get("delta_gold") or 0)
        except (TypeError, ValueError):
            return Response({"error": "delta_gold must be int"}, status=status.HTTP_400_BAD_REQUEST)
        if not ga_id:
            return Response({"error": "game_account_id required"}, status=status.HTTP_400_BAD_REQUEST)
        if delta_gold == 0:
            return Response({"ok": True, "no_change": True})

        with transaction.atomic():
            try:
                snapshot = AccountSnapshot.objects.select_for_update().get(game_account__id=ga_id)
            except AccountSnapshot.DoesNotExist:
                return Response({"error": "snapshot not found"}, status=status.HTTP_404_NOT_FOUND)

            base = dict(snapshot.base_snapshot or {})
            op_keys = list(base.get("gold_op_keys") or [])
            if op_key and op_key in op_keys:
                return Response({"ok": True, "duplicate": True, "gold": int(base.get("gold") or 0)})

            gold = max(0, int(base.get("gold") or 0) + delta_gold)
            base["gold"] = gold
            if op_key:
                op_keys.append(op_key)
                base["gold_op_keys"] = op_keys[-self._MAX_OP_KEYS:]
            snapshot.base_snapshot = base
            snapshot.updated_at = timezone.now()
            snapshot.save(update_fields=["base_snapshot", "updated_at"])
            bump_dashboard_cache_version()

        logger.info("Snapshot gold patched: ga=%s delta=%+d → gold=%d", ga_id, delta_gold, gold)
        return Response({"ok": True, "gold": gold})


class CurrentSnapshotView(APIView):
    """GET /api/agent/snapshots/current/?game_account_id=<uuid>"""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = None

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="game_account_id",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
            ),
            OpenApiParameter(
                name="account_id",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
            ),
        ],
        responses={
            200: CurrentSnapshotResponseSerializer,
            404: OpenApiResponse(description="Snapshot not found."),
        },
    )
    def get(self, request):
        game_account_id = request.query_params.get("game_account_id")
        account_id = request.query_params.get("account_id")

        snapshot = None
        if game_account_id:
            snapshot = AccountSnapshot.objects.select_related("account", "game_account").filter(
                game_account_id=game_account_id
            ).first()
        elif account_id:
            snapshot = AccountSnapshot.objects.select_related("account", "game_account").filter(
                account_id=account_id,
                game_account__isnull=True,
            ).first()
        else:
            return Response(
                {"error": "game_account_id or account_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if snapshot is None:
            return Response({"error": "Snapshot not found."}, status=status.HTTP_404_NOT_FOUND)

        base = dict(snapshot.base_snapshot or {})
        if "embassy" in base or "alliance_forms" in base:
            if str(snapshot.account.node_id) != getattr(request._request, "agent_node_id", ""):
                base.pop("embassy", None)
                base.pop("alliance_forms", None)
            else:
                from apps.game.alliance_sync import active_inputs, current
                base["embassy"] = current(base)
                if base["embassy"]:
                    inputs = active_inputs(snapshot.game_account)
                    # An embassy left only with {"timeout": True} has no tag: nothing to follow.
                    tag = base["embassy"].get("tag")
                    base["embassy"]["follow_701"] = bool(
                        tag and inputs.get("attacks") == "701" and inputs.get("alliance_tag") == tag
                    )
        return Response(
            CurrentSnapshotResponseSerializer(
                {
                    "ok": True,
                    "account_id": str(snapshot.account_id),
                    "game_account_id": str(snapshot.game_account_id) if snapshot.game_account_id else None,
                    "updated_at": snapshot.updated_at,
                    "full_snapshot_updated_at": snapshot.full_snapshot_updated_at,
                    "base_snapshot": base,
                    "cities": snapshot.cities,
                    "military": snapshot.military,
                }
            ).data
        )


class LoginContextView(APIView):
    """
    GET /api/agent/login-context/

    The regional context every login must present (N-74): locale, language and
    timezone, from the system settings. The agent uses it for its lobby headers and
    payload and sends the same values back when it asks for the blackbox token.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = None

    @extend_schema(responses={200: inline_serializer(
        name="LoginContextResponse",
        fields={
            "locale_configured": drf_serializers.BooleanField(),
            "locale": drf_serializers.CharField(),
            "gf_lang": drf_serializers.CharField(),
            "accept_language": drf_serializers.CharField(),
            "timezone_id": drf_serializers.CharField(allow_blank=True),
        },
    )})
    def get(self, request):
        return Response(login_context())


def _watch_failure(reason: str) -> None:
    from apps.game.services.ikabotapi_watch import record_failure

    record_failure(reason)


class BlackboxTokenView(APIView):
    """
    GET /api/agent/blackbox/token/?user_agent=<string>&wait=<seconds>[&locale=..][&timezone_id=..]

    Proxies the request to the internal ikabotapi container to obtain
    a blackbox token for browser fingerprint simulation.

    `wait` (optional) is how long the agent will wait for this answer; see
    blackbox_budget(). Answers 502 when ikabotapi cannot be reached (fast) and 504
    when the token was not ready within the budget; both say which in `reason`.
    The token is never written to the log.

    `locale` / `timezone_id` (optional, N-74) are the browser context the token must
    be generated in, the same one the agent presents to the lobby. Absent means
    ikabotapi's own defaults. A value that is not a locale / an existing timezone is
    refused with 400 (`reason: invalid_context`) before ikabotapi is called. An
    ikabotapi too old to know these parameters answers 400/422: the token is then
    asked again without them, and the answer says so (`context_applied: false`).
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = None

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="user_agent",
                location=OpenApiParameter.QUERY,
                required=True,
                type=str,
                description="User-Agent utilizado para solicitar o token blackbox.",
            ),
            OpenApiParameter(
                name="wait",
                location=OpenApiParameter.QUERY,
                required=False,
                type=int,
                description="Quantos segundos o agente vai esperar por esta resposta.",
            ),
            OpenApiParameter(
                name="locale",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
                description="Idioma do navegador em que o token deve ser gerado (ex.: pt-BR).",
            ),
            OpenApiParameter(
                name="timezone_id",
                location=OpenApiParameter.QUERY,
                required=False,
                type=str,
                description="Fuso horario IANA em que o token deve ser gerado (ex.: America/Sao_Paulo).",
            ),
        ],
        responses={
            200: inline_serializer(
                name="BlackboxTokenResponse",
                fields={"token": drf_serializers.CharField()},
            ),
            502: OpenApiResponse(description="Falha de comunicação com o ikabotapi."),
            504: OpenApiResponse(description="Timeout ao chamar o ikabotapi."),
        },
    )
    def get(self, request):
        user_agent = request.query_params.get("user_agent", "")
        if not user_agent:
            return Response(
                {"error": "user_agent query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            context = {
                "locale": clean_locale(request.query_params.get("locale")),
                "timezone_id": clean_timezone(request.query_params.get("timezone_id")),
            }
        except InvalidLoginContext as exc:
            return Response({"error": str(exc), "reason": "invalid_context"}, status=status.HTTP_400_BAD_REQUEST)
        context = {name: value for name, value in context.items() if value}

        budget = blackbox_budget(request.query_params.get("wait"))
        try:
            resp = http_requests.get(
                f"{settings.IKABOTAPI_URL}/v1/token",
                params={"user_agent": user_agent, **context},
                timeout=(BLACKBOX_CONNECT_TIMEOUT, budget),
            )
            context_applied = bool(context)
            if context and resp.status_code in (400, 422):
                # an ikabotapi from before locale/timezone existed: same token as always
                logger.warning(
                    "ikabotapi answered HTTP %s to locale/timezone_id; asking again without them (old ikabotapi?)",
                    resp.status_code,
                )
                context_applied = False
                resp = http_requests.get(
                    f"{settings.IKABOTAPI_URL}/v1/token",
                    params={"user_agent": user_agent},
                    timeout=(BLACKBOX_CONNECT_TIMEOUT, budget),
                )
            resp.raise_for_status()
            token_data = resp.json()
            # ikabotapi returns a raw string, normalize to {"token": "..."}
            if isinstance(token_data, str):
                token_data = {"token": token_data}
            if context and isinstance(token_data, dict):
                token_data = {**token_data, "context_applied": context_applied}
            from apps.game.services.ikabotapi_watch import record_success

            record_success()
            return Response(token_data)
        except http_requests.ConnectionError:       # includes ConnectTimeout: not reachable
            logger.error("ikabotapi unreachable for blackbox token request")
            _watch_failure("inacessível")
            return Response(
                {"error": "ikabotapi inacessivel (container parado ou sem rede).", "reason": "unavailable"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except http_requests.Timeout:
            logger.error("ikabotapi did not produce a blackbox token within %ss", budget)
            _watch_failure(f"sem resposta em {budget}s")
            return Response(
                {
                    "error": f"ikabotapi nao gerou o blackbox em {budget}s.",
                    "reason": "timeout",
                    "budget_seconds": budget,
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except http_requests.HTTPError as exc:
            # only the status: the body of an error answer is not ours to copy into a log
            code = getattr(getattr(exc, "response", None), "status_code", "?")
            logger.error("ikabotapi answered HTTP %s to a blackbox token request", code)
            return Response(
                {"error": f"ikabotapi respondeu HTTP {code}.", "reason": "unavailable"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except (http_requests.RequestException, ValueError) as exc:
            logger.error("ikabotapi error (blackbox): %s", type(exc).__name__)
            return Response(
                {"error": f"ikabotapi devolveu uma resposta invalida ({type(exc).__name__}).", "reason": "unavailable"},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class SolveCaptchaView(APIView):
    """
    POST /api/agent/captcha/solve/

    Proxies a captcha-solving request to the internal ikabotapi container.
    Supports ``pirate`` and ``lobby`` captcha types.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = CaptchaSolveSerializer

    @extend_schema(
        request=CaptchaSolveSerializer,
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="SolveCaptchaResponse",
                    fields={
                        "result": drf_serializers.JSONField(required=False),
                        "token": drf_serializers.CharField(required=False),
                    },
                ),
                description="Resposta proxy do ikabotapi. O formato varia conforme o tipo de captcha.",
            ),
            502: OpenApiResponse(description="Falha de comunicação com o ikabotapi."),
            504: OpenApiResponse(description="Timeout ao chamar o ikabotapi."),
        },
    )
    def post(self, request):
        serializer = CaptchaSolveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        import base64 as _b64
        captcha_type = data["type"]
        images = data["images"]
        endpoint = f"/v1/decaptcha/{captcha_type}"

        # ikabotapi expects multipart/form-data with file(s), not JSON
        # For pirate: field "image" with the PNG file
        # For lobby: fields "text_image" and "icons_image"
        files = {}
        if captcha_type == "pirate":
            img_b64 = images.get("image", "")
            if not img_b64:
                return Response({"error": "image base64 required for pirate captcha"}, status=400)
            try:
                img_bytes = _b64.b64decode(img_b64)
            except Exception:
                img_bytes = b""
            if not _is_image_bytes(img_bytes):
                return Response({"error": "image is not a PNG/JPEG/GIF picture"}, status=400)
            files = {"image": ("captcha.png", img_bytes, "image/png")}
        elif captcha_type == "lobby":
            for field in ("text_image", "icons_image"):
                b64 = images.get(field, "")
                if b64:
                    files[field] = (f"{field}.png", _b64.b64decode(b64), "image/png")
        else:
            # Fallback: send as JSON for unknown types
            pass

        try:
            if files:
                resp = http_requests.post(
                    f"{settings.IKABOTAPI_URL}{endpoint}",
                    files=files,
                    timeout=_IKABOTAPI_TIMEOUT,
                )
            else:
                resp = http_requests.post(
                    f"{settings.IKABOTAPI_URL}{endpoint}",
                    json=images,
                    timeout=_IKABOTAPI_TIMEOUT,
                )
            resp.raise_for_status()
            result = resp.json()
            # N-164: the captchas solved through here (login/lobby, the generic detector) count on the card too —
            # only when the account comes with the request (the card is per organization, by account)
            try:
                from apps.captcha.models import CaptchaChallenge

                solve_ga = GameAccount.objects.filter(pk=str(request.data.get("game_account_id") or "")).first()                     if request.data.get("game_account_id") else None
                if solve_ga is None:
                    raise LookupError("sem conta")
                answer = result if isinstance(result, str) else (result.get("solution") or result.get("result")
                                                                 or result.get("text") or "") if isinstance(result, dict) else ""
                CaptchaChallenge.objects.create(
                    node=request._request.agent_node,
                    captcha_type="lobby" if captcha_type == "lobby" else "piracy" if captcha_type == "pirate" else "unknown",
                    status="solved" if answer else "failed", solution=str(answer)[:512], solve_method="auto",
                    solved_at=timezone.now() if answer else None, error="" if answer else "Sem resposta do ikabotapi",
                    game_account=solve_ga)
            except LookupError:
                pass
            except Exception:  # noqa: BLE001 - the answer goes back even if the card cannot count it
                logger.warning("Captcha solve: registro falhou", exc_info=True)
            # Normalise: always return {"solution": "..."} regardless of ikabotapi format
            if isinstance(result, str):
                return Response({"solution": result})
            if isinstance(result, dict) and "solution" not in result:
                # ikabotapi might return the string directly or {"result": ...}
                sol = result.get("result") or result.get("text") or ""
                return Response({"solution": sol, **result})
            return Response(result)
        except http_requests.ConnectionError:
            logger.error("ikabotapi unreachable for captcha solve request")
            return Response(
                {"error": "ikabotapi service is unreachable."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except http_requests.Timeout:
            logger.error("ikabotapi timed out for captcha solve request")
            return Response(
                {"error": "ikabotapi request timed out."},
                status=status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except http_requests.RequestException as exc:
            logger.error("ikabotapi error (captcha): %s", exc)
            return Response(
                {"error": f"ikabotapi error: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class CaptchaChallengeCreateView(APIView):
    """
    POST /api/agent/captcha/challenge/

    Tenta resolver o captcha automaticamente via ikabotapi.
    Se falhar, cria um CaptchaChallenge pendente e envia a imagem via Telegram
    (se configurado). Retorna a solução imediata ou o ID do desafio para polling.

    Body: {"type": "pirate", "image_b64": "...", "game_account_id": "optional-uuid"}
    Response success: {"solution": "XXXXX", "challenge_id": null}
    Response pending: {"solution": null, "challenge_id": 42}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        import base64 as _b64
        from datetime import timedelta
        from django.utils import timezone
        from apps.captcha.models import CaptchaChallenge, CaptchaConfig
        from apps.telegram.services.bot_api import send_photo

        captcha_type = str(request.data.get("type") or "pirate").strip()
        display_type = str(request.data.get("display_type") or "").strip()
        challenge_type = display_type or ("piracy" if captcha_type == "pirate" else captcha_type)
        image_b64 = str(request.data.get("image_b64") or "").strip()
        game_account_id = str(request.data.get("game_account_id") or "").strip()
        extra_data = request.data.get("extra_data") or {}
        # N-450: the game refused the letters of an abandonment: now a person is asked, with more time
        ask_person = isinstance(extra_data, dict) and extra_data.get("ask") == "person"

        if not image_b64:
            return Response({"error": "image_b64 obrigatorio."}, status=status.HTTP_400_BAD_REQUEST)

        # Decode image for ikabotapi
        try:
            img_bytes = _b64.b64decode(image_b64)
        except Exception:
            return Response({"error": "image_b64 invalido."}, status=status.HTTP_400_BAD_REQUEST)
        if not _is_image_bytes(img_bytes):
            logger.warning(
                "CaptchaChallenge: payload recusado, nao e imagem (type=%s, %d bytes)",
                captcha_type, len(img_bytes),
            )
            return Response(
                {"error": "image_b64 nao e uma imagem (PNG/JPEG/GIF)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 1. Attempt auto-solve via ikabotapi
        solution = ""
        auto_failed = False
        try:
            result = None
            if not ask_person:
                endpoint = f"/v1/decaptcha/{captcha_type}"
                files = {"image": ("captcha.png", img_bytes, "image/png")}
                resp = http_requests.post(
                    f"{settings.IKABOTAPI_URL}{endpoint}",
                    files=files,
                    timeout=_IKABOTAPI_TIMEOUT,
                )
                resp.raise_for_status()
                result = resp.json()
            if isinstance(result, str):
                solution = result.strip().upper()
            elif isinstance(result, dict):
                solution = str(result.get("solution") or result.get("result") or "").strip().upper()
        except Exception as exc:
            logger.warning("CaptchaChallenge: auto-solve falhou: %s", exc)
            auto_failed = True

        if solution:
            logger.info("CaptchaChallenge: resolvido automaticamente type=%s", captcha_type)
            game_account = None
            if game_account_id:
                try:
                    game_account = GameAccount.objects.get(pk=game_account_id)
                except GameAccount.DoesNotExist:
                    logger.warning("CaptchaChallenge: GameAccount %s nao encontrado", game_account_id)
            solved = CaptchaChallenge.objects.create(
                node=request._request.agent_node,
                captcha_type=challenge_type,
                image_data=image_b64,
                status="solved",
                solution=solution,
                solve_method="auto",
                game_account=game_account,
                solved_at=timezone.now(),
                extra_data=extra_data if isinstance(extra_data, dict) else {},
            )
            # N-164: the id goes back so the agent can say whether the game accepted the answer
            return Response({"solution": solution, "challenge_id": solved.pk, "solved": True})

        # 2. Auto-solve failed — create a pending challenge
        captcha_cfg, _ = CaptchaConfig.objects.get_or_create(pk=1)

        game_account = None
        if game_account_id:
            try:
                game_account = GameAccount.objects.get(pk=game_account_id)
            except GameAccount.DoesNotExist:
                logger.warning("CaptchaChallenge: GameAccount %s nao encontrado", game_account_id)

        expires_at = timezone.now() + timedelta(seconds=max(captcha_cfg.timeout_sec, 300) if ask_person else captcha_cfg.timeout_sec)
        challenge = CaptchaChallenge.objects.create(
            node=request._request.agent_node,
            captcha_type=challenge_type,
            image_data=image_b64,
            status="pending",
            game_account=game_account,
            expires_at=expires_at,
            extra_data=extra_data if isinstance(extra_data, dict) else {},
        )

        logger.info(
            "CaptchaChallenge: criado pk=%d type=%s ga=%s",
            challenge.pk, captcha_type, game_account_id or "global",
        )

        # 3. Send via Telegram if configured
        # N-106: the account's organization decides, else the platform's setting
        from apps.orgs.services import captcha_goes_to_telegram

        organization = game_account.account.organization if game_account is not None else None
        use_telegram = captcha_goes_to_telegram(organization, captcha_cfg) if organization else (
            captcha_cfg.solve_method == "telegram" or captcha_cfg.fallback_method == "telegram")
        if use_telegram:
            chat_id = _resolve_telegram_chat_id(game_account)
            if chat_id:
                ga_label = game_account.name or game_account_id if game_account else "global"
                caption = (
                    f"🏴‍☠️ <b>Captcha #{challenge.pk}</b> — {captcha_type}\n"
                    f"Conta: <b>{ga_label}</b>\n\n"
                    f"Clique no botão abaixo e digite o texto da imagem."
                )
                if challenge_type == "abandon":
                    from apps.piracy.leaving import place_of

                    caption = (
                        f"🏴‍☠️ <b>Abandonar colônia {place_of(game_account, extra_data)}</b>\n"
                        f"Conta: <b>{ga_label}</b>\n\n"
                        f"Toque no botão e digite as letras da imagem, em até {max(1, int((expires_at - timezone.now()).total_seconds() + 30) // 60)} min."
                    )
                result = send_photo(
                    chat_id,
                    img_bytes,
                    caption=caption,
                    reply_markup={
                        "inline_keyboard": [[{
                            "text": "🔑 Digitar resposta",
                            "callback_data": f"captcha_reply:{challenge.pk}",
                        }]]
                    },
                )
                if not result.get("ok"):
                    logger.warning(
                        "CaptchaChallenge: falha ao enviar foto Telegram pk=%d: %s",
                        challenge.pk, result.get("description"),
                    )
            else:
                logger.warning("CaptchaChallenge: Telegram configurado mas sem chat_id disponivel")

        return Response({"solution": None, "challenge_id": challenge.pk})


class CaptchaChallengeResultView(APIView):
    """POST /api/agent/captcha/challenge/<pk>/result/ {"accepted": bool} — N-164: whether the game took the answer.

    A solved challenge whose answer the game refused becomes "failed" (the card counted every answer as solved).
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request, pk):
        from apps.captcha.models import CaptchaChallenge

        challenge = CaptchaChallenge._base_manager.filter(pk=pk).first()
        if challenge is None:
            return Response({"error": "Desafio nao encontrado."}, status=status.HTTP_404_NOT_FOUND)
        if challenge.node_id != request._request.agent_node.pk:
            return Response({"error": "Desafio não encontrado."}, status=status.HTTP_404_NOT_FOUND)
        value = str(request.data.get("accepted")).lower()
        if value not in ("1", "true", "yes", "0", "false", "no"):
            return Response({"error": "Resultado obrigatório."}, status=status.HTTP_400_BAD_REQUEST)
        accepted = value in ("1", "true", "yes")
        challenge.extra_data = {**(challenge.extra_data or {}), "accepted": accepted}      # N-450: the game's word, for the history
        if accepted:
            challenge.status = "solved"
            challenge.error = ""
        else:
            challenge.status = "failed"
            challenge.error = "Resposta recusada pelo jogo"
        challenge.save(update_fields=["status", "error", "extra_data"])
        return Response({"ok": True, "status": challenge.status})


class CaptchaSeenView(APIView):
    """POST /api/agent/captcha/seen/ {"type", "game_account_id"} — N-164: the game showed a captcha that did not
    block the action (the pirate ship left anyway). Counted on the card, nothing to solve."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from apps.captcha.models import CaptchaChallenge

        ga_id = str(request.data.get("game_account_id") or "").strip()
        ga = GameAccount.objects.filter(pk=ga_id).first() if ga_id else None
        kind = str(request.data.get("type") or "unknown")
        kind = "piracy" if kind == "pirate" else kind
        CaptchaChallenge.objects.create(node=request._request.agent_node, captcha_type=kind if kind in dict(CaptchaChallenge.TYPE_CHOICES) else "unknown",
                                        status="not_needed", game_account=ga)
        return Response({"ok": True})


class CaptchaChallengePollView(APIView):
    """
    GET /api/agent/captcha/challenge/<pk>/

    Consulta o status de um CaptchaChallenge. Expira automaticamente se necessario.

    Response: {"status": "pending"|"solved"|"failed"|"expired", "solution": ""}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request, pk):
        from apps.captcha.models import CaptchaChallenge

        try:
            challenge = CaptchaChallenge._base_manager.get(pk=pk)  # IsAgent already verified this node's ownership
        except CaptchaChallenge.DoesNotExist:
            return Response({"error": "Desafio nao encontrado."}, status=status.HTTP_404_NOT_FOUND)

        # Auto-expire if past deadline
        if challenge.status == "pending" and challenge.is_expired:
            challenge.mark_expired()

        return Response({
            "status": challenge.status,
            "solution": challenge.solution or "",
        })


class MilitaryMovementsUpdateView(APIView):
    """POST /api/agent/game/military-movements/

    Persists military advisor state for a game account (used by ac=13 runner).
    Stored on AccountSnapshot.movements JSONField.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        from apps.accounts.models import GameAccount
        from apps.game.models import AccountSnapshot

        ga_id = str(request.query_params.get("game_account_id") or "").strip()
        if not ga_id:
            return Response({"error": "game_account_id required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ga = GameAccount.objects.get(pk=ga_id)
        except GameAccount.DoesNotExist:
            return Response({"error": "GameAccount not found."}, status=status.HTTP_404_NOT_FOUND)

        snap = AccountSnapshot.objects.filter(game_account=ga).first()
        return Response({
            "ok": True,
            "game_account_id": ga_id,
            "movements": (snap.movements if snap else {}) or {},
        })

    def post(self, request):
        from apps.accounts.models import GameAccount
        from apps.game.models import AccountSnapshot

        ga_id = str(request.data.get("game_account_id") or "").strip()
        movements = request.data.get("movements") or {}
        probe_key = str(request.data.get("probe_key") or "").strip()
        if not ga_id:
            return Response({"error": "game_account_id required."}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(movements, dict):
            return Response({"error": "movements must be a dict."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ga = GameAccount.objects.get(pk=ga_id)
        except GameAccount.DoesNotExist:
            return Response({"error": "GameAccount not found."}, status=status.HTTP_404_NOT_FOUND)

        snap, _ = AccountSnapshot.objects.get_or_create(
            game_account=ga,
            defaults={"account": ga.account},
        )
        current = dict(snap.movements or {})
        current.update(movements)
        if probe_key:
            probes = current.get("probes") or {}
            if not isinstance(probes, dict):
                probes = {}
            probes[probe_key] = movements
            current["probes"] = probes
        snap.movements = current
        snap.save(update_fields=["movements", "updated_at"])
        if movements.get("movement_details") is not None:
            try:  # N-377: a fresh military advisor reading closes the interactions nothing links any more
                from apps.diplomacy import interactions
                interactions.reconcile(ga)
            except Exception:
                logger.exception("N-377: interaction reconcile failed for %s", ga.pk)
        return Response({"ok": True})


class _SeaJobView(APIView):
    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    @staticmethod
    def job(job_id):
        from apps.jobs.models import Job

        return (Job.objects.select_related("game_account", "account__organization")
                .filter(pk=job_id, game_account__isnull=False).first())


class SeaDecisionView(_SeaJobView):
    """POST /api/agent/jobs/<id>/sea-decision/ (N-434) — asked right before ships leave: which miracle to activate first,
    if any, and why. {"kind", "ships", "freighters", "seconds", "free", "sails_at"}."""

    def post(self, request, job_id):
        from apps.game.services.sea_windows import decide

        job = self.job(job_id)
        if job is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        data = request.data if isinstance(request.data, dict) else {}
        kind = str(data.get("kind") or "ship")
        if kind not in ("ship", "raid_out", "raid_back"):
            return Response({"error": "invalid kind"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(decide(job, kind=kind, ships=data.get("ships"), freighters=bool(data.get("freighters")),
                               seconds=data.get("seconds"), free=data.get("free"), sails_at=data.get("sails_at")))


class SeaDepartureView(_SeaJobView):
    """POST /api/agent/jobs/<id>/sea-departure/ (N-434) — ships left: how long they take, and with which bonus."""

    def post(self, request, job_id):
        from apps.game.services.sea_windows import record

        job = self.job(job_id)
        if job is None:
            return Response({"error": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        row = record(job, request.data if isinstance(request.data, dict) else {})
        if row is not None:
            bump_dashboard_cache_version()
        return Response({"recorded": row is not None}, status=status.HTTP_201_CREATED if row else status.HTTP_200_OK)
