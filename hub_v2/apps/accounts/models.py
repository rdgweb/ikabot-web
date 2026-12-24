"""
Models: Node (agent server), Account (lobby account), GameAccount (sub-account/character).

Account hierarchy:
  - Account: lobby-level credentials (email + password + gf_token).
    Created manually by the user. One per Gameforge login.
  - GameAccount: individual server character discovered from the lobby.
    Auto-created by discover_characters results. Each one maps to a
    specific Ikariam server (e.g. s61-br).
"""

import secrets

from django.conf import settings
from django.db import models

from apps.orgs.scope import OrgScopedManager
from apps.orgs.services import default_organization_id

from core.mixins.models import UUIDTimestampModel


class Node(UUIDTimestampModel):
    """
    Represents an agent server (physical or virtual).
    Each node runs one agent_v2 instance.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    name = models.CharField(max_length=64)   # N-106: unique per organization (Meta)
    description = models.TextField(blank=True, default="")
    location = models.CharField(max_length=128, blank=True, default="")
    # N-106: who owns it. Stage 1 fills it with the default organization; nothing filters by it yet.
    organization = models.ForeignKey(
        "orgs.Organization", on_delete=models.PROTECT, null=True, blank=True,
        default=default_organization_id, related_name="nodes",
    )

    # Network
    proxy = models.CharField(max_length=256, blank=True, default="")
    external_ip = models.CharField(max_length=64, blank=True, default="")
    ip_source = models.CharField(max_length=64, blank=True, default="")
    ip_checked_at = models.DateTimeField(blank=True, null=True)

    # Agent info (reported via heartbeat)
    agent_name = models.CharField(max_length=128, blank=True, default="")
    agent_host = models.CharField(max_length=128, blank=True, default="")
    agent_image = models.CharField(max_length=255, blank=True, default="")
    agent_version = models.CharField(max_length=64, blank=True, default="")
    agent_last_seen_at = models.DateTimeField(blank=True, null=True)

    # Host-side updater supervisor (reported by the updater container).
    updater_version = models.CharField(max_length=64, blank=True, default="")
    updater_container = models.CharField(max_length=128, blank=True, default="")
    updater_last_seen_at = models.DateTimeField(blank=True, null=True)

    docker_host = models.ForeignKey(
        "DockerHost",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="nodes",
    )

    # Deploy token (used for agent auto-registration)
    deploy_token = models.CharField(max_length=64, blank=True, default="")   # N-106: no longer kept (see agent_token_hash)
    # N-106: hash of this node's agent key; the key itself is shown once when issued
    agent_token_hash = models.CharField(max_length=64, blank=True, default="")
    # N-106 3b-2: how the agent gets its jobs and the manual-control requests. "https": only the
    # hub's API with the node key (no broker access) — the only way for customer agents.
    TRANSPORT_REDIS, TRANSPORT_HTTPS = "redis", "https"
    TRANSPORT_CHOICES = [(TRANSPORT_REDIS, "Redis (interno)"), (TRANSPORT_HTTPS, "HTTPS")]
    transport = models.CharField(max_length=8, choices=TRANSPORT_CHOICES, default=TRANSPORT_REDIS)
    platform_managed = models.BooleanField(default=False)   # N-131: run by the platform for one customer's account

    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uq_node_org_name")]

    def __str__(self):
        return self.name

    def issue_agent_token(self) -> str:
        """A new key for this node's agent (the old one stops working). Returns it once."""
        from core.auth.tokens import hash_agent_token, new_agent_token

        token = new_agent_token()
        self.agent_token_hash = hash_agent_token(token)
        self.deploy_token = ""
        return token

    def agent_token_matches(self, token: str) -> bool:
        from core.auth.tokens import agent_token_matches

        return agent_token_matches(token, self.agent_token_hash)

    def save(self, *args, **kwargs):
        if self._state.adding and not self.agent_token_hash:
            self.new_agent_token = self.issue_agent_token()   # read once by the creation page
        super().save(*args, **kwargs)

    @property
    def proxy_display(self) -> str:
        """N-203: where the node goes out, never with the proxy's user and password (they stay out of every page)."""
        from urllib.parse import urlsplit

        if not self.proxy:
            return ""
        try:
            parts = urlsplit(self.proxy if "://" in self.proxy else f"http://{self.proxy}")
            return f"{parts.hostname}:{parts.port}" if parts.port else (parts.hostname or "")
        except ValueError:
            return "proxy"

    @property
    def is_online(self) -> bool:
        """Agent is online if last seen within 3 minutes."""
        if not self.agent_last_seen_at:
            return False
        from django.utils import timezone

        delta = timezone.now() - self.agent_last_seen_at
        return delta.total_seconds() < 180

    @property
    def updater_is_online(self) -> bool:
        """Updater is online if it polled the Hub within 2 minutes."""
        if not self.updater_last_seen_at:
            return False
        from django.utils import timezone

        return (timezone.now() - self.updater_last_seen_at).total_seconds() < 120

    @property
    def supervisor_is_online(self) -> bool:
        return bool(self.docker_host and self.docker_host.is_online)


class DockerHost(UUIDTimestampModel):
    capacity_enabled = models.BooleanField(default=False)
    """A Docker engine shared by one or more agent nodes."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    name = models.CharField(max_length=80)   # N-106: unique per organization (Meta)
    description = models.TextField(blank=True, default="")
    # N-106: who owns it. Stage 1 fills it with the default organization; nothing filters by it yet.
    organization = models.ForeignKey(
        "orgs.Organization", on_delete=models.PROTECT, null=True, blank=True,
        default=default_organization_id, related_name="docker_hosts",
    )
    enrollment_token = models.CharField(max_length=80, blank=True, default="")   # N-106: no longer kept (see the hash)
    # N-106: hash of the supervisor's key; the key itself is shown once when issued
    enrollment_token_hash = models.CharField(max_length=64, blank=True, default="")
    machine_id = models.CharField(max_length=128, blank=True, default="", unique=True, null=True)
    supervisor_version = models.CharField(max_length=64, blank=True, default="")
    supervisor_image = models.CharField(max_length=255, blank=True, default="")
    last_seen_at = models.DateTimeField(blank=True, null=True)
    active = models.BooleanField(default=True)
    # N-260: how many of the platform's agents it may host (empty: none, or the general limit on the configured one)
    platform_limit = models.PositiveIntegerField(null=True, blank=True)
    platform_drain = models.BooleanField(default=False)      # in maintenance: takes no new agent; the running ones stay

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uq_dockerhost_org_name")]

    def __str__(self):
        return self.name

    def issue_enrollment_token(self) -> str:
        """A new key for this machine's supervisor (the old one stops working). Returns it once."""
        from core.auth.tokens import hash_agent_token

        token = f"host_{secrets.token_hex(32)}"
        self.enrollment_token_hash = hash_agent_token(token)
        self.enrollment_token = ""
        return token

    def enrollment_token_matches(self, token: str) -> bool:
        from core.auth.tokens import agent_token_matches

        return agent_token_matches(token, self.enrollment_token_hash)

    def save(self, *args, **kwargs):
        if self._state.adding and not self.enrollment_token_hash:
            self.new_enrollment_token = self.issue_enrollment_token()   # read once by the next page
        if self.machine_id == "":
            self.machine_id = None
        super().save(*args, **kwargs)

    @property
    def is_online(self) -> bool:
        if not self.last_seen_at:
            return False
        from django.utils import timezone

        return (timezone.now() - self.last_seen_at).total_seconds() < 120


class PlatformHostSample(models.Model):
    objects = OrgScopedManager()
    host = models.ForeignKey(DockerHost, on_delete=models.CASCADE, related_name="capacity_samples")
    recorded_at = models.DateTimeField()
    memory_bytes = models.PositiveBigIntegerField()
    cpu_count = models.PositiveIntegerField()
    running_containers = models.PositiveIntegerField()
    ikahub = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["host", "recorded_at"], name="unique_platform_host_sample"),
        ]


class AgentUpdateRequest(UUIDTimestampModel):
    """One scoped request for a node updater to replace its agent container."""
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    STATUS_CHOICES = [
        ("queued", "Na fila"),
        ("running", "Atualizando"),
        ("succeeded", "Concluída"),
        ("failed", "Falhou"),
        ("cancelled", "Cancelada"),
    ]

    node = models.ForeignKey(Node, on_delete=models.CASCADE, related_name="update_requests")
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_update_requests",
    )
    target_version = models.CharField(max_length=64)
    target_image = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="queued", db_index=True)
    status_message = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.node} -> {self.target_version} ({self.status})"


class Account(UUIDTimestampModel):
    """
    Lobby account — the Gameforge login.

    Holds email + encrypted password + gf_token. Created manually by the
    user. Child GameAccount records are auto-discovered.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    node = models.ForeignKey(
        Node, on_delete=models.CASCADE, related_name="accounts"
    )
    # N-106: who owns it. Stage 1 fills it with the default organization; nothing filters by it yet.
    organization = models.ForeignKey(
        "orgs.Organization", on_delete=models.PROTECT, null=True, blank=True,
        default=default_organization_id, related_name="accounts",
    )
    label = models.CharField(
        max_length=64,
        help_text="User-friendly name for this lobby account",
    )
    email = models.CharField(max_length=255)
    password_enc = models.TextField(help_text="Fernet-encrypted password")
    gf_token_enc = models.TextField(
        blank=True,
        default="",
        help_text="Fernet-encrypted gf-token-production cookie",
    )
    notes = models.TextField(blank=True, default="")
    active = models.BooleanField(default=True)
    # N-129: 3 proxies of the platform's pool, lent to this account only (an add-on of the plan)
    platform_proxies = models.BooleanField(default=False)
    platform_proxies_ends_at = models.DateTimeField(null=True, blank=True)   # switched off: lasts until the paid period ends
    platform_proxies_billed = models.BooleanField(default=False)   # already in a paid monthly charge since switched on
    # N-131: the platform runs this account's agent (a node of its own on the platform's machine)
    platform_agent = models.BooleanField(default=False)
    platform_agent_ends_at = models.DateTimeField(null=True, blank=True)
    platform_agent_billed = models.BooleanField(default=False)
    platform_agent_payment_id = models.CharField(max_length=64, blank=True, default="")   # the prorated charge to switch it on
    platform_agent_payment_url = models.URLField(blank=True, default="")
    # N-409: what the lobby says about this account, read by the agent when it enters the lobby
    lobby_email = models.CharField(max_length=255, blank=True, default="")
    lobby_email_validated = models.BooleanField(default=False)
    lobby_user_id = models.CharField(max_length=64, blank=True, default="")
    lobby_read_at = models.DateTimeField(null=True, blank=True)
    platform_agent_node = models.ForeignKey("Node", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    previous_node = models.ForeignKey("Node", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["label"]

    def __str__(self):
        return f"{self.label} ({self.email})"

    def clean(self):
        super().clean()
        from .platform_agent import validate_account_node
        validate_account_node(self)

    def save(self, *args, **kwargs):
        from django.db import transaction
        from .platform_agent import validate_account_node
        with transaction.atomic():
            validate_account_node(self, lock=True)
            return super().save(*args, **kwargs)


class AccountClaim(UUIDTimestampModel):
    """N-409: a confirmation e-mail sent to a lobby's owner so the lobby changes registration; the link's token is
    kept only as a hash, works once and expires."""

    objects = OrgScopedManager()  # the link itself is looked up past the scope: its owner may be logged in elsewhere

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="claims")
    holder = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="+")
    token_hash = models.CharField(max_length=64, unique=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class GameAccount(UUIDTimestampModel):
    """
    Sub-account / character — a single Ikariam server within a lobby Account.

    Auto-created from discover_characters results.
    Jobs (check_status, etc.) run per GameAccount.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="game_accounts",
    )

    # Gameforge lobby data
    lobby_account_id = models.IntegerField(
        help_text="Gameforge lobby account ID (e.g. 108637)",
    )
    server_id = models.CharField(
        max_length=32,
        help_text="Server identifier (e.g. 's61-br')",
    )
    server_language = models.CharField(
        max_length=8,
        help_text="Language code (e.g. 'br')",
    )
    server_number = models.IntegerField(
        help_text="Server number (e.g. 61)",
    )
    name = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text="Player/character name (e.g. 'HAVIT')",
    )
    account_group = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text="Account group identifier (e.g. 'br_61')",
    )

    # State
    blocked = models.BooleanField(
        default=False,
        help_text="Blocked by Gameforge (from discover_characters)",
    )
    active = models.BooleanField(
        default=True,
        help_text="User can enable/disable individual game accounts",
    )
    # N-407: another active account already plays this lobby; its characters stay paused here
    in_use_elsewhere = models.BooleanField(default=False)

    # Imagem da conta (N-88): ver apps/accounts/avatars.py
    avatar = models.TextField(
        blank=True,
        default="",
        help_text="Imagem da conta: caminho de uma arte do jogo (static) ou data URI pequeno enviado pelo usuário.",
    )

    # World/server construction time modifier (set by game server, e.g. 10 for 10%)
    build_time_reduction = models.PositiveSmallIntegerField(
        default=0,
        help_text="World build time reduction percentage (e.g. 10 for 10%). Set per server.",
    )

    # Government type construction time reduction (e.g. 20 for Democracy -20%)
    government_time_reduction = models.PositiveSmallIntegerField(
        default=0,
        help_text="Government type build time reduction percentage (e.g. 20 for 20%). Set per character.",
    )

    # Chronos Forge level (reduces construction time)
    chronos_level = models.PositiveSmallIntegerField(
        default=0,
        help_text="Chronos Forge building level for this account.",
    )

    # Internal market participation
    open_for_market = models.BooleanField(
        default=False,
        help_text="Account participates in the internal market as a potential seller.",
    )
    market_min_stock = models.PositiveIntegerField(
        default=5000,
        help_text="Minimum stock per city the seller keeps before accepting to sell (units).",
    )
    market_min_gold = models.PositiveIntegerField(
        default=0,
        help_text="Minimum gold balance the buyer keeps before creating a buy order (0 = no limit).",
    )
    # the two reserves above may be a percentage: of each city's warehouse (stock) and of the gold the account has
    market_min_stock_pct = models.BooleanField(default=False)
    market_min_gold_pct = models.BooleanField(default=False)
    # N-350: the general market -- the construction plans of an open account buy what they lack from other players
    open_for_public_market = models.BooleanField(
        default=False,
        help_text="Construction plans buy missing resources from other players' offers (general market).",
    )
    public_market_max_price = models.PositiveIntegerField(
        default=0,
        help_text="Highest gold per unit paid in the general market (0 = the cheapest offer, any price).",
    )
    # N-356: when a general market purchase lacks free gold, sell what the account has too much of to the buy requests
    surplus_swap_enabled = models.BooleanField(
        default=False,
        help_text="Sell a resource above the warehouse percentage to the general market buy requests to pay for one it lacks.",
    )
    surplus_swap_pct = models.PositiveSmallIntegerField(
        default=80,
        help_text="A resource above this percentage of the city warehouse is surplus (it may be sold).",
    )
    surplus_swap_min_price = models.PositiveIntegerField(
        default=0,
        help_text="Lowest gold per unit accepted when selling the surplus (0 = what the best buy request pays).",
    )

    # N-361: random rest -- from time to time the sub-account stays offline (no login, its jobs wait) to look less constant
    rest_enabled = models.BooleanField(default=False)
    rest_every_min_hours = models.PositiveSmallIntegerField(default=24)
    rest_every_max_hours = models.PositiveSmallIntegerField(default=48)
    rest_length_min_hours = models.PositiveSmallIntegerField(default=4)
    rest_length_max_hours = models.PositiveSmallIntegerField(default=8)
    rest_next_at = models.DateTimeField(blank=True, null=True, help_text="When the next rest may begin.")
    rest_started_at = models.DateTimeField(blank=True, null=True)
    rest_until = models.DateTimeField(blank=True, null=True, help_text="While in the future, no login and the jobs wait.")
    rest_note = models.CharField(max_length=160, blank=True, default="", help_text="Why the last rest was put off.")
    rest_log = models.JSONField(default=list, blank=True, help_text="Last rests: start, end, who woke it.")

    # Cached session (persisted by agent after successful login)
    session_cookies_enc = models.TextField(
        blank=True,
        default="",
        help_text="Fernet-encrypted JSON of game session cookies",
    )
    session_updated_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text="When the cached session was last saved by the agent",
    )
    user_agent = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "User-Agent string used for this game account's session, picked once by the "
            "agent on first login and reused for every request after (a real browser "
            "never changes User-Agent mid-session — see N-38)."
        ),
    )

    # Login cooldown / anti-rate-limit state
    login_blocked_until = models.DateTimeField(
        blank=True,
        null=True,
        help_text="Temporary login cooldown after repeated loginLink 400 responses.",
    )
    login_block_backoff_hours = models.PositiveSmallIntegerField(
        default=0,
        help_text="Current consecutive loginLink 400 backoff in hours.",
    )
    login_block_reason = models.TextField(
        blank=True,
        default="",
        help_text="Last login-block reason reported by the agent.",
    )
    # N-337: when the current wait began and what kind of failure caused it (proxy, login400, conflict)
    login_blocked_at = models.DateTimeField(blank=True, null=True)
    login_block_kind = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        ordering = ["account", "server_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "lobby_account_id", "server_id"],
                name="uq_gameaccount_lobby_server",
            ),
        ]
        indexes = [
            models.Index(fields=["lobby_account_id"]),
            models.Index(fields=["server_id"]),
        ]

    def __str__(self):
        return f"{self.name or self.server_id} (lobby={self.lobby_account_id})"

    @property
    def node(self):
        """Convenience: the node is inherited from the parent Account."""
        return self.account.node

    @property
    def server(self) -> str:
        """Full server hostname for backward compat."""
        return f"{self.server_id}.ikariam.gameforge.com"

    def min_stock_for(self, warehouse_capacity) -> int:
        """What a city of this account keeps before selling: units, or a share of that city's warehouse."""
        value = int(self.market_min_stock or 0)
        if not self.market_min_stock_pct:
            return value
        capacity = int(warehouse_capacity or 0)
        if capacity <= 0:
            return 5000            # warehouse not read yet: the old default, never "sell everything"
        return capacity * min(100, value) // 100

    def min_gold_for(self, current_gold) -> int:
        """The gold this account keeps when buying: an amount, or a share of the gold it has."""
        value = int(self.market_min_gold or 0)
        if not self.market_min_gold_pct:
            return value
        return max(0, int(current_gold or 0)) * min(100, value) // 100

class AgentProvisionRequest(UUIDTimestampModel):
    """N-131: the platform's supervisor creates or removes the container of a platform agent.

    The node key in clear text exists only here, encrypted, until the supervisor takes it once.
    """

    ACTIONS = [("create", "Criar"), ("remove", "Remover")]
    STATUS = [("queued", "Na fila"), ("running", "Em andamento"), ("succeeded", "Concluído"), ("failed", "Falhou")]

    docker_host = models.ForeignKey(DockerHost, on_delete=models.CASCADE, related_name="provision_requests")
    node = models.ForeignKey(Node, on_delete=models.SET_NULL, null=True, blank=True, related_name="provision_requests")
    node_ref = models.UUIDField()                       # the node, even after it is gone (removal)
    action = models.CharField(max_length=8, choices=ACTIONS)
    status = models.CharField(max_length=10, choices=STATUS, default="queued", db_index=True)
    token_enc = models.TextField(blank=True, default="")
    message = models.TextField(blank=True, default="")
    choice = models.CharField(max_length=300, blank=True, default="")     # N-260: why this machine
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]


class PlatformReservation(UUIDTimestampModel):
    """N-226: the platform's agent and proxy held on a waiting node until its GameForge account is registered."""

    OUTCOMES = [("", "Valendo"), ("used", "Usada"), ("expired", "Venceu"), ("canceled", "Cancelada")]

    objects = OrgScopedManager()
    organization = models.ForeignKey("orgs.Organization", on_delete=models.CASCADE, related_name="platform_reservations")
    node = models.ForeignKey(Node, on_delete=models.CASCADE, related_name="platform_reservations")
    docker_host = models.ForeignKey(DockerHost, on_delete=models.SET_NULL, null=True, blank=True, related_name="platform_reservations")
    joins = models.ForeignKey(Node, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")   # N-301: no slot of its own
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    choice = models.CharField(max_length=300, blank=True, default="")
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=10, choices=OUTCOMES, blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
