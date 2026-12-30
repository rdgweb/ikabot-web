from django.urls import path

from .api.agent import (
    BlackboxTokenView,
    LoginContextView,
    CaptchaChallengeCreateView,
    CaptchaChallengePollView,
    CaptchaChallengeResultView,
    CaptchaSeenView,
    CurrentSnapshotView,
    MilitaryMovementsUpdateView,
    PatchSnapshotBaseView,
    PatchSnapshotBuildingView,
    PatchSnapshotResourcesView,
    PatchSnapshotGoldView,
    PatchSnapshotShipsView,
    SeaDecisionView,
    SeaDepartureView,
    SolveCaptchaView,
    UpdateSnapshotView,
)

app_name = "agent-game"

urlpatterns = [
    path("snapshots/", UpdateSnapshotView.as_view(), name="snapshots"),
    path("snapshots/current/", CurrentSnapshotView.as_view(), name="snapshots-current"),
    path("snapshots/patch-base/", PatchSnapshotBaseView.as_view(), name="snapshots-patch-base"),
    path("snapshots/patch-building/", PatchSnapshotBuildingView.as_view(), name="snapshots-patch-building"),
    path("snapshots/patch-resources/", PatchSnapshotResourcesView.as_view(), name="snapshots-patch-resources"),
    path("snapshots/patch-ships/", PatchSnapshotShipsView.as_view(), name="snapshots-patch-ships"),
    path("snapshots/patch-gold/", PatchSnapshotGoldView.as_view(), name="snapshots-patch-gold"),
    path("blackbox/token/", BlackboxTokenView.as_view(), name="blackbox-token"),
    path("login-context/", LoginContextView.as_view(), name="login-context"),
    path("captcha/solve/", SolveCaptchaView.as_view(), name="captcha-solve"),
    path("captcha/challenge/", CaptchaChallengeCreateView.as_view(), name="captcha-challenge-create"),
    path("captcha/challenge/<int:pk>/", CaptchaChallengePollView.as_view(), name="captcha-challenge-poll"),
    path("captcha/challenge/<int:pk>/result/", CaptchaChallengeResultView.as_view(), name="captcha-challenge-result"),
    path("captcha/seen/", CaptchaSeenView.as_view(), name="captcha-seen"),
    path("jobs/<uuid:job_id>/sea-decision/", SeaDecisionView.as_view(), name="sea-decision"),
    path("jobs/<uuid:job_id>/sea-departure/", SeaDepartureView.as_view(), name="sea-departure"),
    path("military-movements/", MilitaryMovementsUpdateView.as_view(), name="military-movements"),
]
