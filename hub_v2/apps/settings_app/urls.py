from django.urls import path
from django.views.generic import RedirectView

from .views import (
    SettingsPageView,
    SystemHealthView,
    TourDoneView,
    TourStateView,
    TourToggleView,
    SettingEditView,
    WebshareSaveView,
    WebshareTestView,
    IkabotApiSaveView,
    IkabotApiTestView,
    AgentSecuritySaveView,
    AgentDeploySettingsSaveView,
    SnapshotPolicySaveView,
    BuildingTablesToggleView,
    ControlPanelToggleView,
    AutoArchiveWorkflowsView,
    SaveMaxRunsView,
    SaveSpyIntelSettingsView,
)

app_name = "settings_app"
from .retention_views import RetentionPolicyView, RetentionPreviewView, RetentionRunView
from .maintenance_views import MaintenanceBackupDownloadView, MaintenanceView
from .usage_views import OrganizationUsageView
from .proxy_saving_views import ProxySavingView

urlpatterns = [
    path("uso/", OrganizationUsageView.as_view(), name="usage"),
    path("manutencao/", MaintenanceView.as_view(), name="maintenance"),
    path("manutencao/backup/<str:name>/", MaintenanceBackupDownloadView.as_view(), name="maintenance-backup"),
    path("retention/save/", RetentionPolicyView.as_view(), name="retention-save"),
    path("retention/preview/", RetentionPreviewView.as_view(), name="retention-preview"),
    path("retention/<uuid:pk>/", RetentionRunView.as_view(), name="retention-run"),
    path("", SettingsPageView.as_view(), name="list"),
    path("saude/", SystemHealthView.as_view(), name="health"),
    path("primeiros-passos/", RedirectView.as_view(url="/settings/#saude"), name="first-steps"),
    path("tour/done/", TourDoneView.as_view(), name="tour-done"),
    path("tour/state/", TourStateView.as_view(), name="tour-state"),
    path("tour/toggle/", TourToggleView.as_view(), name="tour-toggle"),
    path("painel-no-jogo/toggle/", ControlPanelToggleView.as_view(), name="control-panel-toggle"),
    path("building-tables/toggle/", BuildingTablesToggleView.as_view(), name="building-tables-toggle"),
    path("economia-proxy/", ProxySavingView.as_view(), name="proxy-saving"),
    path("<str:key>/edit/", SettingEditView.as_view(), name="edit"),
    path("webshare/save/", WebshareSaveView.as_view(), name="webshare-save"),
    path("webshare/test/", WebshareTestView.as_view(), name="webshare-test"),
    path("ikabotapi/save/", IkabotApiSaveView.as_view(), name="ikabotapi-save"),
    path("ikabotapi/test/", IkabotApiTestView.as_view(), name="ikabotapi-test"),
    path("agent/save/", AgentSecuritySaveView.as_view(), name="agent-save"),
    path("agent/deploy/save/", AgentDeploySettingsSaveView.as_view(), name="agent-deploy-save"),
    path("snapshot-policy/save/", SnapshotPolicySaveView.as_view(), name="snapshot-policy-save"),
    path("workflows/auto-archive/", AutoArchiveWorkflowsView.as_view(), name="auto-archive-workflows"),
    path("workflows/max-runs/save/", SaveMaxRunsView.as_view(), name="save-max-runs"),
    path("spy-intel/save/", SaveSpyIntelSettingsView.as_view(), name="spy-intel-save"),
]
