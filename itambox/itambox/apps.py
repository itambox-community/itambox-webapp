from django.apps import AppConfig
from django.conf import settings

from itambox.capabilities import (
    ALWAYS_ON,
    CONTRACT_VERSION,
    SOURCE_ALWAYS,
    STABLE,
    Capability,
    registry,
)
from itambox.registry import registry as model_registry


class ITAMBoxConfig(AppConfig):
    name = "itambox"
    verbose_name = "ITAMbox System Framework"

    def ready(self):
        self._register_capabilities()
        if not getattr(settings, "PLUGINS_ACTIVE", ()):
            # No plugin will compose, so nothing may register later either.
            model_registry._freeze_plugins()

    def _register_capabilities(self):
        registry.register_all(self._capabilities())

    def _capabilities(self):
        return (
            Capability(
                key="platform.plugins",
                title="Plugin System",
                owning_area="area:plugins",
                maturity=STABLE,
                security_critical=False,
                activation=ALWAYS_ON,
                activation_probe=None,
                activation_source=SOURCE_ALWAYS,
                owns=("itambox.plugins",),
                docs_url="plugins/api_reference.md",
                limitations=(),
                contract_version=CONTRACT_VERSION,
            ),
        )
