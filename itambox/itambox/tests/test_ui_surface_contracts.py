"""UI surface regression contracts independent of the capability-maturity system.

These tests previously lived in the capability-surfaces module; they assert the
shared asset stamp, template-comment, and accessibility contracts that are
unrelated to the retired maturity registry.
"""

import os
import re
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings

from core.templatetags.utility_tags import asset_stamp

_APP_ROOT = Path(__file__).resolve().parents[2]


def _attribute(name: str, value: str) -> str:
    """Render one HTML attribute; concatenated so no f-string quotes a value."""
    return name + '="' + value + '"'


class TestAssetCacheBusting:
    """A redeploy of the same release must not leave browsers on the old assets."""

    _STAMP_TEMPLATE = "?v={{ settings.VERSION }}-{% asset_version '<path>' %}"

    @classmethod
    def _expected_stamp(cls, asset_path: str) -> str:
        return cls._STAMP_TEMPLATE.replace("<path>", asset_path)

    def test_the_shells_stamp_built_and_vendor_assets(self):
        base_markup = (_APP_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        public_markup = (_APP_ROOT / "templates" / "base_public.html").read_text(encoding="utf-8")
        graphiql_markup = (_APP_ROOT / "templates" / "graphql" / "graphiql.html").read_text(encoding="utf-8")
        receipt_markup = (
            _APP_ROOT / "compliance" / "templates" / "compliance" / "custody" / "receipt_success.html"
        ).read_text(encoding="utf-8")
        sign_error_markup = (
            _APP_ROOT / "compliance" / "templates" / "compliance" / "custody" / "sign_error.html"
        ).read_text(encoding="utf-8")

        for asset_path in ("dist/itambox.css", "dist/itambox.js", "dist/dashboard.js"):
            assert self._expected_stamp(asset_path) in base_markup, f"base.html does not stamp {asset_path}"

        # Heavy dashboard/scanner scripts load on demand rather than via blocking <script src> tags.
        assert "<script src=\"{% static 'dist/vendor/gridstack-all.js'" not in base_markup
        assert "<script src=\"{% static 'dist/vendor/html5-qrcode.min.js'" not in base_markup

        # Public shell keeps CSS stamped and omits the heavy app bundle (ECharts, etc.).
        assert self._expected_stamp("dist/itambox.css") in public_markup
        assert "dist/itambox.js" not in public_markup
        assert "javascript-catalog" not in public_markup

        # Unused Tabler stylesheets stay out of the authenticated shell.
        assert "tabler-flags.min.css" not in base_markup
        assert "tabler-payments.min.css" not in base_markup

        # Every vendor CSS/JS reference across these shells carries a build stamp.
        vendor_ref = re.compile(r"\{%\s*static\s+'(dist/vendor/[^']+)'\s*%\}")
        for name, markup in (
            ("base.html", base_markup),
            ("base_public.html", public_markup),
            ("graphiql.html", graphiql_markup),
            ("receipt_success.html", receipt_markup),
            ("sign_error.html", sign_error_markup),
        ):
            refs = vendor_ref.findall(markup)
            assert refs, f"{name} expected at least one vendor asset reference"
            for asset_path in refs:
                expected = f"{{% static {asset_path!r} %}}{self._expected_stamp(asset_path)}"
                assert expected in markup, f"{name} does not stamp {asset_path}"

    def test_the_stamp_follows_the_built_file_not_the_release(self, tmp_path):
        built = tmp_path / "itambox.css"
        built.write_text("body { color: red; }", encoding="utf-8")
        os.utime(built, (1_700_000_000, 1_700_000_000))

        assert asset_stamp("dist/itambox.css", finder=lambda _path: str(built)) == "1700000000"
        assert asset_stamp("dist/itambox.css", finder=lambda _path: None) == str(settings.VERSION)

    def test_utilities_stylesheet_has_no_dead_or_duplicate_rules_and_no_csp_hashes(self):
        legacy_path = _APP_ROOT / "static" / "src" / "styles" / "_inline-migration.scss"
        assert not legacy_path.exists(), "_inline-migration.scss should stay deleted"

        scss_path = _APP_ROOT / "static" / "src" / "styles" / "_utilities.scss"
        blocks = re.findall(r"\.([a-z0-9-]+)\s*\{([^}]*)\}", scss_path.read_text(encoding="utf-8"), re.S)
        assert blocks, "_utilities.scss should define utility classes"

        normalized: dict[str, list[str]] = {}
        for class_name, body in blocks:
            key = " ".join(line.strip() for line in body.strip().splitlines())
            normalized.setdefault(key, []).append(class_name)

        duplicates = {decl: names for decl, names in normalized.items() if len(names) > 1}
        assert duplicates == {}, f"Duplicate declarations in _utilities.scss: {duplicates}"

        haystack = "\n".join(
            path.read_text(encoding="utf-8", errors="ignore")
            for path in _APP_ROOT.rglob("*")
            if path.is_file()
            and path.suffix in {".html", ".py", ".ts", ".js", ".scss"}
            and path != scss_path
            and "node_modules" not in path.parts
            and not ("static" in path.parts and "dist" in path.parts)
        )
        unused = [name for name, _body in blocks if name not in haystack]
        assert unused == [], f"Unused classes in _utilities.scss: {unused}"
        assert not re.search(r"\bcsp-style-[0-9a-f]+\b", haystack), (
            "Legacy .csp-style-* hash classes must not be reintroduced"
        )


class TestTemplateCommentContracts:
    """Django's ``{# #}`` is single-line only; a wrapped one renders as page text."""

    def test_no_template_leaks_a_multi_line_hash_comment(self):
        offenders = []
        for template in sorted((_APP_ROOT / "templates").rglob("*.html")):
            for number, line in enumerate(template.read_text(encoding="utf-8").splitlines(), 1):
                if "{#" not in line or "#}" in line.split("{#", 1)[1]:
                    continue
                offenders.append(f"{template.relative_to(_APP_ROOT).as_posix()}:{number}")

        assert offenders == [], "multi-line {# #} comments render as page text: " + ", ".join(offenders)

    def test_the_theme_switch_ships_its_segmented_control_styles(self):
        menu = (_APP_ROOT / "templates" / "global_includes" / "_user_menu.html").read_text(encoding="utf-8")
        styles = "".join(
            path.read_text(encoding="utf-8")
            for path in sorted((_APP_ROOT / "static" / "src" / "styles").glob("*.scss"))
        )

        assert 'class="theme-switch"' in menu
        assert ".theme-switch {" in styles
        assert ".theme-switch-input:checked + label {" in styles

    def test_both_tab_bars_scroll_on_one_row(self):
        """Detail tabs and card-header tabs share the horizontal scroll affordance."""

        styles = "".join(
            path.read_text(encoding="utf-8")
            for path in sorted((_APP_ROOT / "static" / "src" / "styles").glob("*.scss"))
        )
        script = (_APP_ROOT / "static" / "src" / "object-detail.ts").read_text(encoding="utf-8")
        normalised = " ".join(styles.split())

        assert ".page-header-tabs, .card-header-tabs {" in normalised, (
            "both tab bars have to share the nowrap + overflow rule"
        )
        assert "flex-wrap: nowrap !important" in normalised
        assert "'.page-header-tabs, .card-header-tabs'" in script, "the scroll affordance has to wire both bars"


class TestAccessibilityTemplateContracts:
    def test_theme_switch_is_a_labelled_radio_group_in_the_user_menu(self):
        menu = (_APP_ROOT / "templates" / "global_includes" / "_user_menu.html").read_text(encoding="utf-8")

        assert 'role="radiogroup"' in menu
        assert "<legend" in menu, "the group needs an accessible name"
        assert menu.count('class="theme-switch-input"') == 3
        assert menu.count('name="theme-preference-{{ menu_scope }}"') == 3, (
            "the three segments share one name per render; a bare shared name would fold both shells "
            "into a single radio group and uncheck the hidden one"
        )
        theme_js = (_APP_ROOT / "static" / "src" / "theme.ts").read_text(encoding="utf-8")
        assert 'input[name^="theme-preference"]' in theme_js, (
            "the control sync has to match the scoped group names by prefix"
        )
        for name in ("Auto", "Dark", "Light"):
            expected = '<span class="visually-hidden">{%% translate "%s" %%}</span>' % name
            assert expected in menu, (
                "the segments are icon-only: a visible option name widens its third of the track "
                "and the sliding thumb then misses the active segment"
            )
        for value in ("auto", "dark", "light"):
            assert _attribute("value", value) in menu
            assert _attribute("for", f"theme-preference-{{{{ menu_scope }}}}-{value}") in menu, (
                "every segment needs a label"
            )
        # The menu renders in both shells, so each one has to scope the ids.
        for shell_name, scope in (("global_includes/_topbar.html", "topbar"), ("layout.html", "mobile")):
            shell = (_APP_ROOT / "templates" / shell_name).read_text(encoding="utf-8")
            marker = '_user_menu.html" with menu_scope="' + scope + '"'
            assert marker in shell, f"{shell_name} must scope the menu ids"

    def test_no_shell_renders_a_theme_toggle_button(self):
        topbar = (_APP_ROOT / "templates" / "global_includes" / "_topbar.html").read_text(encoding="utf-8")
        layout = (_APP_ROOT / "templates" / "layout.html").read_text(encoding="utf-8")

        for name, markup in (("_topbar.html", topbar), ("layout.html", layout)):
            assert "color-mode-toggle" not in markup, f"{name} still renders a theme toggle"

        # The workspace switcher is the single tenant entry point on mobile now.
        # Match either quote style: the template formatter normalises tag
        # attribute quotes, and that is not a behavioural contract.
        assert any(f"variant={quote}compact{quote}" in layout for quote in "\"'")
        assert "mobile-tenant-switcher" not in layout, "the drawer switcher must be gone"
        assert any(f"variant={quote}full{quote}" in topbar for quote in "\"'")

    def test_page_shell_has_language_and_landmark_contracts(self):
        base = (_APP_ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        public = (_APP_ROOT / "templates" / "base_public.html").read_text(encoding="utf-8")
        breadcrumbs = (_APP_ROOT / "templates" / "global_includes" / "_breadcrumbs.html").read_text(encoding="utf-8")

        for html in (base, public):
            assert "{% get_current_language as LANGUAGE_CODE %}" in html
            assert '<html lang="{{ LANGUAGE_CODE }}"' in html
        assert '<nav class="d-flex justify-content-between' in breadcrumbs
        assert "aria-label=\"{% translate 'Breadcrumb' %}\"" in breadcrumbs

    def test_dashboard_scroll_regions_are_named_and_keyboard_reachable(self):
        html = (_APP_ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")

        assert '<h1 class="visually-hidden">{% translate "Dashboard" %}' in html
        assert '<h2 class="card-title">' in html
        assert 'class="card-body overflow-auto"' in html
        assert 'tabindex="0"' in html
        assert 'aria-label="{{ entry.config.title }}"' in html

    def test_quick_search_has_a_stable_focus_target_and_name(self):
        html = (_APP_ROOT / "templates" / "htmx" / "quick_search.html").read_text(encoding="utf-8")

        assert 'id="quick-search-input"' in html
        assert "aria-label=\"{% translate 'Search' %}\"" in html

    def test_table_selectors_and_action_menus_are_named_native_controls(self):
        from assets.models import Manufacturer
        from assets.tables import AssetTable
        from core.tables.columns import ActionsColumn, ToggleColumn

        record = Manufacturer(pk=1, name="Accessibility Probe", slug="accessibility-probe")
        actions = str(ActionsColumn().render(record, table=None))

        assert '<button class="btn btn-sm btn-action dropdown-toggle' in actions
        assert 'aria-label="Toggle Dropdown"' in actions
        assert '<a class="btn btn-sm btn-action dropdown-toggle' not in actions
        assert str(ToggleColumn().attrs["input"]["aria-label"]) == "Select row"

        asset_table = AssetTable([])
        asset_table.request = SimpleNamespace(user=SimpleNamespace(has_perm=lambda *_args: True))
        asset_record = SimpleNamespace(pk=1, active_assignment=None, deleted_at=None)
        asset_actions = str(asset_table.render_actions(asset_record))

        assert '<button class="btn btn-sm btn-soft-success check-action' in asset_actions
        assert '<button class="btn btn-sm btn-action dropdown-toggle' in asset_actions
        assert 'aria-label="More actions"' in asset_actions
        assert '<a class="btn btn-sm btn-action dropdown-toggle' not in asset_actions

        edit_only_table = AssetTable([])
        edit_only_table.request = SimpleNamespace(
            user=SimpleNamespace(
                has_perm=lambda permission, _record: permission != "assets.delete_asset",
            )
        )
        edit_only_actions = str(edit_only_table.render_actions(asset_record))
        assert '<button class="btn btn-sm btn-action dropdown-toggle' in edit_only_actions
        assert 'title="Edit"' in edit_only_actions
        assert "Change log" in edit_only_actions
        assert 'title="Delete"' not in edit_only_actions

    def test_shared_toast_and_modal_errors_are_announced(self):
        toast = (_APP_ROOT / "templates" / "global_includes" / "_toast.html").read_text(encoding="utf-8")
        modal = (_APP_ROOT / "templates" / "generic" / "includes" / "add_stock_modal.html").read_text(encoding="utf-8")
        for html in (toast, modal):
            assert 'role="alert"' in html
            assert 'aria-live="assertive"' in html
            assert 'aria-atomic="true"' in html
