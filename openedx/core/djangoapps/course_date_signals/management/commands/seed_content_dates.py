"""
Django management command to backfill edx-when's ContentDate table with the due dates of
graded subsections, read from the published version of each course.
"""

import logging
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from edx_when.api import get_locations_with_due_dates, update_or_create_assignments_due_dates
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey

from openedx.core.djangoapps.content.course_overviews.models import CourseOverview
from openedx.core.djangoapps.course_date_signals.utils import get_subsection_assignments
from xmodule.modulestore import ModuleStoreEnum  # pylint: disable=wrong-import-order
from xmodule.modulestore.django import modulestore  # pylint: disable=wrong-import-order

log = logging.getLogger(__name__)


class Command(BaseCommand):
    """
    Backfill ContentDate with the assignment due dates of already published courses.

    Does for existing courses what ``update_assignment_dates_for_course`` does on publish:
    rows that already exist get their assignment metadata filled in and their due date synced
    with the published course, missing rows are created. Learners' own date overrides are not
    touched, and the command can be safely run again. Self-paced courses are skipped because
    their due dates are relative to each learner's schedule.

    Example usage:
        # Dry run for all courses
        python manage.py lms seed_content_dates --dry-run

        # Seed specific course
        python manage.py lms seed_content_dates --course-id "course-v1:Org+Course+Run"

        # Seed all courses for specific org
        python manage.py lms seed_content_dates --org "MITx"
    """

    help = "Backfill the ContentDate table with assignment due dates from published courses"

    def add_arguments(self, parser):
        """
        Define CLI arguments for course/org scope, dry-run, and batching.
        """
        parser.add_argument(
            "--course-id",
            type=str,
            help='Specific course ID to process (e.g., "course-v1:MITx+6.00x+2023_Fall")',
        )
        parser.add_argument("--org", type=str, help="Organization to filter courses by")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be processed without making changes",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=100,
            help="Number of assignments to write in each transaction (default: 100)",
        )

    def handle(self, *args, **options):
        """
        Process the selected courses, print a summary, and fail if anything was not written.
        """
        dry_run = options["dry_run"]
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be a positive integer")

        course_keys = self._get_course_keys(options)

        if dry_run:
            self.stdout.write(
                self.style.WARNING("DRY RUN MODE: No changes will be made to the database")
            )

        store = modulestore()
        totals = Counter()
        for course_key in course_keys:
            self.stdout.write(f"Processing course: {course_key}")
            try:
                totals += self._process_course(store, course_key, dry_run, batch_size)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                log.exception("Error processing course %s", course_key)
                self.stderr.write(self.style.ERROR(f"  Error processing course {course_key}: {exc}"))
                totals["courses_failed"] += 1

        self._write_summary(totals, dry_run)

        if totals["courses_failed"] or totals["failed"]:
            raise CommandError(
                f"Backfill incomplete: {totals['courses_failed']} courses could not be processed, "
                f"{totals['failed']} assignments could not be written. See the log for details."
            )

    def _get_course_keys(self, options) -> list[CourseKey]:
        """
        Get list of course keys to process based on command options.
        """
        if options["course_id"]:
            try:
                course_key = CourseKey.from_string(options["course_id"])
            except InvalidKeyError as exc:
                raise CommandError(f"Invalid course ID format: {options['course_id']}") from exc
            if not CourseOverview.objects.filter(id=course_key).exists():
                raise CommandError(f"Course not found: {options['course_id']}")
            return [course_key]

        queryset = CourseOverview.objects.all()
        if options["org"]:
            queryset = queryset.filter(org=options["org"])

        course_keys = list(queryset.values_list("id", flat=True))
        if not course_keys:
            filter_msg = f" for org '{options['org']}'" if options["org"] else ""
            raise CommandError(f"No courses found{filter_msg}")
        return course_keys

    def _process_course(self, store, course_key: CourseKey, dry_run: bool, batch_size: int) -> Counter:
        """
        Backfill a single course and return its counts.

        The course is read from the published branch of the modulestore, which needs no user
        and writes nothing, so this part is safe in dry-run mode.
        """
        with store.branch_setting(ModuleStoreEnum.Branch.published_only, course_key):
            course = store.get_course(course_key)
            if not course:
                self.stdout.write(self.style.WARNING("  Skipped: no published course in the modulestore"))
                return Counter(courses_missing=1)
            if course.self_paced:
                self.stdout.write("  Skipped: self-paced course")
                return Counter(courses_self_paced=1)
            assignments = get_subsection_assignments(course)

        counts = Counter(courses_processed=1)

        # edx-when silently ignores assignments without a date or a title, so they are left out
        # here to keep them from being counted as written.
        writable = [assignment for assignment in assignments if assignment.date and assignment.title]
        counts["skipped"] = len(assignments) - len(writable)

        # Only active rows are returned, so an inactive row that gets reactivated counts as created.
        existing_locations = get_locations_with_due_dates(course_key)
        for start in range(0, len(writable), batch_size):
            batch = writable[start:start + batch_size]
            if not dry_run:
                try:
                    # Each call is atomic: either the whole batch is written or none of it.
                    update_or_create_assignments_due_dates(course_key, batch)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    log.exception("Failed to write an assignment batch for course %s", course_key)
                    self.stderr.write(
                        self.style.ERROR(f"  Failed to write {len(batch)} assignments: {exc}")
                    )
                    counts["failed"] += len(batch)
                    continue
            updated = sum(assignment.block_key in existing_locations for assignment in batch)
            counts["updated"] += updated
            counts["created"] += len(batch) - updated

        self.stdout.write(f"  {self._format_assignment_counts(counts, dry_run)}")
        return counts

    @staticmethod
    def _format_assignment_counts(counts: Counter, dry_run: bool) -> str:
        """
        Describe assignment counts on one line.
        """
        prefix = "would be " if dry_run else ""
        return (
            f"Assignments: {counts['created']} {prefix}created, {counts['updated']} {prefix}updated, "
            f"{counts['skipped']} skipped (no due date or title), {counts['failed']} failed"
        )

    def _write_summary(self, totals: Counter, dry_run: bool):
        """
        Print the aggregate counts for the whole run.
        """
        failed = totals["courses_failed"] or totals["failed"]
        style = self.style.ERROR if failed else self.style.SUCCESS
        self.stdout.write(style(
            "\nSUMMARY:\n"
            f"Courses: {totals['courses_processed']} processed, "
            f"{totals['courses_self_paced']} skipped (self-paced), "
            f"{totals['courses_missing']} skipped (not published), "
            f"{totals['courses_failed']} failed\n"
            f"{self._format_assignment_counts(totals, dry_run)}"
        ))
