from django.urls import path

from .api.agent import (
    AccountLobbyProxiesView,
    AccountLobbyUserView,
    AgentConfigView,
    AgentHeartbeatView,
    AgentRegisterView,
    AgentSessionView,
    AgentOperationView,
)
from .api.supervisor import (
    SupervisorHeartbeatView,
    SupervisorProvisionNextView,
    SupervisorProvisionStatusView,
    SupervisorUpdateNextView,
    SupervisorUpdateStatusView,
)

from .api.windows import WindowsUpdateView

app_name = "agent-accounts"

urlpatterns = [
    path("windows/update/", WindowsUpdateView.as_view(), name="windows-update"),
    path("operation/", AgentOperationView.as_view(), name="operation"),
    path("supervisor/heartbeat/", SupervisorHeartbeatView.as_view(), name="supervisor-heartbeat"),
    path("supervisor/updates/next/", SupervisorUpdateNextView.as_view(), name="supervisor-update-next"),
    path("supervisor/updates/<uuid:update_id>/status/", SupervisorUpdateStatusView.as_view(), name="supervisor-update-status"),
    path("supervisor/provision/next/", SupervisorProvisionNextView.as_view(), name="supervisor-provision-next"),
    path("supervisor/provision/<uuid:request_id>/status/", SupervisorProvisionStatusView.as_view(), name="supervisor-provision-status"),
    path("register/", AgentRegisterView.as_view(), name="register"),
    path("heartbeat/", AgentHeartbeatView.as_view(), name="heartbeat"),
    path("config/", AgentConfigView.as_view(), name="config"),
    path("accounts/<uuid:account_id>/lobby-proxies/", AccountLobbyProxiesView.as_view(), name="lobby-proxies"),
    path("accounts/<uuid:account_id>/lobby-user/", AccountLobbyUserView.as_view(), name="lobby-user"),
    path("sessions/", AgentSessionView.as_view(), name="sessions"),
]
