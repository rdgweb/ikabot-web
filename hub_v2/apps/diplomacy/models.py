"""
Models: DiplomacyMessage — inbox mensagens capturadas pelo agente.
"""

import json

from django.conf import settings
from django.db import models

from apps.orgs.scope import OrgScopedManager

from core.mixins.models import UUIDTimestampModel


class IPSharingSnapshot(UUIDTimestampModel):
    """The current options screen, independent from historical inbox messages."""
    objects = OrgScopedManager()
    game_account = models.OneToOneField("accounts.GameAccount", on_delete=models.CASCADE,
                                      related_name="ip_sharing_snapshot")
    peers = models.JSONField(default=list)
    checked_at = models.DateTimeField()
    exit_ip = models.GenericIPAddressField(null=True, blank=True)
    proxy_fingerprint = models.CharField(max_length=64, blank=True, default="")
    source_node_id = models.UUIDField()


class IPSharingPairResult(UUIDTimestampModel):
    """N-334: how the last close attempt of a pair ended, kept apart from the job (jobs get deleted)."""
    objects = OrgScopedManager()
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE,
                                     related_name="ip_sharing_results")
    peer = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="+")
    ok = models.BooleanField(default=False)
    message = models.CharField(max_length=255, blank=True, default="")
    finished_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["game_account", "peer"], name="ip_sharing_pair_result_once")]


class DiplomacyMessage(UUIDTimestampModel):
    """
    Mensagem de diplomacia capturada pelo runner DiplomacyCheckRunner.

    Salva todas as mensagens do inbox (tratados, respostas, IP sharing, etc.)
    para consulta na Central de Mensagens do hub.
    """
    objects = OrgScopedManager()  # N-106: only the organization of whoever is logged in

    STATUS_CHOICES = [
        ("new", "Nova"),
        ("notified", "Notificada"),
        ("read", "Lida"),
        ("replied", "Respondida"),
        ("action_taken", "Ação tomada"),
    ]

    game_account = models.ForeignKey(
        "accounts.GameAccount",
        on_delete=models.CASCADE,
        related_name="diplomacy_messages",
    )

    # Identificador da mensagem no jogo (inteiro como string, ex: "342412")
    game_msg_id = models.CharField(max_length=32)

    sender = models.CharField(max_length=255, blank=True, default="")
    subject = models.CharField(max_length=255, blank=True, default="")
    body = models.TextField(blank=True, default="")

    # String de data como vem do jogo (ex: "15/04/26 18:32")
    game_date = models.CharField(max_length=64, blank=True, default="")

    # Parâmetros para envio de resposta
    receiver_id = models.CharField(max_length=32, blank=True, default="")
    reply_to_game_id = models.CharField(max_length=32, blank=True, default="")

    # Lista JSON de ações disponíveis: [{"msg_type": 79, "receiver_id": "100303"}, ...]
    # Vazio = mensagem comum (só permite resposta de texto)
    actions_json = models.TextField(default="[]")

    status = models.CharField(
        max_length=32,
        choices=STATUS_CHOICES,
        default="new",
        db_index=True,
    )

    # N-412: what the message is for (see inbox.kind_of), when the game says it was sent, whether the game still has it
    MESSAGE, CIRCULAR, REQUEST, NOTICE = "message", "circular", "request", "notice"
    KINDS = [(MESSAGE, "Mensagem"), (CIRCULAR, "Circular da aliança"), (REQUEST, "Pedido"), (NOTICE, "Aviso")]
    kind = models.CharField(max_length=10, choices=KINDS, default=MESSAGE, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    in_inbox = models.BooleanField(default=True)
    archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["game_account", "game_msg_id"],
                name="uq_diplomacymessage_account_msgid",
            )
        ]
        verbose_name = "Mensagem de Diplomacia"
        verbose_name_plural = "Mensagens de Diplomacia"

    def __str__(self):
        return f"[{self.get_status_display()}] {self.sender}: {self.subject}"

    @property
    def actions(self) -> list:
        """Retorna a lista de ações disponíveis (aceitar/recusar tratado, etc.)."""
        try:
            return json.loads(self.actions_json) or []
        except Exception:
            return []

    @property
    def has_actions(self) -> bool:
        return bool(self.actions)


class DiplomacyReply(UUIDTimestampModel):
    """N-412: a text we sent to a player. The game's inbox only shows what arrives, so the hub keeps its own side."""
    QUEUED, SENT, FAILED, UNKNOWN = "queued", "sent", "failed", "unknown"
    STATES = [(QUEUED, "Na fila"), (SENT, "Enviada"), (FAILED, "Não enviada"), (UNKNOWN, "Sem confirmação")]

    objects = OrgScopedManager()
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="diplomacy_replies")
    player_id = models.CharField(max_length=32)
    player_name = models.CharField(max_length=255, blank=True, default="")
    content = models.TextField()
    job_id = models.UUIDField(null=True, blank=True)
    state = models.CharField(max_length=8, choices=STATES, default=QUEUED)
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["created_at"]


class FriendsSnapshot(UUIDTimestampModel):
    """N-412: the friend list of a character as the game showed it in the last reading."""
    objects = OrgScopedManager()
    game_account = models.OneToOneField("accounts.GameAccount", on_delete=models.CASCADE, related_name="friends_snapshot")
    friends = models.JSONField(default=list)      # [{id, name, ally, position, state, last_click, vacation, inactive, banned}]
    read_at = models.DateTimeField()


class ExitIPRecord(UUIDTimestampModel):
    """N-297: an address a game account left through to reach the game, and for how long.

    One row per stretch of use: the same account back on the same address after a long pause starts a new row,
    so the history tells when, not only whether."""
    AUTOMATION, MANUAL, IP_SHARING = "automation", "manual", "ip_sharing"
    ORIGIN_CHOICES = [(AUTOMATION, "Automação"), (MANUAL, "Controle manual"), (IP_SHARING, "IP compartilhado")]

    objects = OrgScopedManager()
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="exit_ip_records")
    account = models.ForeignKey("accounts.Account", on_delete=models.CASCADE, related_name="exit_ip_records")
    node = models.ForeignKey("accounts.Node", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    ip = models.GenericIPAddressField(db_index=True)
    proxy_label = models.CharField(max_length=24, blank=True, default="")   # "P232"; "" = no proxy of the list
    origin = models.CharField(max_length=16, choices=ORIGIN_CHOICES, default=AUTOMATION)
    first_seen = models.DateTimeField(db_index=True)
    last_seen = models.DateTimeField(db_index=True)
    uses = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["-last_seen"]
        indexes = [models.Index(fields=["game_account", "ip", "origin", "-last_seen"], name="diplo_exitip_ga_ip_idx")]


class ExitIPCrossing(UUIDTimestampModel):
    """N-297: two game accounts of different lobby accounts that left through the same address."""
    objects = OrgScopedManager()
    ip = models.GenericIPAddressField()
    game_account_a = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="+")
    game_account_b = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE, related_name="+")
    first_at = models.DateTimeField()           # the earliest use of the address by either account
    last_at = models.DateTimeField()            # the latest
    simultaneous = models.BooleanField(default=False)          # both on it at the same time at some point
    together_from = models.DateTimeField(null=True, blank=True)   # the first moment both were on it
    together_to = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_at"]
        constraints = [models.UniqueConstraint(fields=["ip", "game_account_a", "game_account_b"], name="diplo_exitip_crossing_uniq")]


class PlayerInteraction(UUIDTimestampModel):
    """N-377: one of our characters dealing with another player (spies inside, fleet or army on the way, trade).

    The game refuses ("acordo de partilha de IP") when another character of the same IP sharing group has a
    movement open with the same player: not a fixed time, it ends when the first one's movements end (game
    administration, forum 2022 / BR tutorial 2023). A row stays open until the agent closes it (spies
    recalled, fleet back, goods delivered); "until" is the ceiling in case nobody closes it.
    """
    SPY, ATTACK, PILLAGE, PIRACY, TRADE, TRANSPORT, OTHER, REFUSED = (
        "spy", "attack", "pillage", "piracy", "trade", "transport", "other", "refused")
    KINDS = [(SPY, "Espionagem"), (ATTACK, "Ataque"), (PILLAGE, "Saque"), (PIRACY, "Pirataria"),
             (TRADE, "Comércio"), (TRANSPORT, "Transporte"), (OTHER, "Outra"), (REFUSED, "Recusada pelo jogo")]

    objects = OrgScopedManager()
    game_account = models.ForeignKey("accounts.GameAccount", on_delete=models.CASCADE,
                                     related_name="player_interactions")
    server_id = models.CharField(max_length=32)
    target_player_id = models.CharField(max_length=32)
    target_name = models.CharField(max_length=128, blank=True, default="")
    kind = models.CharField(max_length=16, choices=KINDS, default=OTHER)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)   # movements over: the group is free again
    until = models.DateTimeField()                           # ceiling when nobody closes it
    job_id = models.UUIDField(null=True, blank=True)
    message = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["server_id", "target_player_id", "ended_at"], name="interaction_open_idx")]
        ordering = ["-started_at"]
