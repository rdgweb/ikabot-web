"""
Agent API views: register, heartbeat, config.

All endpoints require X-Agent-Token authentication.
"""

import logging

from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework import serializers as drf_serializers

from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent
from core.encryption import decrypt, encrypt
from apps.accounts.models import Account, GameAccount, Node
from apps.proxy.services import reserve_lobby_proxies
from apps.settings_app import proxy_saving
from apps.settings_app.utils import get_int_setting
from apps.jobs.services.recovery import recover_stale_running_jobs, recover_stale_scheduled_jobs

from .serializers import (
    AgentHeartbeatSerializer,
    AgentRegisterSerializer,
    AgentRegisterResponseSerializer,
    NodeConfigResponseSerializer,
)

logger = logging.getLogger(__name__)


def _stale_recovery_offline_seconds() -> int:
    return max(300, get_int_setting("stale_job_recovery_offline_seconds", 900))


def _should_run_stale_recovery(previous_last_seen, *, now) -> bool:
    # Sempre executa: zombies (jobs running com lease expirado) acumulam mesmo
    # com agent online se um worker celery travar/morrer sem atualizar status.
    # Recovery filtra internamente via _is_job_stale (lease+grace), então
    # rodar a cada heartbeat é barato e mantém o estado limpo.
    return True


class AgentRegisterView(APIView):
    """
    POST /api/agent/register/

    Agent registers itself with the hub, reporting its name, host, and version.
    The hub validates the deploy token (if provided) and updates the Node record.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = AgentRegisterSerializer

    @extend_schema(
        request=AgentRegisterSerializer,
        responses={200: AgentRegisterResponseSerializer},
    )
    def post(self, request):
        serializer = AgentRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        node = request._request.agent_node
        created = False
        if created:
            logger.info("Auto-created node %s on first registration", node.pk)
            from apps.audit.services import record

            record("node.created", target=node, target_label=node.name, actor_kind="agent", actor_label=node.name)

        # Validate deploy token if provided
        deploy_token = data.get("deploy_token")
        if deploy_token and not node.agent_token_matches(deploy_token):
            return Response(
                {"error": "Invalid deploy token."},
                status=status.HTTP_403_FORBIDDEN,
            )

        node.agent_name = data.get("agent_name", "")
        node.agent_host = data.get("agent_host", "")
        node.agent_version = data.get("agent_version", "")
        node.agent_image = data.get("agent_image", "")
        node.agent_last_seen_at = timezone.now()
        node.save(update_fields=[
            "agent_name", "agent_host", "agent_version",
            "agent_image", "agent_last_seen_at",
        ])
        from apps.accounts.rollout import settle

        settle(node)        # the version it came back with closes the update that brought it

        logger.info(
            "Agent registered: node=%s name=%s version=%s",
            node.pk, node.agent_name, node.agent_version,
        )

        response_data = {
            "node_id": str(node.pk),
            "node_name": node.name,
            "proxy": node.proxy,
            "active": node.active,
        }
        from core.auth.agent_policy import operation_state
        return Response({**AgentRegisterResponseSerializer(response_data).data, **operation_state(node)})


class AgentHeartbeatView(APIView):
    """
    POST /api/agent/heartbeat/

    Agent sends periodic heartbeat to keep the node marked as online.
    Updates Node.agent_last_seen_at timestamp.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = AgentHeartbeatSerializer

    @extend_schema(
        request=AgentHeartbeatSerializer,
        responses={
            200: inline_serializer(
                name="AgentHeartbeatResponse",
                fields={"ok": drf_serializers.BooleanField()},
            )
        },
    )
    def post(self, request):
        serializer = AgentHeartbeatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        data = serializer.validated_data
        node_id = data["node_id"]
        external_ip = data.get("external_ip", "")
        now = timezone.now()

        previous_last_seen = (
            Node.objects.filter(pk=node_id)
            .values_list("agent_last_seen_at", flat=True)
            .first()
        )

        update_fields = {"agent_last_seen_at": now}
        if external_ip:
            update_fields["external_ip"] = external_ip
            update_fields["ip_source"] = "agent"
            update_fields["ip_checked_at"] = now
        for field in ("agent_name", "agent_host", "agent_version", "agent_image"):
            value = str(data.get(field, "") or "").strip()
            if value:
                update_fields[field] = value

        updated = Node.objects.filter(pk=node_id).update(**update_fields)
        from core.auth.agent_policy import operation_state
        operation = operation_state(request._request.agent_node)
        if updated and not operation["operation_allowed"]:
            return Response({"ok": True, **operation})

        # N-96: the heartbeat is what keeps the proxy list true. A heartbeat without an
        # exit IP comes from an agent paused because its proxy stopped answering: check
        # now. Any other heartbeat only starts a run when the last one is old.
        if updated:
            try:
                from apps.diplomacy.sharing import sync_from_heartbeat
                sync_from_heartbeat(Node.objects.get(pk=node_id))
            except Exception:
                logger.warning("Could not schedule due IP sharing reviews", exc_info=True)
            try:
                from apps.proxy.maintenance import trigger_if_stale, trigger_proxy_maintenance
                from apps.proxy.models import ProxyProfile

                uses_proxy = (
                    Node.objects.filter(pk=node_id).exclude(proxy="").exists()
                    or ProxyProfile.objects.filter(assigned_node_id=node_id).exists()
                )
                if not external_ip and uses_proxy:
                    trigger_proxy_maintenance(reason="agente pausado: proxy do no sem resposta")
                else:
                    trigger_if_stale()
            except Exception:
                logger.warning("Could not start proxy maintenance from heartbeat", exc_info=True)
            try:
                from apps.jobs.services.archive import schedule_cleanup
                schedule_cleanup(request._request.agent_node.organization)
            except Exception:
                logger.warning("Could not schedule workflow history cleanup", exc_info=True)
            try:
                # N-196: a started database retention whose process is gone (deploy, worker recycled) goes on
                from apps.settings_app.retention import resume_stalled

                resume_stalled()
            except Exception:
                logger.warning("Could not resume the database retention from heartbeat", exc_info=True)
            try:
                # N-187: the scheduled upkeep (daily backup, weekly optimisation) starts from here when it is due
                from apps.settings_app.maintenance import tick

                tick()
            except Exception:
                logger.warning("Could not check the scheduled maintenance from heartbeat", exc_info=True)

        if not updated:
            return Response(
                {"error": "Node not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # N-72: a manual-control session whose tab is gone gives the account back here
        # at the latest (the next job that tries to start notices it too).
        try:
            from apps.manual_control.services import sweep_expired

            sweep_expired()
        except Exception:
            logger.warning("Could not sweep manual-control sessions from heartbeat", exc_info=True)

        # N-104: notices that go out once a day for all the accounts (cinema) are sent from here
        try:
            from apps.telegram.services.digests import flush_due

            flush_due()
        except Exception:
            logger.warning("Could not flush Telegram digests from heartbeat", exc_info=True)

        # N-436: no rest in the last days of the piracy ranking (looked at every 5 min per node)
        try:
            from django.core.cache import cache

            from apps.accounts.services.rest import sweep_piracy

            if cache.add(f"rest:piracy:{node_id}", 1, 300):
                sweep_piracy(node_id)
        except Exception:
            logger.warning("Could not check the piracy window of the rests from heartbeat", exc_info=True)

        if _should_run_stale_recovery(previous_last_seen, now=now):
            try:
                node = Node.objects.get(pk=node_id)
                recover_stale_running_jobs(node=node)
                recover_stale_scheduled_jobs(node=node)
                from apps.market.follow_up import sweep as sweep_purchases

                sweep_purchases(node)          # N-410: general market purchases left without a job
            except Exception as exc:
                logger.warning("Failed to recover stale jobs for node %s: %s", node_id, exc)

        from core.auth.agent_policy import operation_state
        return Response({"ok": True, **operation_state(request._request.agent_node)})


class AgentOperationView(APIView):
    """GET: current authorization; no credentials or game operations."""
    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        from core.auth.agent_policy import operation_state
        return Response(operation_state(request._request.agent_node))


class AgentConfigView(APIView):
    """
    GET /api/agent/config/?node_id=<uuid>

    Returns node configuration and a list of active lobby accounts
    with their game accounts (sub-accounts/characters) and decrypted
    credentials for game login.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]
    serializer_class = NodeConfigResponseSerializer

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="node_id",
                location=OpenApiParameter.QUERY,
                required=True,
                type=str,
                description="UUID do node a ser consultado.",
            )
        ],
        responses={200: NodeConfigResponseSerializer},
    )
    def get(self, request):
        node_id = request.query_params.get("node_id")
        if not node_id:
            return Response(
                {"error": "node_id query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            node = Node.objects.get(pk=node_id)
        except Node.DoesNotExist:
            return Response(
                {"error": "Node not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        accounts = []
        for acc in node.accounts.filter(active=True).prefetch_related("game_accounts"):
            # Decrypt sensitive fields — fall back gracefully on errors
            try:
                password = decrypt(acc.password_enc) if acc.password_enc else ""
            except Exception:
                logger.warning("Failed to decrypt password for account %s", acc.pk)
                password = ""

            try:
                gf_token = decrypt(acc.gf_token_enc) if acc.gf_token_enc else ""
            except Exception:
                logger.warning("Failed to decrypt gf_token for account %s", acc.pk)
                gf_token = ""

            # Build game accounts list
            game_accounts_data = []
            for ga in acc.game_accounts.filter(active=True):
                # Decrypt cached session cookies if available
                cached_session = ""
                if ga.session_cookies_enc:
                    try:
                        cached_session = decrypt(ga.session_cookies_enc)
                    except Exception:
                        logger.warning("Failed to decrypt session for game_account %s", ga.pk)

                game_accounts_data.append({
                    "id": str(ga.pk),
                    "lobby_account_id": ga.lobby_account_id,
                    "server_id": ga.server_id,
                    "server_language": ga.server_language,
                    "server_number": ga.server_number,
                    "server": ga.server,
                    "name": ga.name,
                    "account_group": ga.account_group,
                    "blocked": ga.blocked,
                    "active": ga.active,
                    "cached_session": cached_session,
                    "user_agent": ga.user_agent,
                })

            accounts.append({
                "id": str(acc.pk),
                "label": acc.label,
                "email": acc.email,
                "password": password,
                "gf_token": gf_token,
                "game_accounts": game_accounts_data,
            })

        # Determine proxy verification status from ProxyProfile
        proxy_verified = False
        try:
            pp = node.proxy_profile  # reverse OneToOne from ProxyProfile.assigned_node
            if pp and pp.active and pp.last_test_status is True:
                proxy_verified = True
        except Exception:
            pass

        response_data = {
            "node_id": str(node.pk),
            "node_name": node.name,
            "proxy": node.proxy,
            "proxy_verified": proxy_verified,
            "active": node.active,
            "transport": node.transport,
            "system_settings": {
                "snapshot_stale_seconds": get_int_setting("snapshot_stale_seconds", 2 * 60 * 60),
                "building_options_stale_seconds": get_int_setting("building_options_stale_seconds", 6 * 60 * 60),
                "running_job_lease_seconds": get_int_setting("running_job_lease_seconds", 180),
                "running_job_recovery_grace_seconds": get_int_setting("running_job_recovery_grace_seconds", 300),
                "construction_market_intervention_gold_eta_hours": get_int_setting("construction_market_intervention_gold_eta_hours", 24),
                "construction_market_intervention_resource_eta_hours": get_int_setting("construction_market_intervention_resource_eta_hours", 12),
                "construction_market_intervention_pending_recheck_seconds": get_int_setting("construction_market_intervention_pending_recheck_seconds", 1800),
                **proxy_saving.for_agent(),                # N-461
            },
            "accounts": accounts,
        }
        # N-120: the passwords left the hub for this agent; once an hour per node is enough to trace it
        with_password = [acc for acc in accounts if acc["password"] or acc["gf_token"]]
        if with_password:
            from apps.audit.services import once_per, record

            if once_per(f"credentials:{node.pk}", 3600):
                record("credentials.delivered", target=node, target_label=node.name, actor_kind="agent", actor_label=node.name,
                       details={"contas": [acc["label"] for acc in with_password]})
        return Response(
            NodeConfigResponseSerializer(response_data).data,
        )


class AccountLobbyProxiesView(APIView):
    """POST /api/agent/accounts/<uuid:account_id>/lobby-proxies/."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    @extend_schema(
        responses={
            200: inline_serializer(
                name="AccountLobbyProxiesResponse",
                fields={
                    "ok": drf_serializers.BooleanField(),
                    "account_id": drf_serializers.UUIDField(),
                    "proxies": drf_serializers.JSONField(),
                    "only_own": drf_serializers.BooleanField(),
                },
            )
        },
    )
    def post(self, request, account_id):
        try:
            account = Account.objects.get(pk=account_id, active=True)
        except Account.DoesNotExist:
            return Response({"error": "Account not found."}, status=status.HTTP_404_NOT_FOUND)

        raw_limit = request.data.get("limit", 3)
        try:
            limit = int(raw_limit)
        except Exception:
            limit = 3

        failed = request.data.get("failed") or []                  # N-327: proxies the agent could not log in through
        if not isinstance(failed, list):
            failed = []
        proxies = reserve_lobby_proxies(account=account, limit=limit, failed=[str(item) for item in failed[:3]])
        payload = []
        for proxy in proxies:
            payload.append({
                "id": proxy.pk,
                "proxy_url": proxy.proxy_url,
                "address": proxy.address,
                "port": proxy.port,
                "country_code": proxy.country_code,
                "last_test_status": proxy.last_test_status,
            })

        from apps.proxy.ownership import only_its_own

        return Response(
            {
                "ok": True,
                "account_id": str(account.pk),
                "proxies": payload,
                "only_own": only_its_own(account),         # N-301
            },
            status=status.HTTP_200_OK,
        )


class AccountLobbyUserView(APIView):
    """POST /api/agent/accounts/<uuid:account_id>/lobby-user/ -- N-409: the lobby's own e-mail for this account."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    @extend_schema(request=None, responses={200: None})
    def post(self, request, account_id):
        email = str(request.data.get("email") or "").strip()[:255]
        if "@" not in email:
            return Response({"error": "email is required."}, status=status.HTTP_400_BAD_REQUEST)
        updated = Account._base_manager.filter(pk=account_id, node=request._request.agent_node).update(
            lobby_email=email, lobby_email_validated=request.data.get("validated") is True,
            lobby_user_id=str(request.data.get("gameforge_id") or "")[:64], lobby_read_at=timezone.now())
        if not updated:
            return Response({"error": "Account not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"ok": True})


class AgentSessionView(APIView):
    """
    POST /api/agent/sessions/

    Agent reports game session cookies after a successful login.
    Cookies are Fernet-encrypted and stored in GameAccount.session_cookies_enc.
    Optionally updates the lobby token (Account.gf_token_enc).
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        game_account_id = request.data.get("game_account_id")
        cookies = request.data.get("cookies")
        lobby_token = request.data.get("lobby_token", "")
        user_agent = str(request.data.get("user_agent", "") or "").strip()

        if not game_account_id or not cookies:
            return Response(
                {"error": "game_account_id and cookies are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            ga = GameAccount.objects.select_related("account").get(pk=game_account_id)
        except GameAccount.DoesNotExist:
            return Response(
                {"error": "GameAccount not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Encrypt and save session cookies
        import json
        cookies_json = json.dumps(cookies) if isinstance(cookies, dict) else str(cookies)
        ga.session_cookies_enc = encrypt(cookies_json)
        ga.session_updated_at = timezone.now()
        update_fields = ["session_cookies_enc", "session_updated_at"]

        # Persisted once: the agent only picks a new User-Agent when this was blank
        # (see N-38). Never overwrite an already-persisted value with a different one.
        if user_agent and not ga.user_agent:
            ga.user_agent = user_agent
            update_fields.append("user_agent")

        ga.save(update_fields=update_fields)

        logger.info("Session saved for game_account %s (%s)", ga.pk, ga.server_id)

        # Optionally update lobby token on the parent Account
        if lobby_token:
            acc = ga.account
            current_token = ""
            if acc.gf_token_enc:
                try:
                    current_token = decrypt(acc.gf_token_enc)
                except Exception:
                    logger.warning(
                        "Failed to decrypt existing lobby token for account %s",
                        acc.pk,
                    )

            if current_token != lobby_token:
                acc.__class__.objects.filter(pk=acc.pk).update(
                    gf_token_enc=encrypt(lobby_token),
                    updated_at=timezone.now(),
                )
                logger.info("Lobby token updated for account %s", acc.pk)
            else:
                logger.debug(
                    "Lobby token unchanged for account %s; skipping save",
                    acc.pk,
                )

        return Response({"ok": True})
