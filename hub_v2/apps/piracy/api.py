"""Agent API of the month's plan (N-211): what the Pirate Fortress job of an account does for the plan now, and how
the raid went."""
from django.core.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import GameAccount
from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent

from . import hunt, leaving, services
from .models import PiracyRoute


class NextView(APIView):
    """GET /api/agent/piracy/next/?game_account_id= — {"route": {...} | null, "hold": bool}."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        ga = GameAccount._base_manager.filter(pk=str(request.query_params.get("game_account_id") or "")).first()
        if ga is None:
            return Response({"route": None, "hold": False})
        # N-254: the strength and points the agent has just read (the job's saved ones are from the last run)
        fresh = {}
        for key, param in (("crew", "crew"), ("points", "points")):
            try:
                fresh[key] = int(request.query_params[param])
            except (KeyError, TypeError, ValueError):
                pass
        return Response(services.next_for(ga, fresh=fresh))


class RouteReportView(APIView):
    """POST /api/agent/piracy/routes/<id>/ {"status": "sent"|"done"|"failed", "message": "...", "seconds": n}."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request, route_id):
        route = PiracyRoute._base_manager.filter(pk=route_id).first()
        if route is None:
            return Response({"error": "route not found"}, status=404)
        status = str(request.data.get("status") or "")
        if status not in (PiracyRoute.SENT, PiracyRoute.DONE, PiracyRoute.FAILED):
            return Response({"error": "status must be sent, done or failed"}, status=400)
        try:
            seconds = int(request.data.get("seconds") or 0)       # N-263: until the raid lands, with "sent"
        except (TypeError, ValueError):
            seconds = 0
        services.report(route, status, str(request.data.get("message") or ""), seconds=seconds)
        return Response({"ok": True, "status": route.status})


class StepView(APIView):
    """POST /api/agent/piracy/step/ — N-441: {"game_account_id", "job_id", "state": {...}} -> the place wanted in the
    ranking, how many points to convert, the raid and the colonies' orders; with "report": what was done, recorded."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from apps.jobs.models import Job

        try:
            ga = (GameAccount._base_manager.select_related("account__organization")
                  .filter(pk=request.data.get("game_account_id") or None, account__node_id=request.agent_node_id).first())
            job = Job._base_manager.filter(pk=request.data.get("job_id") or None, game_account=ga, action_code__in=(17, 821)).first() if ga else None
        except (ValidationError, ValueError):
            ga = job = None
        if ga is None or job is None or ga.account.organization is None:
            return Response({"error": "account or job not found"}, status=404)
        told, state = request.data.get("report"), request.data.get("state")
        if job.action_code == 821:                                   # N-450: "Abandonar Colônia" only tells which town is gone
            return Response(leaving.town_gone(ga, told if isinstance(told, dict) else {}))
        if isinstance(told, dict):
            return Response(hunt.report(ga, told))
        return Response(leaving.hand_over(ga, hunt.step(ga, job, state if isinstance(state, dict) else {})))
