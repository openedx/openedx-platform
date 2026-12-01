"""
The offline content manifest. Private to the application: other code reads it through ``api.py``.

One :class:`OfflineCourse` row per course holds the version of the course's offline content, and one
:class:`OfflineArchive` row per leaf block of a published course records whether the block has an offline
archive, where it is and what it contains. In the design (ADR-003, decision 5) the mobile API reads these rows and
generation compares against them; storage is never listed to answer a request. Every key column compares with
case, as the modulestore does: keys that differ only in case are different keys. The models hold no logic: every
read and write of them is in ``manifest.py``.
"""
from django.db import models
from model_utils.models import TimeStampedModel
from opaque_keys.edx.django.models import CourseKeyField, UsageKeyField


class OfflineCourse(models.Model):
    """
    A course's entry in the manifest, which its archive rows reference. ``version`` is an opaque string that moves
    whenever an archive of the course changes or goes away, so the mobile applications can tell from one value
    whether to look again. A course has its row from the first generation pass that finds it on, since passes lock
    this row to run one at a time; the version moves only when an archive changes.

    .. no_pii:
    """
    course_key = CourseKeyField(max_length=255, unique=True, case_sensitive=True)
    version = models.CharField(max_length=32)

    def __str__(self) -> str:
        return str(self.course_key)


class OfflineArchive(TimeStampedModel):
    """
    The manifest row of one block.

    ``status`` says where the block stands: ``unsupported`` blocks cannot have an archive (``detail`` says why
    when the reason is specific to the block; it is empty when the block type has no ``content_view``);
    ``pending`` blocks support offline content and have no archive yet; ``generated`` rows point at an archive
    in storage; ``failed`` rows keep the last generation error in ``detail``. Only ``generated`` rows are served.
    ``built_on`` and ``built_with_inherited_settings`` say which publish of the block and which settings an archive
    was built from, or the renderer declined, so that generation can tell when the block must be rendered again.

    .. no_pii:
    """

    class Status(models.TextChoices):
        """
        Where a block stands in the offline content lifecycle.
        """
        PENDING = "pending", "Pending"
        GENERATED = "generated", "Generated"
        UNSUPPORTED = "unsupported", "Unsupported"
        FAILED = "failed", "Failed"

    # A row and its archive go only through the application, which deletes the file too, never by cascade. The
    # (course, status) index serves the foreign key, so the key has no index of its own.
    course = models.ForeignKey(OfflineCourse, on_delete=models.PROTECT, db_index=False)
    usage_key = UsageKeyField(max_length=255, unique=True, case_sensitive=True)
    block_type = models.CharField(max_length=64, help_text="The block type, for reporting.")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    detail = models.TextField(
        blank=True, default="",
        help_text="Why the block is unsupported or failed; empty when the block type has no content_view.",
    )
    path = models.CharField(
        max_length=512, blank=True, default="", help_text="Name of the archive in the offline content storage."
    )
    content_hash = models.CharField(
        max_length=64, blank=True, default="",
        help_text="Hash of the rendered content and the collected assets the archive was built from.",
    )
    size = models.PositiveBigIntegerField(default=0, help_text="Archive size in bytes.")
    generated_at = models.DateTimeField(null=True, blank=True)
    built_on = models.DateTimeField(
        null=True, blank=True,
        help_text=(
            "Publish time of the block version the archive was built from (or the renderer declined); empty while "
            "the row is pending and for block types without content_view."
        ),
    )
    built_with_inherited_settings = models.CharField(
        max_length=64, blank=True, default="",
        help_text=(
            "Hash of the settings the archive was built (or declined) with: every inheritable field's value as the "
            "block sees it, the course's language and custom CSS and JavaScript lists (Advanced Settings), and "
            "whether the block's subsection is timed or proctored."
        ),
    )
    skipped_assets = models.JSONField(
        default=list, blank=True, help_text="Assets left out of the archive, with the reason."
    )

    class Meta:
        indexes = [
            models.Index(fields=["course", "status"], name="offline_archive_course_status"),
            models.Index(fields=["status", "block_type"], name="offline_archive_status_type"),
        ]

    def __str__(self) -> str:
        return f"{self.usage_key} [{self.status}]"
