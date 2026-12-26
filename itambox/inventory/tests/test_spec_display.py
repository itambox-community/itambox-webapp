"""Component specification display adapter: vocab mapping, free-form values, collapse split."""

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.utils import translation

from assets.spec_display import build_spec_panel as assets_build_spec_panel
from extras.models import (
    CustomField,
    CustomFieldChoice,
    CustomFieldChoiceSet,
    CustomFieldChoiceTranslation,
    CustomFieldset,
    CustomFieldsetField,
    CustomFieldsetTranslation,
    CustomFieldTranslation,
)
from extras.services.vocabulary_translations import VocabularyTranslator
from extras.spec_display import TEXT_DISPLAY_LIMIT
from extras.spec_display import build_spec_panel as extras_build_spec_panel
from inventory.spec_display import (
    COLLAPSE_THRESHOLD,
    TOOLTIP_DISPLAY_LIMIT,
    build_component_spec_panel,
    humanize_spec_key,
)

NAMESPACE = "itambox"


def make_fieldset(slug, label):
    return CustomFieldset.objects.create(
        namespace=NAMESPACE,
        slug=slug,
        label=label,
        management_kind=CustomFieldset.MANAGEMENT_CORE,
        lifecycle=CustomFieldset.LIFECYCLE_ACTIVE,
    )


def make_choice_set(slug, *choices):
    choice_set = CustomFieldChoiceSet.objects.create(
        namespace=NAMESPACE,
        slug=slug,
        label=slug,
        management_kind=CustomFieldChoiceSet.MANAGEMENT_CORE,
    )
    for position, (key, label) in enumerate(choices, start=1):
        CustomFieldChoice.objects.create(choice_set=choice_set, key=key, label=label, position=position)
    return choice_set


def make_core_field(name, *, label=None, field_type=CustomField.FIELD_TYPE_TEXT, **extra):
    fields = {
        "namespace": NAMESPACE,
        "label": label or name.replace("_", " ").title(),
        "field_type": field_type,
        "activation": CustomField.ACTIVATION_COMPOSED,
        "management_kind": CustomField.MANAGEMENT_CORE,
        "lifecycle": CustomField.LIFECYCLE_ACTIVE,
    }
    fields.update(extra)
    return CustomField.objects.create(name=name, **fields)


def attach(fieldset, field, position):
    return CustomFieldsetField.objects.create(fieldset=fieldset, custom_field=field, position=position)


class HumanizeSpecKeyTests(SimpleTestCase):
    def test_hardware_acronyms_and_title_case(self):
        self.assertEqual(humanize_spec_key("cuda_cores"), "CUDA Cores")
        self.assertEqual(humanize_spec_key("vram_gb"), "VRAM GB")
        self.assertEqual(humanize_spec_key("graphics_card_memory_type"), "Graphics Card Memory Type")
        self.assertEqual(humanize_spec_key("capacity_gb"), "Capacity GB")
        self.assertEqual(humanize_spec_key("m.2_slots"), "M.2 Slots")
        self.assertEqual(humanize_spec_key("pcie_lanes"), "PCIe Lanes")
        self.assertEqual(humanize_spec_key("ddr5_ecc"), "DDR5 ECC")
        self.assertEqual(humanize_spec_key("tdp-w"), "TDP W")

    def test_separators_empty_tokens_and_plain_tokens(self):
        self.assertEqual(humanize_spec_key("gpu__boost-clock"), "GPU Boost Clock")
        self.assertEqual(humanize_spec_key("  "), "  ")
        self.assertEqual(humanize_spec_key("interface"), "Interface")
        self.assertEqual(humanize_spec_key("AlreadyMixed"), "AlreadyMixed")
        self.assertEqual(humanize_spec_key("foo_XYZ"), "Foo XYZ")

    def test_assets_module_reexports_the_shared_builders(self):
        self.assertIs(assets_build_spec_panel, extras_build_spec_panel)


class ComponentSpecPanelFreeFormTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.deactivate)
        translation.activate("en")

    def test_empty_and_unexpected_inputs_are_tolerated(self):
        for value in ({}, None, "scalar", 5, [1, 2]):
            with self.subTest(value=value):
                panel = build_component_spec_panel(value)
                self.assertFalse(panel)
                self.assertEqual(panel.count, 0)
                self.assertEqual(panel.groups, ())
                self.assertEqual(panel.visible_groups, ())
                self.assertFalse(panel.has_collapsed)

    def test_free_values_render_typed_and_humanised(self):
        specs = {
            "cuda_cores": 16384,
            "gpu_boost_ghz": 2.5,
            "ecc": True,
            "nvlink": False,
            "ports": ["hdmi", 2],
            "weight_note": "x" * 200,
            "empty_text": "",
            "empty_list": [],
            "empty_none": None,
            "zero": 0,
        }
        panel = build_component_spec_panel(specs)
        self.assertEqual(len(panel.groups), 1)
        self.assertIsNone(panel.groups[0].label)
        entries = {entry.key: entry for entry in panel.groups[0].entries}

        self.assertEqual(
            [entry.label for entry in panel.groups[0].entries],
            ["CUDA Cores", "ECC", "GPU Boost GHz", "Nvlink", "Ports", "Weight Note", "Zero"],
        )
        self.assertEqual(entries["cuda_cores"].kind, "number")
        self.assertEqual(entries["cuda_cores"].text, "16,384")
        self.assertEqual(entries["cuda_cores"].label_title, "cuda_cores")
        self.assertEqual(entries["gpu_boost_ghz"].text, "2.5")
        self.assertEqual(entries["zero"].text, "0")
        self.assertIs(entries["ecc"].flag, True)
        self.assertIs(entries["nvlink"].flag, False)
        self.assertEqual(entries["ports"].kind, "chips")
        self.assertEqual([item.text for item in entries["ports"].items], ["hdmi", "2"])
        self.assertEqual(entries["ports"].raw, '["hdmi",2]')
        self.assertEqual(entries["weight_note"].kind, "text")
        self.assertEqual(entries["weight_note"].raw, "x" * 200)
        self.assertLess(len(entries["weight_note"].text), 130)
        for skipped in ("empty_text", "empty_list", "empty_none"):
            self.assertNotIn(skipped, entries)

    def test_long_values_are_bounded_in_text_chips_and_tooltips(self):
        long_text = "x" * 2000
        panel = build_component_spec_panel(
            {"note": long_text, "legacy": {"nested": [long_text]}, "ports": [long_text, "hdmi"]}
        )
        entries = {entry.key: entry for entry in panel.groups[-1].entries}
        self.assertEqual(len(entries["note"].text), TEXT_DISPLAY_LIMIT)
        self.assertEqual(len(entries["note"].raw), TOOLTIP_DISPLAY_LIMIT)
        self.assertEqual(len(entries["ports"].items[0].text), TEXT_DISPLAY_LIMIT)
        self.assertEqual(len(entries["ports"].raw), TOOLTIP_DISPLAY_LIMIT)
        nested_group = next(group for group in panel.groups if group.label == "Legacy")
        self.assertEqual(len(nested_group.entries[0].raw), TOOLTIP_DISPLAY_LIMIT)

    def test_german_locale_formats_numbers(self):
        panel = build_component_spec_panel({"cuda_cores": 16384, "gpu_boost_ghz": 2.5})
        with translation.override("de"):
            translated = build_component_spec_panel({"cuda_cores": 16384, "gpu_boost_ghz": 2.5})
        self.assertEqual({entry.key: entry.text for entry in panel.groups[0].entries}["cuda_cores"], "16,384")
        self.assertEqual({entry.key: entry.text for entry in translated.groups[0].entries}["cuda_cores"], "16.384")
        self.assertEqual({entry.key: entry.text for entry in translated.groups[0].entries}["gpu_boost_ghz"], "2,5")

    def test_nested_groups_deeper_json_and_additional_section(self):
        specs = {
            "power": {"tdp_w": 285, "rails": {"a": 1}},
            "memory": {"vram_gb": 48, "ecc": False},
            "flat_key": "x",
        }
        panel = build_component_spec_panel(specs)
        self.assertEqual([group.label for group in panel.groups], ["Memory", "Power", "Additional Specifications"])
        memory = {entry.key: entry for entry in panel.groups[0].entries}
        self.assertEqual([entry.label for entry in panel.groups[0].entries], ["ECC", "VRAM GB"])
        self.assertIs(memory["ecc"].flag, False)
        self.assertEqual(memory["vram_gb"].text, "48")
        power = {entry.key: entry for entry in panel.groups[1].entries}
        self.assertEqual(power["rails"].kind, "text")
        self.assertEqual(power["rails"].text, '{"a":1}')
        self.assertEqual([(entry.key, entry.text) for entry in panel.groups[2].entries], [("flat_key", "x")])

    def test_additional_without_prior_groups_has_no_heading(self):
        panel = build_component_spec_panel({"single": "value"})
        self.assertIsNone(panel.groups[0].label)

    def test_legacy_non_json_and_non_finite_values_render_defensively(self):
        panel = build_component_spec_panel(
            {
                "ratio": 1.5,
                "metric_inf": float("inf"),
                "legacy_set": {1, 2},
                "mixed_chips": [True, False, 3.5, "x", None, "", {"a": 1}],
            }
        )
        entries = {entry.key: entry for entry in panel.groups[0].entries}
        self.assertEqual((entries["ratio"].kind, entries["ratio"].text), ("number", "1.5"))
        self.assertEqual((entries["metric_inf"].kind, entries["metric_inf"].text), ("number", "inf"))
        self.assertEqual((entries["legacy_set"].kind, entries["legacy_set"].state), ("text", "invalid"))
        self.assertEqual([item.text for item in entries["mixed_chips"].items], ["Yes", "No", "3.5", "x", '{"a":1}'])
        self.assertEqual(entries["mixed_chips"].raw, '[true,false,3.5,"x",null,"",{"a":1}]')

    def test_nested_empty_groups_skipped_and_deeper_values_json_text(self):
        panel = build_component_spec_panel(
            {
                "empty_group": {"a": None, "b": ""},
                "group": {"deep_list": [1, 2], "nested": {"x": 1}, "ok": 1},
            }
        )
        self.assertEqual([group.label for group in panel.groups], ["Group"])
        entries = panel.groups[0].entries
        self.assertEqual([entry.label for entry in entries], ["Deep List", "Nested", "Ok"])
        self.assertEqual([entry.kind for entry in entries], ["text", "text", "number"])
        self.assertEqual(entries[0].text, "[1,2]")
        self.assertEqual(entries[1].text, '{"x":1}')
        self.assertEqual(entries[2].text, "1")


class ComponentSpecPanelCoreVocabularyTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.deactivate)
        translation.activate("en")
        self.physical = make_fieldset("test-product-physical", "Product and Physical")
        self.power = make_fieldset("test-power-battery", "Power and Battery")
        self.weight = make_core_field(
            "test_weight",
            label="Product weight",
            field_type=CustomField.FIELD_TYPE_DECIMAL,
            quantity_kind="mass",
            canonical_unit="kg",
            decimal_scale=3,
        )
        form_factor_choices = make_choice_set("test-form-factor", ("module", "Module"), ("tower", "Tower"))
        self.form_factor = make_core_field(
            "test_form_factor",
            label="Form factor",
            field_type=CustomField.FIELD_TYPE_SINGLE_SELECT,
            choice_set=form_factor_choices,
            max_values=1,
        )
        self.power_max = make_core_field(
            "test_power_consumption_max",
            label="Maximum rated power draw",
            field_type=CustomField.FIELD_TYPE_DECIMAL,
            quantity_kind="power",
            canonical_unit="W",
            decimal_scale=0,
        )
        attach(self.physical, self.weight, 10)
        attach(self.physical, self.form_factor, 20)
        attach(self.power, self.power_max, 10)

    def test_known_keys_group_typed_in_fieldset_and_position_order(self):
        panel = build_component_spec_panel(
            {
                "test_weight": "0.882",
                "test_form_factor": "module",
                "test_power_consumption_max": "285",
                "cuda_cores": 16384,
            }
        )
        self.assertEqual(
            [group.label for group in panel.groups],
            ["Product and Physical", "Power and Battery", "Additional Specifications"],
        )
        physical = panel.groups[0].entries
        self.assertEqual([entry.key for entry in physical], ["test_weight", "test_form_factor"])
        self.assertEqual(physical[0].text, "0.882")
        self.assertEqual(physical[0].unit, "kg")
        self.assertEqual((physical[1].kind, physical[1].text, physical[1].raw), ("choice", "Module", "module"))
        power = panel.groups[1].entries[0]
        self.assertEqual((power.text, power.unit), ("285", "W"))
        self.assertEqual(panel.groups[2].entries[0].label, "CUDA Cores")

    def test_core_membership_uses_first_active_core_fieldset(self):
        first = make_fieldset("test-compute-memory", "Compute and Memory")
        second = make_fieldset("test-virtual-compute", "Virtual Compute")
        memory_capacity = make_core_field(
            "test_memory_capacity",
            field_type=CustomField.FIELD_TYPE_DECIMAL,
            quantity_kind="digital_information",
            canonical_unit="GiB",
            decimal_scale=2,
        )
        attach(second, memory_capacity, 20)
        attach(first, memory_capacity, 30)
        panel = build_component_spec_panel({"test_memory_capacity": "32"})
        self.assertEqual([group.label for group in panel.groups], ["Compute and Memory"])

    def test_invalid_core_value_keeps_typed_slot_with_invalid_state(self):
        panel = build_component_spec_panel({"test_weight": "not-a-number"})
        entry = panel.groups[0].entries[0]
        self.assertEqual(entry.state, "invalid")
        self.assertEqual(entry.text, "not-a-number")

    def test_translations_apply_to_labels_units_choices_and_sections(self):
        CustomFieldsetTranslation.objects.create(fieldset=self.power, locale="de", label="Stromversorgung")
        CustomFieldTranslation.objects.create(
            custom_field=self.power_max, locale="de", label="Maximale Nennleistung", unit_label="W"
        )
        choice = self.form_factor.choice_set.choices.get(key="module")
        CustomFieldChoiceTranslation.objects.create(choice=choice, locale="de", label="Modul")
        with translation.override("de"):
            translator = VocabularyTranslator(active_locale="de")
            panel = build_component_spec_panel(
                {"test_weight": "0.882", "test_form_factor": "module", "test_power_consumption_max": "285"},
                translator=translator,
            )
            self.assertEqual([group.label for group in panel.groups], ["Product and Physical", "Stromversorgung"])
            self.assertEqual(panel.groups[0].entries[0].text, "0,882")
            self.assertEqual(panel.groups[0].entries[1].text, "Modul")
            power_entry = panel.groups[1].entries[0]
            self.assertEqual(power_entry.label, "Maximale Nennleistung")
            self.assertEqual(power_entry.text, "285")

    def test_only_ungrouped_core_fields_render_without_heading(self):
        make_core_field("orphan_only", label="Orphan Only")
        panel = build_component_spec_panel({"orphan_only": "x"})
        self.assertEqual(len(panel.groups), 1)
        self.assertIsNone(panel.groups[0].label)
        self.assertEqual(panel.groups[0].entries[0].label, "Orphan Only")

    def test_core_field_without_active_fieldset_uses_other_heading(self):
        orphan = make_core_field("orphan_spec", label="Orphan")
        field = make_core_field("deprecated_section_spec", label="Deprecated section")
        inactive = CustomFieldset.objects.create(
            namespace=NAMESPACE,
            slug="inactive-section",
            label="Inactive",
            management_kind=CustomFieldset.MANAGEMENT_CORE,
            lifecycle=CustomFieldset.LIFECYCLE_DEPRECATED,
        )
        attach(inactive, field, 10)
        panel = build_component_spec_panel({"test_weight": "1.5", "orphan_spec": "x", "deprecated_section_spec": "y"})
        self.assertEqual([group.label for group in panel.groups], ["Product and Physical", "Other"])
        self.assertEqual([entry.key for entry in panel.groups[1].entries], ["deprecated_section_spec", "orphan_spec"])
        self.assertTrue(orphan.pk)
        with translation.override("de"):
            german = build_component_spec_panel(
                {"test_weight": "1.5", "orphan_spec": "x", "deprecated_section_spec": "y"}
            )
        self.assertEqual([group.label for group in german.groups], ["Product and Physical", "Sonstige"])

    def test_section_headings_follow_active_language_after_import(self):
        with translation.override("de"):
            german = build_component_spec_panel({"test_weight": "1.5", "cuda_cores": 16})
        self.assertEqual(
            [group.label for group in german.groups], ["Product and Physical", "Zusätzliche Spezifikationen"]
        )
        with translation.override("en"):
            english = build_component_spec_panel({"test_weight": "1.5", "cuda_cores": 16})
        self.assertEqual(
            [group.label for group in english.groups], ["Product and Physical", "Additional Specifications"]
        )


class ComponentSpecPanelCollapseAndTemplateTests(TestCase):
    def setUp(self):
        self.addCleanup(translation.deactivate)
        translation.activate("en")

    def _many(self, count):
        return {f"attr_{index:02d}": index for index in range(count)}

    def test_threshold_has_no_collapse_and_one_more_collapses(self):
        exact = build_component_spec_panel(self._many(COLLAPSE_THRESHOLD))
        self.assertFalse(exact.has_collapsed)
        self.assertEqual(len(exact.visible_groups[0].entries), COLLAPSE_THRESHOLD)
        over = build_component_spec_panel(self._many(COLLAPSE_THRESHOLD + 1))
        self.assertTrue(over.has_collapsed)
        self.assertEqual(over.count, COLLAPSE_THRESHOLD + 1)
        self.assertEqual(len(over.visible_groups[0].entries), COLLAPSE_THRESHOLD)
        self.assertEqual(len(over.collapsed_groups[0].entries), 1)
        self.assertIsNone(over.collapsed_groups[0].label)

    def test_core_groups_come_first_and_split_continuation_has_no_duplicate_heading(self):
        fieldset = make_fieldset("test-product-physical", "Product and Physical")
        weight = make_core_field(
            "test_weight",
            label="Product weight",
            field_type=CustomField.FIELD_TYPE_DECIMAL,
            quantity_kind="mass",
            canonical_unit="kg",
            decimal_scale=3,
        )
        attach(fieldset, weight, 10)
        specs = {"test_weight": "1.5", **self._many(20)}
        panel = build_component_spec_panel(specs)
        self.assertEqual([group.label for group in panel.groups], ["Product and Physical", "Additional Specifications"])
        self.assertEqual(len(panel.visible_groups[0].entries), 1)
        self.assertEqual(len(panel.visible_groups[1].entries), 15)
        self.assertEqual(panel.collapsed_groups[0].label, None)
        self.assertEqual(len(panel.collapsed_groups[0].entries), 5)

    def test_collapse_split_across_multiple_nested_groups(self):
        specs = {f"group_{index}": {f"entry_{slot}": slot for slot in range(3)} for index in range(7)}
        panel = build_component_spec_panel(specs)
        self.assertEqual(panel.count, 21)
        self.assertTrue(panel.has_collapsed)
        self.assertEqual(
            [group.label for group in panel.visible_groups],
            ["Group 0", "Group 1", "Group 2", "Group 3", "Group 4", "Group 5"],
        )
        self.assertEqual(len(panel.visible_groups[-1].entries), 1)
        self.assertEqual([group.label for group in panel.collapsed_groups], [None, "Group 6"])
        self.assertEqual(sum(len(group.entries) for group in panel.visible_groups), 16)
        self.assertEqual(sum(len(group.entries) for group in panel.collapsed_groups), 5)
        html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
        self.assertIn("Show all 21 specifications", html)

    def test_template_renders_count_collapse_controls_and_accessibility(self):
        panel = build_component_spec_panel(self._many(20))
        html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
        self.assertNotIn("Technical Specifications", html)
        self.assertNotIn("<h4", html)
        self.assertIn("Show all 20 specifications", html)
        self.assertIn("Show fewer", html)
        self.assertIn('id="component-specs-more"', html)
        self.assertIn('class="collapse"', html)
        self.assertIn('data-bs-toggle="collapse"', html)
        self.assertIn('data-bs-target="#component-specs-more"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn('aria-controls="component-specs-more"', html)

    def test_template_has_no_collapse_control_up_to_threshold(self):
        panel = build_component_spec_panel(self._many(COLLAPSE_THRESHOLD))
        html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
        self.assertNotIn("<h4", html)
        self.assertNotIn("component-specs-more", html)
        self.assertNotIn("Show all", html)

    def test_template_empty_panel_renders_nothing(self):
        self.assertEqual(
            render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": None}).strip(), ""
        )
        empty = build_component_spec_panel({})
        self.assertEqual(
            render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": empty}).strip(), ""
        )

    def test_template_escapes_keys_values_and_title_attributes(self):
        specs = {
            "evil_key": "<script>alert(1)</script>",
            "label_key": "<b>bold</b>",
            "nested_<x>": {"inner": "<img src=x onerror=alert(1)>"},
        }
        panel = build_component_spec_panel(specs)
        html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("<img src=x onerror=alert(1)>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn('title="evil_key"', html)
        self.assertIn("Nested &lt;x&gt;", html)

    def test_template_uses_german_translations(self):
        fieldset = make_fieldset("test-product-physical", "Product and Physical")
        weight = make_core_field("test_weight", label="Product weight", field_type=CustomField.FIELD_TYPE_TEXT)
        attach(fieldset, weight, 10)
        with translation.override("de"):
            panel = build_component_spec_panel({"test_weight": "1.5", **self._many(16)})
            html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
            body = render_to_string("extras/includes/detail/_spec_panel_body.html", {"panel": panel.visible_panel})
        self.assertIn("Zusätzliche Spezifikationen", body)
        self.assertIn("Alle 17 Spezifikationen anzeigen", html)
        self.assertIn("Weniger anzeigen", html)

    def test_template_truncates_long_tooltips(self):
        long_value = "x" * 1000
        panel = build_component_spec_panel({"note": long_value, "ports": [long_value]})
        html = render_to_string("inventory/includes/detail/component_specs.html", {"spec_panel": panel})
        self.assertNotIn("x" * 301, html)
