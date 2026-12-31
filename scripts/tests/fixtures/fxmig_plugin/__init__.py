from packaging.version import parse

from itambox.plugins import PluginConfig
from itambox.release import VERSION

_major, _minor = parse(VERSION).release[:2]


class FxMigPluginConfig(PluginConfig):
    name = "fxmig_plugin"
    verbose_name = "Fixture migration plugin"
    description = "Maintained fixture plugin with its own database migration."
    version = "1.0.0"
    itambox_range = f">={_major}.{_minor},<{_major}.{_minor + 1}"


config = FxMigPluginConfig
