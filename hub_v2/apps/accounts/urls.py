from django.urls import path

from .views import (
    DockerHostListView, DockerHostCreateView, DockerHostEditView, DockerHostTokenRotateView,
    NodeListView, NodeDetailView, NodeCreateView, NodeEditView, NodeDeleteView, NodeDeployView,
    NodeToggleView, NodeTokenRotateView, NodeProxyTestView, NodeQueuePurgeView,
    NodeCancelUpdateView, NodeRequestUpdateView, PlatformNodeCreateView,
    AccountListView, AccountDetailView, AccountCreateView, AccountEditView, AccountDeleteView,
    AccountToggleView, AccountFirstLoginView,
    GameAccountToggleView,
    GameAccountAvatarView,
    GameAccountBuildTimeView,
    GameAccountGovernmentTimeView,
    GameAccountMarketToggleView,
    GameAccountMarketStockView,
    GameAccountMarketGoldView,
    GameAccountPublicMarketPriceView,
    GameAccountSurplusSwapView,
    GameAccountPublicMarketToggleView,
)

app_name = "accounts"

urlpatterns = [
    path("docker-hosts/", DockerHostListView.as_view(), name="docker-host-list"),
    path("docker-hosts/create/", DockerHostCreateView.as_view(), name="docker-host-create"),
    path("docker-hosts/<uuid:pk>/edit/", DockerHostEditView.as_view(), name="docker-host-edit"),
    path("docker-hosts/<uuid:pk>/new-key/", DockerHostTokenRotateView.as_view(), name="docker-host-new-key"),
    # Nodes
    path("nodes/", NodeListView.as_view(), name="node-list"),
    path("nodes/create/", NodeCreateView.as_view(), name="node-create"),
    path("nodes/plataforma/", PlatformNodeCreateView.as_view(), name="node-platform"),
    path("nodes/<uuid:pk>/", NodeDetailView.as_view(), name="node-detail"),
    path("nodes/<uuid:pk>/edit/", NodeEditView.as_view(), name="node-edit"),
    path("nodes/<uuid:pk>/delete/", NodeDeleteView.as_view(), name="node-delete"),
    path("nodes/<uuid:pk>/toggle/", NodeToggleView.as_view(), name="node-toggle"),
    path("nodes/<uuid:pk>/deploy/", NodeDeployView.as_view(), name="node-deploy"),
    path("nodes/<uuid:pk>/new-key/", NodeTokenRotateView.as_view(), name="node-new-key"),
    path("nodes/<uuid:pk>/proxy-test/", NodeProxyTestView.as_view(), name="node-proxy-test"),
    path("nodes/<uuid:pk>/purge-queue/", NodeQueuePurgeView.as_view(), name="node-purge-queue"),
    path("nodes/<uuid:pk>/request-update/", NodeRequestUpdateView.as_view(), name="node-request-update"),
    path("nodes/<uuid:pk>/cancel-update/", NodeCancelUpdateView.as_view(), name="node-cancel-update"),
    # Accounts
    path("", AccountListView.as_view(), name="account-list"),
    path("create/", AccountCreateView.as_view(), name="account-create"),
    path("<uuid:pk>/", AccountDetailView.as_view(), name="account-detail"),
    path("<uuid:pk>/edit/", AccountEditView.as_view(), name="account-edit"),
    path("<uuid:pk>/delete/", AccountDeleteView.as_view(), name="account-delete"),
    path("<uuid:pk>/primeiro-acesso/", AccountFirstLoginView.as_view(), name="account-first-login"),
    path("<uuid:pk>/toggle/", AccountToggleView.as_view(), name="account-toggle"),
    # Game Accounts
    path("game-account/<uuid:pk>/toggle/", GameAccountToggleView.as_view(), name="game-account-toggle"),
    path("game-account/<uuid:pk>/avatar/", GameAccountAvatarView.as_view(), name="game-account-avatar"),
    path("game-account/<uuid:pk>/build-time/", GameAccountBuildTimeView.as_view(), name="game-account-build-time"),
    path("game-account/<uuid:pk>/government-time/", GameAccountGovernmentTimeView.as_view(), name="game-account-government-time"),
    path("game-account/<uuid:pk>/market-toggle/", GameAccountMarketToggleView.as_view(), name="game-account-market-toggle"),
    path("game-account/<uuid:pk>/market-stock-limit/", GameAccountMarketStockView.as_view(), name="game-account-market-stock"),
    path("game-account/<uuid:pk>/market-gold-limit/", GameAccountMarketGoldView.as_view(), name="game-account-market-gold"),
    path("game-account/<uuid:pk>/public-market-toggle/", GameAccountPublicMarketToggleView.as_view(), name="game-account-public-market-toggle"),
    path("game-account/<uuid:pk>/public-market-price/", GameAccountPublicMarketPriceView.as_view(), name="game-account-public-market-price"),
    path("game-account/<uuid:pk>/surplus-swap/", GameAccountSurplusSwapView.as_view(), name="game-account-surplus-swap"),
]
