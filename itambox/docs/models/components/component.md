# Hardware Components

A **Component** represents a physical, modular hardware sub-assembly tracked inside your inventory catalog that is allocated directly to a parent serialized system rather than checked out to users (e.g. `Crucial 16GB DDR4 RAM`, `Samsung 990 Pro 1TB NVMe SSD`, `Intel Xeon Silver 4314 CPU`).

## Attributes

| Field | Description | Type | Required |
| --- | --- | --- | --- |
| **Allow Overallocate** | Allow checkout count to exceed stock capacity | Boolean | Yes |
| **Category** | The asset category. Must have `applies_to__component` enabled. | Foreign Key | Yes |
| **Ean** | Barcode (EAN / UPC / GTIN) — scannable to open this item. | String | No |
| **Manufacturer** | Hardware developer (e.g. `Crucial`). | Foreign Key | Yes |
| **Min Qty** | Alert threshold quantity | Integer | No |
| **Name** | Unique model name of the component (e.g. `16GB DDR4 SODIMM`). | String | Yes |
| **Notes** | The notes of the component (catalog). | Text | No |
| **Part Number** | SKU or manufacturer part number | String | No |
| **Slug** | URL-safe name representation. | Slug | Yes |
| **Specs** | JSON object storing manufacturer and catalogue technical properties (for example `capacity_gb`, `speed`, `weight`, `cuda_cores`). | JSON | No |
| **Supplier** | The supplier of the component (catalog). | Foreign Key | No |
| **Tenant** | The tenant of the component (catalog). | Foreign Key | No |

## Specifications

`Component.specs` is the canonical store for manufacturer and catalogue specifications: seed data, REST imports and plugin synchronisation all write their technical attributes here. Organisation-specific custom fields stay in `Component.custom_field_data` and remain editable through the component form; `specs` is intentionally not a free-form form field.

The component detail view renders `specs` as a **Technical Specifications** panel below the component details:

- Keys that match the shared core specification vocabulary are shown with the same translated label, canonical unit, choice label, badge and fieldset section as Asset Type specifications.
- Free-form keys (for example plugin attributes such as `cuda_cores` or `graphics_card_memory_type`) are humanised into readable labels without an unknown-field warning. The original key remains available as the label tooltip.
- Booleans render as badges, numbers as locale-formatted values, lists as chips and long text is truncated; list chips and tooltips are bounded so large values cannot bloat the detail page.
- One level of nested objects (for example `{"Memory": {"vram_gb": 48}}`) renders as its own section. Empty values are skipped and unexpected deeper structures render safely as compact JSON text.
- More than 16 entries are progressively disclosed: the first 16 stay visible and the rest expand through an accessible collapse control.

### Structure rules

Writes through the model (`Component.clean()`) and the REST API (`ComponentSerializer.validate_specs()`) validate the object shape:

| Rule | Limit |
| --- | --- |
| Root value | JSON object; `null` is normalised to `{}` |
| Keys | Non-empty strings, at most 128 characters (at most 200 keys across all object levels) |
| Nesting | At most 2 container levels (the root object plus one nested object or list) |
| Lists | At most 200 items in total |
| Text values | At most 4096 characters each |
| Values | Finite JSON values only (no `NaN`, `Infinity` or non-JSON types) |

Valid existing `Component.specs` objects are preserved as stored. A lightweight data migration resets legacy non-object values (for example a bare scalar or list) to `{}` so the structured renderer always has an object root. Legacy objects that exceed the write limits remain readable and editable as long as `specs` is unchanged; any write to `specs` must satisfy the rules above.

### API exposure

- REST `ComponentSerializer` exposes `specs` as before and validates the structure above, returning HTTP 400 field errors for invalid payloads. Accepting `null` and normalising it to `{}` is additive for 1.x clients.
- GraphQL `ComponentNode.specs` exposes the stored JSON object as `JSON!`. The field is additive and uses the existing `inventory.view_component` permission and tenant scoping of the `component` and `components` roots.

## Stock & Allocation Lifecycle
Components reside in local stock repositories before being physically installed into parent servers or workstations. Installing components registers an allocation, deducting quantities from the warehouse stock automatically.
