"""
Django admin for the offline content manifest: read-only, for operators.
"""
from django.contrib import admin

from .models import OfflineArchive, OfflineCourse


class ReadOnlyAdmin(admin.ModelAdmin):
    """
    Browse the manifest; rows are written and removed by generation only, since a row is the only index of its
    archive in the storage and a version is what the mobile applications compare. The tables can hold millions of
    rows, so pages and searches stay on the indexes: no second, unfiltered count (the paginator still counts the
    rows a page is taken from), no filter that reads values from the table, and search by key prefix.
    """
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OfflineArchive)
class OfflineArchiveAdmin(ReadOnlyAdmin):
    """
    The manifest rows, one per block, each read with its course. The search is by usage key prefix, which the key's
    unique index serves, so a course's rows are found by ``block-v1:<org>+<course>+<run>``.
    """
    list_display = ("usage_key", "course", "block_type", "status", "size", "generated_at", "built_on")
    list_select_related = ("course",)
    list_filter = ("status",)
    search_fields = ("^usage_key",)


@admin.register(OfflineCourse)
class OfflineCourseAdmin(ReadOnlyAdmin):
    """
    The courses, one row each, with their versions.
    """
    list_display = ("course_key", "version")
    search_fields = ("^course_key",)
