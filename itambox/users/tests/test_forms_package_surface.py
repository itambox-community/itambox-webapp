"""Import surface of the ``users.forms`` package (#1204).

``users/forms.py`` was split into a package; every public name must stay
importable from ``users.forms`` and resolve to the class defined in its
submodule, so ``users.views`` and other callers keep working unchanged.
"""

import importlib

from django.test import SimpleTestCase

SURFACE = {
    "users.forms.account": ("TableConfigForm", "TokenForm", "UserPreferencesForm", "UserProfileForm"),
    "users.forms.user_management": ("UserBulkEditForm", "UserFilterForm", "UserForm"),
    "users.forms.groups": (
        "GROUP_MANAGED_FORMSET_PREFIX",
        "BaseGroupManagedRoleGrantFormSet",
        "GroupManagedRoleGrantForm",
        "GroupManagedRoleGrantFormSet",
        "UserGroupAssignUsersForm",
        "UserGroupFilterForm",
        "UserGroupForm",
    ),
}


class UsersFormsPackageSurfaceTests(SimpleTestCase):
    def test_names_reexported_with_identity(self):
        package = importlib.import_module("users.forms")
        for module_name, names in SURFACE.items():
            module = importlib.import_module(module_name)
            for name in names:
                with self.subTest(name=name):
                    self.assertIs(getattr(package, name), getattr(module, name))

    def test_all_matches_surface(self):
        package = importlib.import_module("users.forms")
        expected = {name for names in SURFACE.values() for name in names}
        self.assertEqual(set(package.__all__), expected)

    def test_view_import_list_resolves(self):
        views = importlib.import_module("users.views")
        self.assertIs(views.UserGroupForm, importlib.import_module("users.forms").UserGroupForm)
