from django.apps import AppConfig


class OrgsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.orgs"
    verbose_name = "Organizações"

    def ready(self):
        from django.db.models.signals import post_save

        from apps.notifications.admin import organization_created

        from . import signals  # noqa: F401

        post_save.connect(organization_created, sender="orgs.Organization", dispatch_uid="admin.organization_created")
