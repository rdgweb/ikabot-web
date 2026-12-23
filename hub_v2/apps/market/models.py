"""
Model: InternalMarketOrder — resource trading between accounts.
"""

from django.db import models

from apps.orgs.scope import OrgScopedManager

from core.mixins.models import UUIDTimestampModel


class InternalMarketOrder(UUIDTimestampModel):
    """
    An internal resource trade order between player accounts.
    Managed by the market engine service.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    STATUS_CHOICES = [
        ("created", "Criado"),
        ("matched", "Pareado"),
        ("jobs_created", "Jobs criados"),
        ("jobs_running", "Jobs executando"),
        ("completed", "Concluído"),
        ("failed", "Falhou"),
        ("canceled", "Cancelado"),
    ]

    RESOURCE_CHOICES = [
        (0, "Madeira"),
        (1, "Vinho"),
        (2, "Mármore"),
        (3, "Cristal"),
        (4, "Enxofre"),
    ]

    # Buyer
    buyer_account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.CASCADE,
        related_name="market_orders_as_buyer",
    )
    buyer_game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="market_orders_as_buyer_ga",
    )
    buyer_node = models.ForeignKey(
        "accounts.Node",
        on_delete=models.CASCADE,
        related_name="market_orders_buyer_node",
    )
    buyer_city_index = models.IntegerField(default=1)
    buyer_market_city_index = models.IntegerField(null=True, blank=True)
    # Resolved at matching time — actual game city ID and Branch Office slot
    buyer_city_id = models.IntegerField(null=True, blank=True)
    buyer_branchoffice_pos = models.IntegerField(null=True, blank=True)
    target_city_id = models.IntegerField(null=True, blank=True)

    # Seller (matched later)
    seller_account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="market_orders_as_seller",
    )
    seller_game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="market_orders_as_seller_ga",
    )
    seller_node = models.ForeignKey(
        "accounts.Node",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="market_orders_seller_node",
    )
    seller_city_index = models.IntegerField(null=True, blank=True)
    # Resolved at matching time — actual game city ID and Branch Office slot
    seller_city_id = models.IntegerField(null=True, blank=True)
    seller_branchoffice_pos = models.IntegerField(null=True, blank=True)

    # Order details
    resource_idx = models.IntegerField(choices=RESOURCE_CHOICES)
    amount = models.IntegerField(default=0)
    unit_price = models.IntegerField(default=0)
    price_min = models.IntegerField(default=0)
    price_max = models.IntegerField(default=0)
    status = models.CharField(max_length=32, default="created", choices=STATUS_CHOICES)

    # Related jobs
    buy_job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    sell_job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    redistribution_job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    # Source context
    source_action_code = models.IntegerField(null=True, blank=True)
    source_reason = models.CharField(max_length=128, blank=True, default="")
    reason_detail = models.TextField(blank=True, default="")
    production_eta_seconds = models.IntegerField(null=True, blank=True)
    missing_resource_keys = models.CharField(max_length=128, blank=True, default="")
    result_note = models.TextField(blank=True, default="")
    # N-355: "Resolvido" on Mercado > Agora -- someone saw the failure; it leaves "Precisa de você"
    attention_cleared_at = models.DateTimeField(null=True, blank=True)
    attention_cleared_by = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order {self.id} [{self.status}] {self.amount}x res{self.resource_idx}"

    @property
    def total_value(self) -> int:
        return int(self.amount or 0) * int(self.unit_price or 0)


class BlackMarketOffer(UUIDTimestampModel):
    """Tracks offers listed on the game's Black Market by this hub."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    STATUS_CHOICES = [
        ("active", "Ativa"),
        ("sold", "Vendida"),
        ("cancelled", "Cancelada"),
        ("expired", "Expirada"),
    ]

    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        related_name="black_market_offers",
    )
    city_id = models.IntegerField()
    city_name = models.CharField(max_length=128, blank=True, default="")
    unit_id = models.IntegerField()
    unit_name = models.CharField(max_length=128, blank=True, default="")
    amount = models.IntegerField()
    unit_price = models.IntegerField()
    offer_resource = models.IntegerField(default=5)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default="active", db_index=True)
    game_offer_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    listed_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["game_account", "status"]),
            models.Index(fields=["unit_id", "status"]),
            models.Index(fields=["game_account", "city_id", "unit_id"]),
        ]

    def __str__(self):
        return f"BM {self.id} [{self.status}] {self.amount}x unit{self.unit_id} @ {self.unit_price}"

    @classmethod
    def avg_price(cls, unit_id: int) -> float | None:
        """Return avg sell price for this unit across all historical offers."""
        from django.db.models import Avg
        result = cls.objects.filter(unit_id=unit_id).aggregate(avg=Avg("unit_price"))
        return result["avg"]


class BlackMarketUnitQuote(UUIDTimestampModel):
    """Snapshot of Black Market unit price ranges captured during a runner execution."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        related_name="black_market_unit_quotes",
    )
    city_id = models.IntegerField()
    city_name = models.CharField(max_length=128, blank=True, default="")
    unit_id = models.IntegerField()
    unit_name = models.CharField(max_length=128, blank=True, default="")
    offer_resource = models.IntegerField(default=5)
    price_min = models.IntegerField(default=0)
    price_max = models.IntegerField(default=0)
    available_amount = models.IntegerField(default=0)
    active_offer_amount = models.IntegerField(default=0)
    active_offer_price = models.IntegerField(default=0)
    job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    captured_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["game_account", "city_id", "offer_resource"]),
            models.Index(fields=["unit_id", "offer_resource"]),
        ]

    def __str__(self):
        return (
            f"BMQuote {self.id} ga={self.game_account_id} city={self.city_id} "
            f"unit={self.unit_id} res={self.offer_resource} "
            f"{self.price_min}-{self.price_max} avail={self.available_amount}"
        )


class BlackMarketAvailableOffer(UUIDTimestampModel):
    """Available unit offers seen at a buyer's Branch Office (scanned by runner 808).

    Cleared and replaced on each scan for the same game_account + buyer_city_id.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        related_name="bm_available_offers",
    )
    buyer_city_id = models.IntegerField()
    seller_city_id = models.IntegerField()
    seller_city_name = models.CharField(max_length=128, blank=True, default="")
    seller_avatar = models.CharField(max_length=128, blank=True, default="")
    unit_id = models.IntegerField()
    unit_category = models.IntegerField(default=444)
    amount = models.IntegerField(default=0)
    price_per_unit = models.IntegerField(default=0)
    scanned_at = models.DateTimeField(null=True, blank=True)
    job = models.ForeignKey(
        "jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Meta:
        ordering = ["price_per_unit"]
        indexes = [
            models.Index(fields=["game_account", "buyer_city_id"]),
            models.Index(fields=["unit_id", "unit_category"]),
        ]

    def __str__(self):
        return (
            f"BMAvailOffer unit={self.unit_id} amt={self.amount} "
            f"price={self.price_per_unit} from={self.seller_avatar}"
        )


class PublicMarketScan(UUIDTimestampModel):
    """What one Branch Office of an account saw in the public market (runner 810, N-84).

    One row per account + city, replaced on every scan. kind="range_sync" rows only
    record the market range check (no offers were listed from that city).
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    KIND_CHOICES = [("full", "Varredura"), ("range_sync", "Só alcance")]

    game_account = models.ForeignKey(
        "accounts.GameAccount", on_delete=models.CASCADE, related_name="public_market_scans",
    )
    city_id = models.IntegerField()
    city_name = models.CharField(max_length=128, blank=True, default="")
    kind = models.CharField(max_length=16, choices=KIND_CHOICES, default="full")
    bo_level = models.IntegerField(default=0)
    max_range = models.IntegerField(default=0)
    range_before = models.IntegerField(default=0)
    offers_count = models.IntegerField(default=0)
    scanned_at = models.DateTimeField()
    job = models.ForeignKey("jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["-scanned_at"]
        constraints = [
            models.UniqueConstraint(fields=["game_account", "city_id"], name="uq_public_market_scan_ga_city"),
        ]

    def __str__(self):
        return f"PublicMarketScan {self.city_name} ({self.kind}) {self.scanned_at:%Y-%m-%d %H:%M}"


class PublicMarketOffer(UUIDTimestampModel):
    """One offer listed in the public market, as seen by a PublicMarketScan."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    RESOURCE_CHOICES = [(0, "Madeira"), (1, "Vinho"), (2, "Mármore"), (3, "Cristal"), (4, "Enxofre")]
    KIND_CHOICES = [("sell", "Vendendo"), ("buy", "Comprando")]

    scan = models.ForeignKey(PublicMarketScan, on_delete=models.CASCADE, related_name="offers")
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default="sell")
    resource_idx = models.IntegerField(choices=RESOURCE_CHOICES)
    city_id = models.IntegerField()
    city_name = models.CharField(max_length=128, blank=True, default="")
    player_name = models.CharField(max_length=128, blank=True, default="")
    amount = models.IntegerField(default=0)
    unit_price = models.IntegerField(default=0)
    distance = models.IntegerField(default=0)
    goods_per_minute = models.IntegerField(default=0)
    # the offering city belongs to one of the accounts managed by this hub
    is_internal = models.BooleanField(default=False)

    class Meta:
        ordering = ["resource_idx", "unit_price", "distance"]
        indexes = [
            models.Index(fields=["resource_idx", "kind", "unit_price"]),
        ]

    def __str__(self):
        return f"PublicMarketOffer {self.city_name} res={self.resource_idx} {self.amount}@{self.unit_price}"


class ConstructionMarketIntervention(UUIDTimestampModel):
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    STATUS_CHOICES = [
        ("pending", "Pendente"),
        ("approved", "Aprovada"),
        ("rejected", "Recusada"),
        ("sell_queued", "Venda enfileirada"),
        ("expired", "Expirada"),
    ]

    RESOURCE_CHOICES = InternalMarketOrder.RESOURCE_CHOICES

    account = models.ForeignKey(
        "accounts.Account",
        on_delete=models.CASCADE,
        related_name="construction_market_interventions",
    )
    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        related_name="construction_market_interventions",
    )
    node = models.ForeignKey(
        "accounts.Node",
        on_delete=models.CASCADE,
        related_name="construction_market_interventions",
    )
    source_job = models.ForeignKey(
        "jobs.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="construction_market_interventions",
    )
    sell_job = models.ForeignKey(
        "jobs.Job",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default="pending", db_index=True)
    wait_reason = models.CharField(max_length=64, blank=True, default="")
    eta_seconds = models.IntegerField(default=0)

    city_id = models.IntegerField(null=True, blank=True)
    city_name = models.CharField(max_length=128, blank=True, default="")
    building_name = models.CharField(max_length=128, blank=True, default="")

    needed_resource_idx = models.IntegerField(choices=RESOURCE_CHOICES)
    needed_amount = models.IntegerField(default=0)
    available_gold = models.IntegerField(default=0)
    min_gold = models.IntegerField(default=0)
    estimated_buy_unit_min = models.IntegerField(default=0)
    estimated_buy_unit_avg = models.IntegerField(default=0)
    estimated_buy_cost_min = models.IntegerField(default=0)
    estimated_buy_cost_avg = models.IntegerField(default=0)

    sale_city_id = models.IntegerField(null=True, blank=True)
    sale_city_name = models.CharField(max_length=128, blank=True, default="")
    sale_branchoffice_pos = models.IntegerField(null=True, blank=True)
    sale_resource_idx = models.IntegerField(choices=RESOURCE_CHOICES)
    sale_amount = models.IntegerField(default=0)
    sale_price_min = models.IntegerField(default=0)
    sale_price_max = models.IntegerField(default=0)
    sale_price_target = models.IntegerField(default=0)
    estimated_sale_gold = models.IntegerField(default=0)
    can_fund_min = models.BooleanField(default=False)
    can_fund_avg = models.BooleanField(default=False)

    telegram_chat_id = models.CharField(max_length=64, blank=True, default="")
    telegram_message_id = models.CharField(max_length=64, blank=True, default="")
    decision_note = models.TextField(blank=True, default="")
    decided_by = models.CharField(max_length=128, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["game_account", "status"]),
            models.Index(fields=["source_job", "status"]),
        ]

    def __str__(self):
        return f"CMI {self.id} [{self.status}] ga={self.game_account_id} need={self.needed_resource_idx}"

class PublicMarketOrder(UUIDTimestampModel):
    """N-350: what a construction plan buys from other players in the general market for one city and resource.

    The purchase job (action 812) buys it in trips, as many as the free merchant ships need; each trip is a
    PublicMarketPurchase.
    """
    objects = OrgScopedManager()

    STATUS_CHOICES = [
        ("open", "Comprando"),
        ("done", "Concluída"),
        ("stopped", "Parada"),
        ("failed", "Falhou"),
        ("cancelled", "Cancelada"),
    ]
    ACTIVE_STATUSES = ("open",)
    RESOURCE_CHOICES = [(0, "Madeira"), (1, "Vinho"), (2, "Mármore"), (3, "Cristal"), (4, "Enxofre")]

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="public_market_orders")
    source_job = models.ForeignKey("jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    job = models.ForeignKey("jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    resource_idx = models.IntegerField(choices=RESOURCE_CHOICES)
    target_city_id = models.IntegerField()
    target_city_name = models.CharField(max_length=128, blank=True, default="")
    buyer_city_id = models.IntegerField()
    buyer_city_name = models.CharField(max_length=128, blank=True, default="")
    buyer_branchoffice_pos = models.IntegerField(default=0)
    amount_needed = models.IntegerField(default=0, help_text="What the cities asking for it lack (sum of targets).")
    # N-354: the cities this purchase is for -- [{city_id, city_name, need, purpose, sent}]; the goods land in the buyer
    # city (its Branch Office) and each other city gets its need from there
    targets = models.JSONField(default=list, blank=True)
    purpose = models.CharField(max_length=255, blank=True, default="", help_text="What asked for it (building and level).")
    amount_target = models.IntegerField(default=0, help_text="What the order buys (up to two levels, minimum 5000).")
    amount_bought = models.IntegerField(default=0)
    amount_delivered = models.IntegerField(default=0)
    gold_spent = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    reason = models.CharField(max_length=255, blank=True, default="")
    # N-408: the same order looks again while nobody sells it; woken_by = sellers seen by another reading that already
    # brought a try forward (each one does it once)
    attempts = models.PositiveIntegerField(default=1)
    woken_by = models.JSONField(default=list, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    attention_cleared_at = models.DateTimeField(null=True, blank=True)
    attention_cleared_by = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["game_account", "target_city_id", "resource_idx", "status"])]

    def __str__(self):
        return f"PublicMarketOrder {self.target_city_name} res={self.resource_idx} {self.amount_bought}/{self.amount_target}"

    @property
    def progress_pct(self) -> int:
        return min(100, int(round(100 * self.amount_delivered / self.amount_target))) if self.amount_target else 0


class PublicMarketPurchase(UUIDTimestampModel):
    """N-350: one trip of a general market order -- bought from a seller, the ships going and coming back."""
    objects = OrgScopedManager()

    # N-360: refunded = the seller did not deliver; the game gave the gold back and the ships came back empty
    STATUS_CHOICES = [("traveling", "A caminho"), ("delivered", "Entregue"), ("failed", "Falhou"),
                      ("refunded", "Devolvida pelo vendedor")]

    order = models.ForeignKey(PublicMarketOrder, on_delete=models.CASCADE, related_name="purchases")
    seller_city_id = models.IntegerField()
    seller_city_name = models.CharField(max_length=128, blank=True, default="")
    seller_player = models.CharField(max_length=128, blank=True, default="")
    amount = models.IntegerField(default=0)
    unit_price = models.IntegerField(default=0)
    total_gold = models.BigIntegerField(default=0)
    ships = models.IntegerField(default=0)
    gold_before = models.BigIntegerField(null=True, blank=True)
    gold_after = models.BigIntegerField(null=True, blank=True)
    charged = models.BooleanField(default=True, help_text="The game took the gold when the purchase was made.")
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="traveling")
    bought_at = models.DateTimeField()
    arrival_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    forwarded = models.BooleanField(default=False, help_text="Sent on from the buyer city to the target city.")
    note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["bought_at"]

    def __str__(self):
        return f"PublicMarketPurchase {self.seller_city_name} {self.amount}@{self.unit_price} ({self.status})"


class SurplusSale(UUIDTimestampModel):
    """N-356: an account sells a resource it has too much of (above a percentage of the warehouse) to the general market
    buy requests, to pay for one a general market purchase lacks gold for. The sale job (action 813) reads the requests
    when it runs and sells to the best paying ones, only until the gold asked is reached."""
    objects = OrgScopedManager()

    STATUS_CHOICES = [
        ("open", "Vendendo"),
        ("done", "Concluída"),
        ("stopped", "Encerrada"),
        ("failed", "Falhou"),
        ("cancelled", "Cancelada"),
    ]
    ACTIVE_STATUSES = ("open",)
    RESOURCE_CHOICES = [(0, "Madeira"), (1, "Vinho"), (2, "Mármore"), (3, "Cristal"), (4, "Enxofre")]

    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="surplus_sales")
    job = models.ForeignKey("jobs.Job", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    order = models.ForeignKey(PublicMarketOrder, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="surplus_sales", help_text="The purchase it pays for, when one was opened.")
    city_id = models.IntegerField()
    city_name = models.CharField(max_length=128, blank=True, default="")
    branchoffice_pos = models.IntegerField(default=0)
    resource_idx = models.IntegerField(choices=RESOURCE_CHOICES, help_text="What is sold.")
    amount_max = models.IntegerField(default=0, help_text="The surplus: never more than this is sold.")
    gold_target = models.BigIntegerField(default=0, help_text="The gold the purchase lacks.")
    min_unit_price = models.IntegerField(default=0)
    for_resource_idx = models.IntegerField(null=True, blank=True, choices=RESOURCE_CHOICES, help_text="What it pays for.")
    purpose = models.CharField(max_length=255, blank=True, default="")
    amount_sold = models.IntegerField(default=0)
    gold_received = models.BigIntegerField(default=0)
    # [{buyer_city_id, buyer_city, buyer_player, amount, unit_price, ships, at}]
    sales = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")
    reason = models.CharField(max_length=255, blank=True, default="")
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["game_account", "status"])]

    def __str__(self):
        return f"SurplusSale {self.city_name} res={self.resource_idx} {self.amount_sold}/{self.amount_max}"

    @property
    def progress_pct(self) -> int:
        return min(100, int(round(100 * self.gold_received / self.gold_target))) if self.gold_target else 0

