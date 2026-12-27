from functools import cache

from django.utils.translation import gettext_lazy as _

from core.managers import Scope
from core.tenant_scope import accessible_tenant_ids, tenant_model
from itambox.capabilities import registry
from itambox.registry import registry as model_registry

from . import Menu, MenuGroup, MenuItem, MenuItemButton, get_model_buttons, get_model_item


def _msp_layer_active(user):
    """Whether any managing (``is_provider``) tenant exists (cached per-request on the
    user object). ``_base_manager``: this is cross-tenant machinery — the tenant-scoped
    default manager would silently return nothing outside a matching tenant context."""
    cached = getattr(user, "_msp_layer_active_cache", None)
    if cached is None:
        Tenant = tenant_model()
        cached = Tenant._base_manager.filter(
            is_provider=True,
            deleted_at__isnull=True,
        ).exists()
        user._msp_layer_active_cache = cached
    return cached


def _user_provider_tenants(user):
    """The user's accessible managing (``is_provider``) tenants."""
    Tenant = tenant_model()
    ids = accessible_tenant_ids(user)
    if not ids:
        return []
    return list(
        Tenant._base_manager.filter(
            pk__in=ids,
            is_provider=True,
            deleted_at__isnull=True,
        )
    )


def _can_admin_provider(user):
    """Show MSP-admin nav only when a managing tenant exists AND the user can administer
    one: superuser, or holds ``organization.add_membership`` / ``organization.change_tenant``
    on one of their ``is_provider`` tenants."""
    if not getattr(user, "is_authenticated", False):
        return False
    if not _msp_layer_active(user):
        return False
    if user.is_superuser:
        return True
    return any(
        user.has_perm("organization.add_membership", obj=tenant)
        or user.has_perm("organization.change_tenant", obj=tenant)
        for tenant in _user_provider_tenants(user)
    )


def _holds_in_any_accessible_tenant(user, permission):
    """Whether ``user`` holds ``permission`` in at least one accessible tenant."""
    Tenant = tenant_model()
    ids = accessible_tenant_ids(user)
    if not ids:
        return False
    # _base_manager: cross-tenant machinery must not ride the tenant-scoped manager.
    return any(
        user.has_perm(permission, obj=tenant)
        for tenant in Tenant._base_manager.filter(pk__in=ids, deleted_at__isnull=True)
    )


def _bulk_scan_gate(permission):
    """Menu gate for one scanner-driven bulk action.

    MUST stay in lock-step with ``_BaseBulkScanView.has_permission`` and the
    ``bulk_scan_capabilities`` template flags: a concrete tenant scope asks that
    tenant, the aggregate ("all accessible tenants") scope asks whether *any*
    accessible tenant grants the permission because it has no tenant anchor to
    ask, and the tenant-group scope falls back to the ambient objectless check,
    which aggregates over the group exactly like the scan views.
    """

    def allowed(user):
        if not getattr(user, "is_authenticated", False):
            return False
        scope = Scope.current()
        if scope.kind == Scope.DENIED:
            return False
        if scope.kind == Scope.TENANT:
            return user.has_perm(permission, obj=scope.tenant)
        if scope.kind == Scope.ALL_ACCESSIBLE:
            return _holds_in_any_accessible_tenant(user, permission)
        # GROUP and SYSTEM: the ambient check aggregates over the group, and a
        # superuser answers True regardless of the object.
        return user.has_perm(permission)

    return allowed


def can_manage_user_groups(user):
    """Menu gate for UserGroup admin: superuser, OR ``users.add_usergroup`` /
    ``users.change_usergroup`` held in ANY of the user's tenants.

    MUST stay in lock-step with the backend gate on the UserGroup views
    (``users/views.py`` ``GlobalGroupAdminMixin`` / ``can_manage_user_groups``) —
    same logic, so the nav never shows an entry the view would reject (or hides
    one it would allow)."""
    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    Tenant = tenant_model()
    ids = accessible_tenant_ids(user)
    if not ids:
        return False
    # _base_manager: cross-tenant machinery must not ride the tenant-scoped manager.
    return any(
        user.has_perm("users.add_usergroup", obj=tenant) or user.has_perm("users.change_usergroup", obj=tenant)
        for tenant in Tenant._base_manager.filter(pk__in=ids, deleted_at__isnull=True)
    )


def _report_designer_active(_user):
    """Keep designer navigation in lock-step with its route capability gate."""
    return registry.is_active("reporting.designer")


def _reporting_scheduled_active(_user):
    """Keep scheduled-report navigation in lock-step with its route capability gate."""
    return registry.is_active("reporting.scheduled")


ORG_MENU = Menu(
    label=_("Organization"),
    icon_class="mdi mdi-domain",
    groups=(
        MenuGroup(
            label=_("Sites & Locations"),
            items=(
                get_model_item("organization", "site", _("Sites")),
                get_model_item("organization", "region", _("Regions")),
                get_model_item("organization", "sitegroup", _("Site Groups")),
                get_model_item("organization", "location", _("Locations")),
            ),
        ),
        MenuGroup(
            label=_("Tenancy"),
            items=(
                get_model_item("organization", "tenant", _("Tenants")),
                get_model_item("organization", "tenantgroup", _("Tenant Groups")),
                get_model_item("organization", "assetholder", _("Asset Holders")),
                get_model_item("organization", "tenantresourcegrant", _("Resource Grants"), actions=()),
            ),
        ),
        MenuGroup(
            label=_("Contacts"),
            items=(
                get_model_item("organization", "contact", _("Contacts")),
                get_model_item("organization", "contactrole", _("Contact Roles")),
            ),
        ),
    ),
)


ASSETS_MENU = Menu(
    label=_("Assets"),
    icon_class="mdi mdi-server",
    groups=(
        MenuGroup(
            label=_("Hardware"),
            items=(get_model_item("assets", "asset", _("Assets")),),
        ),
        MenuGroup(
            label=_("Bulk Actions"),
            items=(
                # The scan views accept these wherever the target-tenant field
                # can offer a tenant the actor holds the permission in, so the
                # gate follows the ambient scope instead of a plain objectless
                # permission check (#923).
                MenuItem(
                    link="assets:asset_bulk_checkout_scan",
                    link_text=_("Bulk Check-out"),
                    permissions=(),
                    condition=_bulk_scan_gate("assets.change_asset"),
                    buttons=(),
                ),
                MenuItem(
                    link="assets:asset_bulk_checkin_scan",
                    link_text=_("Bulk Check-in"),
                    permissions=(),
                    condition=_bulk_scan_gate("assets.change_asset"),
                    buttons=(),
                ),
                MenuItem(
                    link="assets:asset_bulk_dispose_scan",
                    link_text=_("Bulk Disposal"),
                    permissions=(),
                    condition=_bulk_scan_gate("assets.add_assetdisposal"),
                    buttons=(),
                ),
            ),
        ),
        MenuGroup(
            label=_("Catalog"),
            items=(
                get_model_item("assets", "assettype", _("Asset Types")),
                get_model_item("assets", "manufacturer", _("Manufacturers")),
                get_model_item("assets", "category", _("Categories")),
            ),
        ),
        MenuGroup(
            label=_("Classification"),
            items=(
                get_model_item("assets", "assetrole", _("Asset Roles")),
                get_model_item("assets", "statuslabel", _("Status Labels")),
            ),
        ),
        MenuGroup(
            label=_("Lifecycle"),
            items=(
                get_model_item("assets", "warranty", _("Warranties")),
                get_model_item("assets", "assetmaintenance", _("Maintenances")),
                get_model_item("assets", "assetreservation", _("Reservations")),
                get_model_item("assets", "assetdisposal", _("Disposals")),
            ),
        ),
    ),
)

INVENTORY_MENU = Menu(
    label=_("Inventory & Stock"),
    icon_class="mdi mdi-package-variant-closed",
    groups=(
        MenuGroup(
            label=_("Stock"),
            items=(
                MenuItem(
                    link="inventory:component_list",
                    link_text=_("Components"),
                    permissions=["inventory.view_component"],
                    buttons=(
                        MenuItemButton(
                            link="inventory:component_create",
                            title=_("Add Component"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["inventory.add_component"],
                        ),
                        *get_model_buttons(
                            "inventory", "component", actions=("import",), import_title=_("Import Components")
                        ),
                    ),
                ),
                MenuItem(
                    link="inventory:accessory_list",
                    link_text=_("Accessories"),
                    permissions=["inventory.view_accessory"],
                    buttons=(
                        MenuItemButton(
                            link="inventory:accessory_create",
                            title=_("Add Accessory"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["inventory.add_accessory"],
                        ),
                        *get_model_buttons(
                            "inventory", "accessory", actions=("import",), import_title=_("Import Accessories")
                        ),
                    ),
                ),
                MenuItem(
                    link="inventory:consumable_list",
                    link_text=_("Consumables"),
                    permissions=["inventory.view_consumable"],
                    buttons=(
                        MenuItemButton(
                            link="inventory:consumable_create",
                            title=_("Add Consumable"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["inventory.add_consumable"],
                        ),
                        *get_model_buttons(
                            "inventory", "consumable", actions=("import",), import_title=_("Import Consumables")
                        ),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Bundles"),
            items=(get_model_item("inventory", "kit", _("Kits")),),
        ),
    ),
)

SOFTWARE_MENU = Menu(
    label=_("Software & Licensing"),
    icon_class="mdi mdi-file-certificate",
    groups=(
        MenuGroup(
            label=_("Licensing"),
            items=(
                get_model_item("software", "software", _("Software")),
                get_model_item("licenses", "license", _("Licenses")),
            ),
        ),
        MenuGroup(
            label=_("SaaS"),
            items=(get_model_item("subscriptions", "subscription", _("Subscriptions")),),
        ),
    ),
)

OPERATIONS_MENU = Menu(
    label=_("Operations"),
    icon_class="mdi mdi-clipboard-text-clock",
    groups=(
        MenuGroup(
            label=_("Procurement"),
            items=(
                MenuItem(
                    link="procurement:purchaseorder_list",
                    link_text=_("Purchase Orders"),
                    permissions=["procurement.view_purchaseorder"],
                    buttons=(
                        MenuItemButton(
                            link="procurement:purchaseorder_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["procurement.add_purchaseorder"],
                        ),
                        *get_model_buttons("procurement", "purchaseorder", actions=("import",)),
                    ),
                ),
                MenuItem(
                    link="assets:request_list",
                    link_text=_("Requests"),
                    permissions=["assets.view_assetrequest"],
                    buttons=(
                        MenuItemButton(
                            link="assets:request_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["assets.add_assetrequest"],
                        ),
                        *get_model_buttons("assets", "assetrequest", actions=("import",)),
                    ),
                ),
                get_model_item("assets", "supplier", _("Suppliers")),
                get_model_item("procurement", "contract", _("Contracts")),
            ),
        ),
        MenuGroup(
            label=_("Finance"),
            items=(
                get_model_item("assets", "depreciation", _("Depreciation")),
                get_model_item("organization", "costcenter", _("Cost Centers")),
            ),
        ),
        MenuGroup(
            label=_("Compliance"),
            items=(
                MenuItem(
                    link="compliance:auditsession_list",
                    link_text=_("Audit Sessions"),
                    permissions=["compliance.view_auditsession"],
                    buttons=(
                        MenuItemButton(
                            link="compliance:auditsession_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["compliance.add_auditsession"],
                        ),
                        *get_model_buttons("compliance", "auditsession", actions=("import",)),
                    ),
                ),
                get_model_item("compliance", "custodytemplate", _("Custody Templates")),
                get_model_item("compliance", "signatureproviderconfig", _("Signature Provider Configs")),
                # Explicit MenuItem, not get_model_item: custody receipts have
                # no create route (receipts are system-generated), and the
                # helper's full CRUD link family would emit a NoReverseMatch
                # for custodyreceipt_create on every page render.
                MenuItem(
                    link="compliance:custodyreceipt_list",
                    link_text=_("Custody Receipts"),
                    permissions=["compliance.view_custodyreceipt"],
                    buttons=(),
                ),
            ),
        ),
    ),
)

MONITORING_MENU = Menu(
    label=_("Monitoring & Reporting"),
    icon_class="mdi mdi-bell-alert-outline",
    groups=(
        MenuGroup(
            label=_("Alerting"),
            items=(
                MenuItem(
                    link="extras:alertlog_list",
                    link_text=_("Alerts Center"),
                    permissions=["extras.view_alertlog"],
                    buttons=(),
                ),
                MenuItem(
                    link="extras:alertrule_list",
                    link_text=_("Alert Rules"),
                    permissions=["extras.view_alertrule"],
                    buttons=(
                        MenuItemButton(
                            link="extras:alertrule_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_alertrule"],
                        ),
                    ),
                ),
                MenuItem(
                    link="extras:notificationchannel_list",
                    link_text=_("Notification Channels"),
                    permissions=["extras.view_notificationchannel"],
                    buttons=(
                        MenuItemButton(
                            link="extras:notificationchannel_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_notificationchannel"],
                        ),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Reporting"),
            items=(
                MenuItem(
                    link="extras:scheduledreport_list",
                    link_text=_("Scheduled Reports"),
                    permissions=["extras.view_scheduledreport"],
                    condition=_reporting_scheduled_active,
                    buttons=(
                        MenuItemButton(
                            link="extras:scheduledreport_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_scheduledreport"],
                        ),
                    ),
                ),
                MenuItem(
                    link="extras:reporttemplate_list",
                    link_text=_("Report Templates"),
                    permissions=["extras.view_reporttemplate"],
                    condition=_report_designer_active,
                    buttons=(
                        MenuItemButton(
                            link="extras:reporttemplate_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_reporttemplate"],
                        ),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Activity"),
            items=(
                MenuItem(
                    link="objectchange_list",
                    link_text=_("Changelog"),
                    permissions=["core.view_objectchange"],
                    buttons=(),
                ),
                MenuItem(
                    link="journalentry_list",
                    link_text=_("Journal Entries"),
                    permissions=["extras.view_journalentry"],
                    buttons=(),
                ),
                MenuItem(
                    link="job_list",
                    link_text=_("Background Jobs"),
                    permissions=["core.view_job"],
                    buttons=(),
                ),
            ),
        ),
    ),
)

EXTRAS_MENU = Menu(
    label=_("Customization"),
    icon_class="mdi mdi-tune",
    groups=(
        MenuGroup(
            label=_("Data Model"),
            items=(
                get_model_item("extras", "customfield", _("Custom Fields")),
                get_model_item("extras", "customfieldset", _("Custom Fieldsets")),
                get_model_item("extras", "savedfilter", _("Saved Filters")),
            ),
        ),
        MenuGroup(
            label=_("Tagging"),
            items=(
                get_model_item("extras", "tag", _("Tags")),
                MenuItem(
                    link="assets:assettagsequence_list",
                    link_text=_("Asset Tag Sequences"),
                    permissions=["assets.view_assettagsequence"],
                    buttons=(
                        MenuItemButton(
                            link="assets:assettagsequence_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["assets.add_assettagsequence"],
                        ),
                        *get_model_buttons("assets", "assettagsequence", actions=("import",)),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Templates"),
            items=(
                MenuItem(
                    link="extras:exporttemplate_list",
                    link_text=_("Export Templates"),
                    permissions=["extras.view_exporttemplate"],
                    buttons=(
                        MenuItemButton(
                            link="extras:exporttemplate_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_exporttemplate"],
                        ),
                    ),
                ),
                MenuItem(
                    link="extras:labeltemplate_list",
                    link_text=_("Label Templates"),
                    permissions=["extras.view_labeltemplate"],
                    buttons=(
                        MenuItemButton(
                            link="extras:labeltemplate_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_labeltemplate"],
                        ),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Automation"),
            items=(
                MenuItem(
                    link="extras:webhookendpoint_list",
                    link_text=_("Webhook Endpoints"),
                    permissions=["extras.view_webhookendpoint"],
                    buttons=(
                        MenuItemButton(
                            link="extras:webhookendpoint_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_webhookendpoint"],
                        ),
                    ),
                ),
                MenuItem(
                    link="extras:eventrule_list",
                    link_text=_("Event Rules"),
                    permissions=["extras.view_eventrule"],
                    buttons=(
                        MenuItemButton(
                            link="extras:eventrule_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["extras.add_eventrule"],
                        ),
                    ),
                ),
            ),
        ),
    ),
)


def _is_superuser(user):
    """Nav gate for install-wide configuration: platform superusers only.

    ``staff_only`` checks ``is_staff`` which is broader than the superuser
    boundary the install-wide integration configuration requires.
    """
    return bool(getattr(user, "is_authenticated", False) and user.is_superuser)


ADMIN_MENU = Menu(
    label=_("Admin"),
    icon_class="mdi mdi-shield-account",
    groups=(
        MenuGroup(
            label=_("Access Control"),
            items=(
                MenuItem(
                    link="users:user_list",
                    link_text=_("Users"),
                    permissions=["users.view_user"],
                    buttons=(
                        MenuItemButton(
                            link="users:user_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["users.add_user"],
                        ),
                    ),
                ),
                MenuItem(
                    link="organization:role_list",
                    link_text=_("Roles"),
                    permissions=["organization.view_role"],
                    buttons=(
                        MenuItemButton(
                            link="organization:role_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["organization.add_role"],
                        ),
                    ),
                ),
                MenuItem(
                    link="organization:membership_list",
                    link_text=_("Memberships"),
                    permissions=["organization.view_membership"],
                    buttons=(
                        MenuItemButton(
                            link="organization:membership_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=["organization.add_membership"],
                        ),
                    ),
                ),
                MenuItem(
                    link="users:usergroup_list",
                    link_text=_("User Groups"),
                    permissions=(),
                    condition=can_manage_user_groups,
                    buttons=(
                        MenuItemButton(
                            link="users:usergroup_create",
                            title=_("Add"),
                            icon_class="mdi mdi-plus-thick",
                            permissions=(),
                        ),
                    ),
                ),
            ),
        ),
        MenuGroup(
            label=_("Provider (MSP)"),
            items=(
                MenuItem(
                    link="organization:technician_quick_add",
                    link_text=_("Add Technician"),
                    permissions=(),
                    condition=_can_admin_provider,
                    buttons=(),
                ),
            ),
        ),
        MenuGroup(
            label=_("Authentication & Integrations"),
            items=(
                MenuItem(
                    link="organization:integration_overview",
                    link_text=_("Tenant Integrations & SSO"),
                    permissions=["core.view_tenantintegrationconfig"],
                    buttons=(),
                ),
                MenuItem(
                    link="integration_auto_approval",
                    link_text=_("Requisition Auto-Approval"),
                    permissions=(),
                    condition=_is_superuser,
                    buttons=(),
                ),
            ),
        ),
        MenuGroup(
            label=_("System"),
            items=(
                MenuItem(
                    link="admin:index",
                    link_text=_("Admin Panel"),
                    permissions=(),
                    staff_only=True,
                    buttons=(),
                ),
            ),
        ),
    ),
)


@cache
def get_menus():
    menus = [
        ORG_MENU,
        ASSETS_MENU,
        INVENTORY_MENU,
        SOFTWARE_MENU,
        OPERATIONS_MENU,
        MONITORING_MENU,
        EXTRAS_MENU,
        ADMIN_MENU,
    ]

    # Dynamically append registered PluginNavigationMenu classes
    for menu_cls in model_registry.get_plugin_menus():
        if isinstance(menu_cls, type):
            menu_instance = menu_cls()
        else:
            menu_instance = menu_cls

        groups = []
        for group in getattr(menu_instance, "groups", []):
            items = []
            for item in getattr(group, "items", []):
                if isinstance(item, type):
                    item_inst = item()
                else:
                    item_inst = item

                buttons = []
                for btn in getattr(item_inst, "buttons", []):
                    if isinstance(btn, type):
                        btn_inst = btn()
                    else:
                        btn_inst = btn
                    buttons.append(
                        MenuItemButton(
                            link=getattr(btn_inst, "link", None),
                            title=getattr(btn_inst, "title", None),
                            icon_class=getattr(btn_inst, "icon_class", None),
                            permissions=getattr(btn_inst, "permissions", ()),
                            color=getattr(btn_inst, "color", None),
                        )
                    )

                items.append(
                    MenuItem(
                        link=getattr(item_inst, "link", None),
                        link_text=getattr(item_inst, "link_text", None),
                        permissions=getattr(item_inst, "permissions", ()),
                        auth_required=getattr(item_inst, "auth_required", False),
                        staff_only=getattr(item_inst, "staff_only", False),
                        buttons=buttons,
                    )
                )
            groups.append(MenuGroup(label=getattr(group, "label", ""), items=items))

        menus.append(
            Menu(
                label=getattr(menu_instance, "label", ""),
                icon_class=getattr(menu_instance, "icon_class", "mdi mdi-puzzle"),
                groups=groups,
            )
        )

    # Dynamically append registered PluginNavigationItem classes
    standalone_items = []
    for item_cls in model_registry.get_plugin_menu_items():
        if isinstance(item_cls, type):
            item_inst = item_cls()
        else:
            item_inst = item_cls

        buttons = []
        for btn in getattr(item_inst, "buttons", []):
            if isinstance(btn, type):
                btn_inst = btn()
            else:
                btn_inst = btn
            buttons.append(
                MenuItemButton(
                    link=getattr(btn_inst, "link", None),
                    title=getattr(btn_inst, "title", None),
                    icon_class=getattr(btn_inst, "icon_class", None),
                    permissions=getattr(btn_inst, "permissions", ()),
                    color=getattr(btn_inst, "color", None),
                )
            )

        standalone_items.append(
            MenuItem(
                link=getattr(item_inst, "link", None),
                link_text=getattr(item_inst, "link_text", None),
                permissions=getattr(item_inst, "permissions", ()),
                auth_required=getattr(item_inst, "auth_required", False),
                staff_only=getattr(item_inst, "staff_only", False),
                buttons=buttons,
            )
        )

    if standalone_items:
        plugins_menu = None
        for m in menus:
            if m.label == "Plugins":
                plugins_menu = m
                break
        if not plugins_menu:
            plugins_menu = Menu(
                label=_("Plugins"), icon_class="mdi mdi-puzzle", groups=[MenuGroup(label=_("Plugin List"), items=[])]
            )
            menus.append(plugins_menu)

        plugins_menu.groups[0].items = list(plugins_menu.groups[0].items) + standalone_items

    return menus
