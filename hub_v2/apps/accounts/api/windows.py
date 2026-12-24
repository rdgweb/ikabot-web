"""N-228: the Windows program asks here for its updates, with the node's own key."""
from uuid import UUID

from rest_framework.response import Response
from rest_framework.views import APIView

from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent

from .. import windows_agent


class WindowsUpdateView(APIView):
    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        node = request._request.agent_node
        return Response({"update": windows_agent.next_update(node, str(request.query_params.get("version") or ""))})

    def post(self, request):
        try:
            pk = UUID(str(request.data.get("id") or ""))
        except ValueError:
            return Response({"error": "id"}, status=400)
        done = windows_agent.finish(request._request.agent_node, pk, str(request.data.get("status") or ""),
                                    str(request.data.get("message") or ""))
        return Response({"ok": done})
