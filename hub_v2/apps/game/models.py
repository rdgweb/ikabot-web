"""
Models: AccountSnapshot, AccountSnapshotHistory — game state tracking.

Snapshots are per GameAccount (one per Ikariam server character).
The ``account`` FK is kept for convenience / backward compatibility.
"""

from django.conf import settings
from django.db import models

from apps.orgs.scope import OrgScopedManager

from core.mixins.models import UUIDTimestampModel


class AccountSnapshot(UUIDTimestampModel):
    """
    Current game state for a game account (cities, resources, buildings).
    Updated each time a status runner executes.
    One-to-one with GameAccount.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.CASCADE,
        related_name="snapshots",
        help_text="Lobby account (denormalized for convenience)",
    )
    game_account = models.OneToOneField(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="snapshot",
        help_text="Game account (per-server). New snapshots should set this.",
    )
    # Game state data stored as JSON
    base_snapshot = models.JSONField(
        default=dict, blank=True,
        help_text="Account-level stats (gold, research, etc.)",
    )
    cities = models.JSONField(
        default=dict, blank=True,
        help_text="Cities with resources, buildings",
    )
    military = models.JSONField(
        default=dict, blank=True,
        help_text="Troops and fleet data",
    )
    movements = models.JSONField(
        default=dict, blank=True,
        help_text="Military advisor state — active movements, battles, occupied ports",
    )
    # Tracking
    source_job_id = models.UUIDField(blank=True, null=True)
    full_snapshot_updated_at = models.DateTimeField(
        null=True, blank=True,
        help_text=(
            "Set only by full check_status runs (not partial patches). "
            "Runners use this field to determine if a full refresh is needed."
        ),
    )

    class Meta:
        verbose_name = "Account Snapshot"

    def __str__(self):
        if self.game_account:
            return f"Snapshot: {self.game_account}"
        return f"Snapshot: {self.account}"


class AccountSnapshotHistory(UUIDTimestampModel):
    """
    Historical snapshots for trend analysis.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.CASCADE,
        related_name="snapshot_history",
    )
    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="snapshot_history",
    )
    base_snapshot = models.JSONField(default=dict)
    cities = models.JSONField(default=dict)
    military = models.JSONField(default=dict)
    captured_at = models.DateTimeField()

    class Meta:
        ordering = ["-captured_at"]
        indexes = [
            models.Index(fields=["account", "-captured_at"]),
            models.Index(fields=["game_account", "-captured_at"]),
        ]

    def __str__(self):
        return f"History {self.game_account_id or self.account_id} @ {self.captured_at}"


class AccountHistoryMetric(models.Model):
    """Exact KPI values of an old snapshot, without its large detailed payload (N-181)."""

    objects = OrgScopedManager()
    id = models.UUIDField(primary_key=True)  # same identity as the source snapshot
    account = models.ForeignKey("accounts.Account", on_delete=models.CASCADE)
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, null=True, blank=True)
    captured_at = models.DateTimeField()
    metrics = models.JSONField()

    class Meta:
        indexes = [models.Index(fields=["game_account", "captured_at"], name="game_metric_account_time")]


class CardImage(UUIDTimestampModel):
    """N-274: an image a user uploaded for the account cards — kept as a file in the persistent media folder
    (MEDIA_ROOT/card_images/<user>/), reduced and re-encoded by the hub; only its owner sees it. A gallery: the same
    image can be the background of many cards."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="card_images")
    path = models.CharField(max_length=255)           # relative to MEDIA_ROOT
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]


class DashboardCardPref(UUIDTimestampModel):
    """N-274: how one user sees one account's card on the Painel do Jogo — its place in the list, its settings (name,
    tag, accent, indicators, tab, density, collapsed) and its style (theme, background, texture, animation). Each user
    arranges their own panel."""

    objects = OrgScopedManager()   # by its game account's organization

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="dashboard_card_prefs")
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="dashboard_card_prefs")
    position = models.PositiveIntegerField(null=True, blank=True)
    settings = models.JSONField(default=dict, blank=True)
    image = models.ForeignKey(CardImage, on_delete=models.SET_NULL, null=True, blank=True, related_name="cards")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "game_account"], name="game_card_pref_unique")]


class SeaDeparture(models.Model):
    """N-434: one departure by sea (a shipment, a raid going or coming back), with and without Poseidon's bonus, and
    why the miracle was or was not used for it. Kept for a month."""

    KINDS = ("ship", "raid_out", "raid_back")

    objects = OrgScopedManager()

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="sea_departures")
    job_id = models.UUIDField(null=True, blank=True)
    kind = models.CharField(max_length=10)
    origin_id = models.CharField(max_length=20, blank=True, default="")
    target_id = models.CharField(max_length=20, blank=True, default="")
    ships = models.PositiveSmallIntegerField(default=0)
    freighters = models.BooleanField(default=False)
    seconds = models.PositiveIntegerField()
    normal_seconds = models.PositiveIntegerField()
    loading_seconds = models.PositiveIntegerField(default=0)
    boosted = models.BooleanField(default=False)
    activated = models.BooleanField(default=False)       # the miracle was activated for this departure
    state = models.CharField(max_length=12, blank=True, default="")
    reason = models.CharField(max_length=120, blank=True, default="")
    left_seconds = models.PositiveIntegerField(default=0)
    sailed_at = models.DateTimeField()
    bonus_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-sailed_at"]
        indexes = [models.Index(fields=["game_account", "sailed_at"], name="game_sea_account_time")]
