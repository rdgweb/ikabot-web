"""Piracy (N-210/N-211): the month's champions and the raids that carry the capture points to them.

Every month (one piracy ranking) two accounts of the organization on a server are the champions: they convert all
their capture points into crew (the strongest crews) and raid the targets added by hand. The other accounts keep their
points, converting only a share now and then, and the points are gathered towards the champions: whenever an account's
ship is free, the hub picks whom it raids — someone earlier on the way (origin -> passer -> champion) of another lobby,
that it surely beats and that it did not raid in the last 7 days. In the game each side gets a random -10%..+10% on its crew strength and the winner takes
ALL the capture points at once, so a sure win needs crew > target crew x 1.1 / 0.9. Targets added by hand (players
outside the hub) are raided too; their crew is unknown, so the win is not sure.
"""
from django.db import models

from apps.orgs.scope import OrgScopedManager
from core.mixins.models import UUIDTimestampModel


class PiracyMonth(UUIDTimestampModel):
    """One month of the piracy ranking on one server, with its plan."""

    objects = OrgScopedManager()

    OPEN, CLOSED = "open", "closed"
    STATUS_CHOICES = [(OPEN, "Em andamento"), (CLOSED, "Encerrado")]

    organization = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="piracy_months")
    server_id = models.CharField(max_length=32)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=OPEN, db_index=True)
    chosen_by = models.CharField(max_length=12, default="sorteio")        # sorteio | escolha
    share_percent = models.PositiveSmallIntegerField(default=3)        # N-255: origins convert about this share (1-4% drawn)...
    share_every_hours = models.PositiveSmallIntegerField(default=24)   # ...once in this many hours
    min_win_percent = models.PositiveSmallIntegerField(default=95)     # raid only with at least this chance of winning
    min_points = models.PositiveIntegerField(default=10000)            # an account is taken from once it holds this many points
    paused = models.BooleanField(default=False)                        # paused: every account plays as if there were no plan
    rotate_days = models.PositiveSmallIntegerField(default=7)          # origins and passers swap roles every this many days
    turn_at = models.DateTimeField(null=True, blank=True)              # a ranking turn inside the plan: roles swap there too
    pair_days = models.PositiveSmallIntegerField(default=3)            # N-255: the same raider takes from the same account once in this many days
    turns = models.JSONField(default=dict, blank=True)                 # N-263: the 3-day agendas ("block:N": [{champion: passer}])
    turn_hour = models.PositiveSmallIntegerField(default=14)           # N-263: the plan's day turns at this hour (game's clock)
    direct_points = models.PositiveIntegerField(default=20000)         # N-263: a champion takes an origin directly from this
    notes = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return f"{self.server_id} {self.starts_at:%d/%m}–{self.ends_at:%d/%m}"



class PiracyChampion(models.Model):
    """A champion of the month: the end of one group's routes."""

    objects = OrgScopedManager()

    month = models.ForeignKey(PiracyMonth, on_delete=models.CASCADE, related_name="champions")
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_championships")
    group = models.PositiveSmallIntegerField(default=1)

    class Meta:
        unique_together = [("month", "game_account")]
        ordering = ["group"]


class PiracyMember(models.Model):
    """An account's place in the month: origin (only raided), passer (raids origins, raided by the champion) or champion."""

    objects = OrgScopedManager()

    ORIGIN, PASSER, CHAMPION = "origin", "passer", "champion"
    ROLE_CHOICES = [(ORIGIN, "Origem"), (PASSER, "Passagem"), (CHAMPION, "Campeã")]
    LEVEL = {ORIGIN: 0, PASSER: 1, CHAMPION: 2}

    month = models.ForeignKey(PiracyMonth, on_delete=models.CASCADE, related_name="members")
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_memberships")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    group = models.PositiveSmallIntegerField(default=1)

    class Meta:
        unique_together = [("month", "game_account")]
        ordering = ["group", "role"]


class PiracyTarget(UUIDTimestampModel):
    """A player outside the hub added by hand as a target: the organization's accounts raid it when they can."""

    objects = OrgScopedManager()

    organization = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="piracy_targets")
    server_id = models.CharField(max_length=32)
    player_name = models.CharField(max_length=64)
    city_id = models.CharField(max_length=32, blank=True, default="")
    island_id = models.CharField(max_length=32, blank=True, default="")
    active = models.BooleanField(default=True)
    note = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["player_name"]
        unique_together = [("organization", "server_id", "player_name")]

    def __str__(self):
        return f"{self.player_name} ({self.server_id})"


class PiracyRoute(UUIDTimestampModel):
    """One raid decided by the hub: `raider` takes the capture points of `target` (an account of the organization) or
    of `outside` (a target added by hand)."""

    objects = OrgScopedManager()

    PLANNED, SENT, DONE, FAILED, SKIPPED = "planned", "sent", "done", "failed", "skipped"
    STATUS_CHOICES = [(PLANNED, "Planejado"), (SENT, "A caminho"), (DONE, "Feito"), (FAILED, "Falhou"), (SKIPPED, "Pulado")]

    month = models.ForeignKey(PiracyMonth, on_delete=models.CASCADE, related_name="routes")
    group = models.PositiveSmallIntegerField(default=1)
    week = models.PositiveSmallIntegerField(default=1)          # week of the month the raid happened in
    stage = models.PositiveSmallIntegerField(default=1)         # 1: passer takes; 2: champion takes; 3: a target added by hand
    raider = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_raids_planned")
    target = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, null=True, blank=True,
                               related_name="piracy_raids_suffered")
    outside = models.ForeignKey(PiracyTarget, on_delete=models.SET_NULL, null=True, blank=True, related_name="raids")
    target_points = models.IntegerField(null=True, blank=True)  # capture points the target had when the raid was decided
    raider_crew = models.IntegerField(null=True, blank=True)
    target_crew = models.IntegerField(null=True, blank=True)
    due_from = models.DateTimeField()
    due_until = models.DateTimeField()
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PLANNED, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    arrives_at = models.DateTimeField(null=True, blank=True)   # N-263: when the raid lands (the game's time, sent with "sent")
    done_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["raider", "status"], name="piracy_route_raider_idx")]

    def __str__(self):
        return f"{self.raider_id} <- {self.target_id or self.outside_id} ({self.status})"

    @property
    def target_name(self) -> str:
        return self.target.name if self.target_id else (self.outside.player_name if self.outside_id else "?")


class PiracyRank(models.Model):
    """N-441: one player in one daily list of the capture points ranking. Each account only sees the ten places around
    its own, so the list of the day is what all the accounts of the organization saw, put together."""

    objects = OrgScopedManager()

    organization = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="piracy_ranks")
    server_id = models.CharField(max_length=32)
    list_at = models.DateTimeField()                 # when the game published the list (once a day)
    round_ends = models.DateTimeField()              # when the points go back to zero
    avatar_id = models.CharField(max_length=32)
    player_name = models.CharField(max_length=128, blank=True, default="")
    city_id = models.CharField(max_length=32, blank=True, default="")       # the town of the fortress
    island_id = models.CharField(max_length=32, blank=True, default="")
    place = models.PositiveIntegerField()
    score = models.PositiveIntegerField()
    read_by = models.ForeignKey("accounts.GameAccount", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    read_at = models.DateTimeField()

    class Meta:
        ordering = ["-list_at", "place"]
        constraints = [models.UniqueConstraint(fields=["organization", "server_id", "list_at", "avatar_id"],
                                               name="piracy_rank_once")]
        indexes = [models.Index(fields=["organization", "server_id", "round_ends"], name="piracy_rank_round_idx")]

    def __str__(self):
        return f"#{self.place} {self.player_name} ({self.list_at:%d/%m})"


class PiracyColony(UUIDTimestampModel):
    """N-441: a temporary colony of the special cycle, from the order to found it until it is abandoned."""

    objects = OrgScopedManager()

    SAILING, BUILDING, READY, LEAVING, DONE, FAILED = "sailing", "building", "ready", "leaving", "done", "failed"
    WAITING = "waiting"                          # N-443: not founded yet, waits for ships or citizens; one for each account
    STATUS_CHOICES = [(SAILING, "Navegando"), (BUILDING, "Construindo"), (READY, "Pronta"), (LEAVING, "Saindo"),
                      (DONE, "Encerrada"), (FAILED, "Não saiu"), (WAITING, "Esperando")]
    OPEN = (SAILING, BUILDING, READY, LEAVING)

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_colonies")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=SAILING, db_index=True)
    avatar_id = models.CharField(max_length=32)                                  # whom it was founded for
    player_name = models.CharField(max_length=128, blank=True, default="")
    target_city_id = models.CharField(max_length=32, blank=True, default="")
    target_island_id = models.CharField(max_length=32, blank=True, default="")
    points = models.PositiveIntegerField(default=0)                              # what the ranking said when it was chosen
    island_id = models.CharField(max_length=32, blank=True, default="")
    position = models.PositiveSmallIntegerField(default=0)
    x = models.PositiveSmallIntegerField(default=0)
    y = models.PositiveSmallIntegerField(default=0)
    known_towns = models.JSONField(default=list, blank=True)                     # the account's towns before it: never abandoned
    town_id = models.CharField(max_length=32, blank=True, default="")
    wanted_level = models.PositiveSmallIntegerField(default=1)
    level = models.PositiveSmallIntegerField(default=0)
    arrives_at = models.DateTimeField(null=True, blank=True)
    next_at = models.DateTimeField(null=True, blank=True)                        # when there is something to look at again
    moved_at = models.DateTimeField(null=True, blank=True)                       # the last time its fortress went up
    ready_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True, default="")
    ships = models.PositiveSmallIntegerField(default=0)                          # N-443: merchant ships kept for it while it waits
    supply = models.JSONField(default=dict, blank=True)                          # N-470: the last goods sent to raise it: {"wood", "marble", "arrives"}
    town_name = models.CharField(max_length=32, blank=True, default="")          # N-472: the name asked for it in the game
    gone_at = models.DateTimeField(null=True, blank=True)                        # N-470: when the target town was seen without its fortress
    razed_at = models.DateTimeField(null=True, blank=True)                       # N-481: its fortress was demolished, it only waits to be abandoned
    # the workers that left the gathering to be its settlers: {"city_id", "since", "items": [{"resource", "before", "taken"}]}
    workers = models.JSONField(default=dict, blank=True)
    workers_at = models.DateTimeField(null=True, blank=True)                     # when to try to put them back; empty: none to put back

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.game_account_id} [{self.x}:{self.y}] {self.status}"


class PiracyRaid(UUIDTimestampModel):
    """N-441: one raid on a player of the ranking, from the fortress or from a temporary colony, and what it brought."""

    objects = OrgScopedManager()

    SENT, WON, LOST, REFUSED = "sent", "won", "lost", "refused"
    STATUS_CHOICES = [(SENT, "No mar"), (WON, "Trouxe pontos"), (LOST, "Voltou vazio"), (REFUSED, "Não saiu")]

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_raids")
    colony = models.ForeignKey(PiracyColony, on_delete=models.SET_NULL, null=True, blank=True, related_name="raids")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=SENT, db_index=True)
    avatar_id = models.CharField(max_length=32)
    player_name = models.CharField(max_length=128, blank=True, default="")
    city_id = models.CharField(max_length=32, blank=True, default="")
    island_id = models.CharField(max_length=32, blank=True, default="")
    points = models.PositiveIntegerField(default=0)                              # what the ranking said
    list_at = models.DateTimeField(null=True, blank=True)                        # in which list
    distance = models.FloatField(default=0)
    reason = models.CharField(max_length=120, blank=True, default="")            # why this one
    crew = models.PositiveIntegerField(default=0)
    points_before = models.PositiveIntegerField(default=0)
    converting = models.PositiveIntegerField(default=0)                          # points that leave while the raid is away
    points_after = models.PositiveIntegerField(null=True, blank=True)
    gained = models.IntegerField(null=True, blank=True)
    to_convert = models.PositiveIntegerField(default=0)                          # N-442: points of the raids still to become crew then
    crew_total = models.PositiveIntegerField(default=0)                          # and the crew the job had made until then
    code = models.SmallIntegerField(null=True, blank=True)                       # the mark of the fortress on the island screen
    beaten = models.BooleanField(null=True, blank=True)                          # N-458: lost the fight, as the game told it; None = not told
    sent_at = models.DateTimeField()
    lands_at = models.DateTimeField(null=True, blank=True)
    back_at = models.DateTimeField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-sent_at"]
        indexes = [models.Index(fields=["game_account", "sent_at"], name="piracy_raid_account_idx")]

    def __str__(self):
        return f"{self.game_account_id} -> {self.player_name} ({self.status})"


class PiracyPrize(UUIDTimestampModel):
    """N-449: the prize of one round for one account: the Temple of Athena, what was expected and what came."""

    objects = OrgScopedManager()

    NONE, ASKED, ACTIVE, FAILED, BUSY, MISSING = "", "asked", "active", "failed", "busy", "missing"
    ATHENA_CHOICES = [(ASKED, "Pedida"), (ACTIVE, "Ativada"), (FAILED, "Falhou"), (BUSY, "Regenerando"), (MISSING, "Sem templo")]

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="piracy_prizes")
    round_ends = models.DateTimeField()
    place = models.PositiveIntegerField(default=0)
    points = models.PositiveIntegerField(default=0)
    athena = models.CharField(max_length=10, choices=ATHENA_CHOICES, blank=True, default=NONE)
    asked_at = models.DateTimeField(null=True, blank=True)
    job_id = models.UUIDField(null=True, blank=True)                             # the job that activates it
    told_at = models.DateTimeField(null=True, blank=True)                        # when the notice of the last hours went out
    expected = models.JSONField(default=dict, blank=True)                        # {city id: of each resource}
    received = models.JSONField(default=dict, blank=True)                        # {city id: {"each", "exact"}}
    closed_at = models.DateTimeField(null=True, blank=True)
    ambrosia = models.PositiveIntegerField(null=True, blank=True)                # the last balance seen
    ambrosia_gained = models.PositiveIntegerField(default=0)
    missions = models.JSONField(default=dict, blank=True)                        # N-476: {"count", "gold", "points"} of the missions of the round

    class Meta:
        ordering = ["-round_ends"]
        constraints = [models.UniqueConstraint(fields=["game_account", "round_ends"], name="piracy_prize_once")]

    def __str__(self):
        return f"{self.game_account_id} {self.round_ends:%d/%m} {self.place}"
