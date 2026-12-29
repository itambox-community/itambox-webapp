from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "users"

    def ready(self):
        # inline imports: app-registry: users.search and users.signals import user models and register receivers
        import users.search  # noqa
        import users.signals  # noqa

        # inline imports: app-registry: register the user-owned workspace resolver after models load.
        from core.tenant_scope import register_tenant_scope_provider
        from users.services import resolve_default_workspace

        register_tenant_scope_provider(resolve_default_workspace=resolve_default_workspace)
