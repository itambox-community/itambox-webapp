from django.apps import AppConfig
from django.conf import settings

from itambox.registry import registry as model_registry


class ITAMBoxConfig(AppConfig):
    name = "itambox"
    verbose_name = "ITAMbox System Framework"

    def ready(self):
        if not getattr(settings, "PLUGINS_ACTIVE", ()):
            # No plugin will compose, so nothing may register later either.
            model_registry._freeze_plugins()
