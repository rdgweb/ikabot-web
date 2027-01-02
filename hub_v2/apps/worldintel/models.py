from django.db import models

from apps.orgs.scope import OrgScopedManager

from core.mixins.models import UUIDTimestampModel


class WorldDump(UUIDTimestampModel):
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.CASCADE,
        related_name="world_dumps",
    )
    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="world_dumps",
    )
    source_job_id = models.UUIDField(blank=True, null=True, db_index=True)
    scope_mode = models.CharField(max_length=32, default="own_islands")
    title = models.CharField(max_length=255, blank=True, default="")
    filters_json = models.JSONField(default=dict, blank=True)
    STATUS_CHOICES = [
        ("in_progress", "Em andamento"),
        ("complete", "Completo"),
        ("error", "Erro"),
    ]
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="complete", db_index=True)
    island_count = models.PositiveIntegerField(default=0)
    city_count = models.PositiveIntegerField(default=0)
    player_count = models.PositiveIntegerField(default=0)
    captured_at = models.DateTimeField()

    class Meta:
        ordering = ["-captured_at"]
        indexes = [
            models.Index(fields=["game_account", "captured_at"]),
            models.Index(fields=["account", "captured_at"]),
        ]

    def __str__(self):
        return self.title or f"Dump {self.captured_at:%Y-%m-%d %H:%M}"


class WorldDumpIsland(models.Model):
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    dump = models.ForeignKey(
        WorldDump,
        on_delete=models.CASCADE,
        related_name="islands",
    )
    island_id = models.CharField(max_length=32, db_index=True)
    name = models.CharField(max_length=128, blank=True, default="")
    x = models.PositiveIntegerField(default=0)
    y = models.PositiveIntegerField(default=0)
    resource_type = models.PositiveSmallIntegerField(default=0)
    resource_name = models.CharField(max_length=64, blank=True, default="")
    resource_level = models.PositiveSmallIntegerField(default=0)
    wood_level = models.PositiveSmallIntegerField(default=0)
    miracle_type = models.PositiveSmallIntegerField(default=0)
    miracle_name = models.CharField(max_length=128, blank=True, default="")
    miracle_level = models.PositiveSmallIntegerField(default=0)
    city_count = models.PositiveIntegerField(default=0)
    refreshed_at = models.DateTimeField(null=True, blank=True)
    helios_built = models.BooleanField(default=False)

    class Meta:
        ordering = ["x", "y", "name"]
        indexes = [
            models.Index(fields=["dump", "x", "y"]),
            models.Index(fields=["dump", "resource_type"]),
            models.Index(fields=["dump", "miracle_type"]),
        ]

    def __str__(self):
        return f"[{self.x}:{self.y}] {self.name}".strip()


class WorldDumpCity(models.Model):
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    dump = models.ForeignKey(
        WorldDump,
        on_delete=models.CASCADE,
        related_name="cities",
    )
    island = models.ForeignKey(
        WorldDumpIsland,
        on_delete=models.CASCADE,
        related_name="cities",
    )
    position = models.PositiveSmallIntegerField(default=0)
    game_city_id = models.CharField(max_length=32, blank=True, default="")
    name = models.CharField(max_length=128, blank=True, default="")
    owner_id = models.CharField(max_length=32, blank=True, default="")
    owner_name = models.CharField(max_length=128, blank=True, default="")
    ally_id = models.CharField(max_length=32, blank=True, default="")
    ally_tag = models.CharField(max_length=32, blank=True, default="")
    level = models.PositiveIntegerField(default=0)
    type = models.CharField(max_length=32, blank=True, default="")
    state = models.CharField(max_length=32, blank=True, default="")
    in_fight = models.BooleanField(default=False)
    has_treaties = models.BooleanField(default=False)
    view_able = models.PositiveSmallIntegerField(default=0)
    infested_by_plague = models.BooleanField(default=False)
    actions_json = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["island__x", "island__y", "name"]
        indexes = [
            models.Index(fields=["dump", "owner_name"]),
            models.Index(fields=["dump", "owner_id"]),
            models.Index(fields=["dump", "ally_tag"]),
            models.Index(fields=["dump", "type"]),
            models.Index(fields=["dump", "state"]),
            models.Index(fields=["game_city_id"], name="worldintel_city_gameid_idx"),  # N-123
        ]

    def __str__(self):
        return f"{self.name} ({self.owner_name or 'sem dono'})"


class WorldDumpPlayer(models.Model):
    """Consolidated player scores extracted from avatarScores in island view."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    dump = models.ForeignKey(
        WorldDump,
        on_delete=models.CASCADE,
        related_name="players",
    )
    owner_id = models.CharField(max_length=32, db_index=True)
    owner_name = models.CharField(max_length=128, blank=True, default="")
    ally_tag = models.CharField(max_length=32, blank=True, default="")
    ally_id = models.CharField(max_length=32, blank=True, default="")
    world_rank = models.PositiveIntegerField(default=0)
    building_score = models.BigIntegerField(default=0)
    research_score = models.BigIntegerField(default=0)
    army_score = models.BigIntegerField(default=0)
    trader_score = models.BigIntegerField(default=0)
    city_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["world_rank"]
        indexes = [
            models.Index(fields=["dump", "owner_id"]),
            models.Index(fields=["dump", "ally_tag"]),
            models.Index(fields=["dump", "world_rank"]),
            models.Index(fields=["dump", "building_score"]),
        ]
        unique_together = [["dump", "owner_id"]]

    def __str__(self):
        return f"{self.owner_name} (rank {self.world_rank})"

    @property
    def total_score(self):
        return self.building_score + self.research_score + self.army_score


class PlayerMark(UUIDTimestampModel):
    """N-174/N-175: a player marked by the organization — a possible multi account (left out of spying, rich target
    alerts and piracy targets) or a piracy target picked by hand."""

    objects = OrgScopedManager()

    KIND_MULTI = "multi"
    KIND_PIRATE = "pirate_target"
    KIND_IP_SHARE = "ip_share"
    KIND_IGNORE_CITY = "ignore_city"
    KIND_IGNORE_PLAYER = "ignore_player"
    KIND_IGNORE_TAG = "ignore_tag"
    KIND_FRIEND = "friend"                       # N-452: a friend added here, not in the game
    KIND_FRIEND_TAG = "friend_tag"               # N-453: a whole alliance (owner_name is its tag)
    KIND_CHOICES = [(KIND_MULTI, "Possível multi conta"), (KIND_PIRATE, "Alvo de pirataria"),
                    (KIND_IP_SHARE, "Compartilhamento de IP"),
                    (KIND_IGNORE_PLAYER, "Ignorar jogador"), (KIND_IGNORE_TAG, "Ignorar aliança"),
                    (KIND_IGNORE_CITY, "Ignorar cidade"), (KIND_FRIEND, "Amigo"),
                    (KIND_FRIEND_TAG, "Aliança amiga")]

    organization = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="player_marks")
    server_id = models.CharField(max_length=32, db_index=True)
    owner_id = models.CharField(max_length=32, blank=True, default="")
    owner_name = models.CharField(max_length=128)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    main_owner_name = models.CharField(max_length=128, blank=True, default="")
    note = models.CharField(max_length=255, blank=True, default="")
    created_by = models.CharField(max_length=150, blank=True, default="")
    # N-469: only these go for a piracy target; empty, any account of the organization
    accounts = models.ManyToManyField("accounts.GameAccount", blank=True, related_name="+")
    rules = models.JSONField(blank=True, default=dict)           # what is not here follows the settings of each account

    class Meta:
        ordering = ["owner_name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "server_id", "owner_name", "kind"], name="worldintel_player_mark_unique"),
        ]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.owner_name}"


class IslandChange(models.Model):
    """N-440: what the island monitor (601) saw change on an island, as the notice told it."""

    objects = OrgScopedManager()

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="island_changes")
    server_id = models.CharField(max_length=32)
    x = models.PositiveSmallIntegerField()
    y = models.PositiveSmallIntegerField()
    text = models.TextField()                   # one line per change
    seen_at = models.DateTimeField()

    class Meta:
        ordering = ["-seen_at"]
        indexes = [models.Index(fields=["server_id", "seen_at"])]

    def __str__(self):
        return f"[{self.x}:{self.y}] {self.server_id}"
