from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.accounts"
    verbose_name = "Contas & Nós"

    def ready(self):
        import apps.accounts.signals  # noqa: F401
        from django.db.models.signals import pre_delete

        from .platform_reserve import on_reservation_deleted

        pre_delete.connect(on_reservation_deleted, sender="accounts.PlatformReservation", dispatch_uid="n226_reservation_deleted")
