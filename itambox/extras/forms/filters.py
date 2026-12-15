from core.forms import FilterForm


class ObjectChangeFilterForm(FilterForm):
    from core.filters import ObjectChangeFilterSet

    filterset_class = ObjectChangeFilterSet


class JournalEntryFilterForm(FilterForm):
    from extras.filters import JournalEntryFilterSet

    filterset_class = JournalEntryFilterSet
