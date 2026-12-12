"""
Generate or prune offline content from the command line.

Invoke it from the Studio (CMS) process::

    python manage.py cms generate_offline_content --course course-v1:Org+Course+Run [--course ...]
    python manage.py cms generate_offline_content --all [--start-after course-v1:Org+Course+Run]
    python manage.py cms generate_offline_content --all --prune

Generation runs in this process and prints one line per course. Courses with offline content disabled or not
available on mobile are skipped. Generation does not go through the platform's ``simulate_publish``, which only
sends the publish signal for tasks to pick up: this command reports each course and exits with an error when one
fails, resumes with ``--start-after``, and never lists the whole catalogue with ``get_course_summaries``.

``--prune`` removes manifest rows and archives instead of generating: all of a course's rows when offline
content is disabled for it, it is not available on mobile or it no longer exists, otherwise those of blocks
that are no longer published.
``--all`` takes the courses in key order, a page at a time.
``--start-after`` resumes an interrupted run after the last course it printed.

A course that fails is logged and reported, the others go on, and the command then exits with an error
that counts the failed courses and names the first ten.
"""
import logging

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from edx_django_utils.cache import RequestCache
from opaque_keys.edx.keys import CourseKey

from openedx.core.lib.command_utils import parse_course_keys

from ... import api
from ...data import Outcome

log = logging.getLogger(__name__)


class Command(BaseCommand):
    """
    Generate offline content for courses, or prune what must no longer exist.
    """
    help = "Generate offline content for courses, or prune what must no longer exist (--prune)."

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument(
            "--course", action="append", dest="courses", metavar="COURSE_KEY",
            help="Course to process; repeat the option for several courses.",
        )
        target.add_argument(
            "--all", action="store_true",
            help="Every course with a published branch, in key order (with --prune: every course in the manifest).",
        )
        parser.add_argument(
            "--start-after", metavar="COURSE_KEY",
            help="With --all: begin after this course, the last one an interrupted run printed.",
        )
        parser.add_argument(
            "--prune", action="store_true",
            help="Remove manifest rows and archives that must no longer exist instead of generating.",
        )

    def handle(self, *args, **options):
        if settings.SERVICE_VARIANT != "cms":
            raise CommandError("Run generate_offline_content in the CMS: python manage.py cms generate_offline_content")

        if options["start_after"] and not options["all"]:
            raise CommandError("--start-after goes with --all.")

        failed, first_failed = 0, []
        for course_key in self._course_keys(options):
            try:
                self.stdout.write(f"{course_key}: {self._process(course_key, options['prune'])}")
            except Exception:  # pylint: disable=broad-exception-caught
                log.exception("Offline content for %s: failed.", course_key)
                self.stderr.write(f"{course_key}: failed")
                failed += 1
                if len(first_failed) < 10:  # the final error names the first ten
                    first_failed.append(str(course_key))
            finally:
                # The modulestore keeps every course it loads in the request cache, which no request ends here.
                RequestCache.clear_all_namespaces()

        if failed:
            keys = ", ".join(first_failed) + (", ..." if failed > len(first_failed) else "")

            raise CommandError(f"Offline content failed for {failed} course(s): {keys}")

    @staticmethod
    def _process(course_key: CourseKey, prune: bool) -> str:
        """
        Generate or prune ``course_key`` and return what to print for it.
        """
        result = api.prune_course(course_key) if prune else api.generate_course(course_key)
        removed = f"removed {result.removed} row(s)"
        skipped = removed if prune else "skipped"  # what a prune removes, a generation pass skips

        return {
            Outcome.DONE: removed if prune else (
                f"{result.supported} supported, {result.unsupported} unsupported, {result.removed} removed, "
                f"{result.to_render} to render"
            ),
            Outcome.DISABLED: f"offline content is disabled, {skipped}",
            Outcome.NOT_FOUND: f"not found, {removed}",
            Outcome.NOT_AVAILABLE_ON_MOBILE: f"not available on mobile, {skipped}",
            Outcome.PUBLISHED_AGAIN: (
                "published again since this prune read it; nothing removed, run the prune again" if prune
                else "published again since this pass read it; left to the next pass"
            ),
        }[result.outcome]

    @staticmethod
    def _course_keys(options: dict):
        """
        Return the course keys to process: the ones given, else all of them, lazily and in key order.
        """
        if options["courses"]:
            return parse_course_keys(options["courses"])

        start_after = parse_course_keys([options["start_after"]])[0] if options["start_after"] else None

        if options["prune"]:
            return api.iter_offline_course_keys(start_after)

        return api.iter_course_keys(start_after)
