"""
Tests of the ``generate_offline_content`` management command.
"""
from io import StringIO
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from edx_django_utils.cache import RequestCache
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from xmodule.modulestore.mixed import MixedModuleStore
from xmodule.modulestore.tests.factories import CourseFactory

from .. import api, manifest
from ..data import GenerationResult, PruneResult
from ..models import OfflineArchive, OfflineCourse
from ..toggles import ENABLE_OFFLINE_CONTENT
from .utils import OfflineContentTestCase


@override_settings(SERVICE_VARIANT="cms")
class GenerateOfflineContentCommandTest(OfflineContentTestCase):
    """
    The command generates or prunes the courses it is given, or all of them.
    """

    def run_command(self, *args):
        """
        Run the command and return what it printed.
        """
        out = StringIO()
        call_command("generate_offline_content", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_generates_the_given_course(self):
        output = self.run_command("--course", str(self.course_key))

        assert len(self.rows()) == 3
        assert f"{self.course_key}: 0 supported, 3 unsupported, 0 removed, 0 to render" in output

    def test_skips_a_disabled_course(self):
        output = self.run_command("--course", str(self.course_key))

        assert not OfflineArchive.objects.exists()
        assert "offline content is disabled, skipped" in output

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_skips_a_course_not_available_on_mobile(self):
        self.make_unavailable_on_mobile()

        output = self.run_command("--course", str(self.course_key))

        assert not OfflineArchive.objects.exists()
        assert f"{self.course_key}: not available on mobile, skipped" in output

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_reports_a_course_that_is_not_found(self):
        output = self.run_command("--course", "course-v1:Org+Missing+Run")

        assert "course-v1:Org+Missing+Run: not found, removed 0 row(s)" in output
        assert not OfflineCourse.objects.exists()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_all_takes_the_courses_in_key_order_a_page_at_a_time_and_resumes_after_one(self):
        keys = sorted([self.course_key, *(CourseFactory.create(mobile_available=True).id for _ in range(2))], key=str)

        def courses(output):
            return [CourseKey.from_string(line.split(": ")[0]) for line in output.splitlines()]

        with mock.patch.object(manifest, "BATCH_SIZE", 1):
            generated = self.run_command("--all")
            resumed = self.run_command("--all", "--start-after", str(keys[0]))
            CourseFactory.create(mobile_available=True)  # in the course index, not in the manifest
            pruned = self.run_command("--all", "--prune", "--start-after", str(keys[0]))

        assert f"{self.course_key}: 0 supported, 3 unsupported, 0 removed, 0 to render" in generated
        assert (courses(generated), courses(resumed), courses(pruned)) == (keys, keys[1:], keys[1:])

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_all_loads_no_course_to_list_them(self):
        with mock.patch.object(MixedModuleStore, "get_course_summaries") as get_course_summaries:
            self.run_command("--all")

        get_course_summaries.assert_not_called()
        assert len(self.rows()) == 3

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_a_failing_course_is_reported_and_the_next_one_processed(self):
        other_key = CourseFactory.create(mobile_available=True).id
        generate = api.generate_course

        def fail_the_other(course_key):
            if course_key == other_key:
                raise OSError("storage")
            return generate(course_key)

        with mock.patch.object(api, "generate_course", side_effect=fail_the_other), \
                pytest.raises(CommandError) as error:
            self.run_command("--course", str(other_key), "--course", str(self.course_key))

        assert str(error.value) == f"Offline content failed for 1 course(s): {other_key}"
        assert len(self.rows()) == 3

    def test_the_final_error_counts_the_failed_courses_and_names_the_first_ten(self):
        keys = [CourseKey.from_string(f"course-v1:Org+Course{number:02}+Run") for number in range(11)]

        with mock.patch.object(api, "iter_course_keys", return_value=iter(keys)), \
                mock.patch.object(api, "generate_course", side_effect=OSError("storage")), \
                pytest.raises(CommandError) as error:
            self.run_command("--all")

        assert str(error.value) == f"Offline content failed for 11 course(s): {', '.join(map(str, keys[:10]))}, ..."

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_clears_the_request_cache_after_each_course(self):
        other_key = CourseFactory.create(mobile_available=True).id

        with mock.patch.object(RequestCache, "clear_all_namespaces") as clear:
            self.run_command("--course", str(self.course_key), "--course", str(other_key))

        assert clear.call_count == 2

    def test_prune_all_removes_disabled_courses(self):
        with override_waffle_flag(ENABLE_OFFLINE_CONTENT, True):
            self.run_command("--course", str(self.course_key))

        output = self.run_command("--all", "--prune")

        assert not OfflineArchive.objects.exists()
        assert f"{self.course_key}: offline content is disabled, removed 3 row(s)" in output

    def test_prune_of_a_course_never_generated_leaves_no_course_row(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), override_waffle_flag(ENABLE_OFFLINE_CONTENT, enabled):
                output = self.run_command("--course", str(self.course_key), "--prune")

            assert "removed 0 row(s)" in output
            assert not OfflineCourse.objects.exists()

    @override_waffle_flag(ENABLE_OFFLINE_CONTENT, True)
    def test_prune_reports_why_a_course_lost_all_its_rows(self):
        self.run_command("--course", str(self.course_key))
        self.make_unavailable_on_mobile()

        output = self.run_command("--course", str(self.course_key), "--prune")

        assert f"{self.course_key}: not available on mobile, removed 3 row(s)" in output

    def test_reports_what_a_pass_counted(self):
        result = GenerationResult(
            self.course_key, enabled=True, mobile_available=True, supported=4, unsupported=3, removed=2, to_render=1
        )
        with mock.patch.object(api, "generate_course", return_value=result):
            output = self.run_command("--course", str(self.course_key))

        assert f"{self.course_key}: 4 supported, 3 unsupported, 2 removed, 1 to render" in output

    def test_reports_a_course_published_again_during_the_pass(self):
        result = GenerationResult(self.course_key, enabled=True, published_again=True)
        with mock.patch.object(api, "generate_course", return_value=result):
            output = self.run_command("--course", str(self.course_key))

        assert f"{self.course_key}: published again since this pass read it; left to the next pass" in output

    def test_a_prune_says_to_run_it_again_when_the_course_was_published_meanwhile(self):
        output = "published again since this prune read it; nothing removed, run the prune again"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                result = PruneResult(self.course_key, enabled=enabled, published_again=True)
                with mock.patch.object(api, "prune_course", return_value=result):
                    printed = self.run_command("--course", str(self.course_key), "--prune")

                assert f"{self.course_key}: {output}" in printed

    @override_settings(SERVICE_VARIANT="lms")
    def test_refuses_to_run_outside_the_cms(self):
        with pytest.raises(CommandError, match="Run generate_offline_content in the CMS"):
            self.run_command("--all")

    def test_rejects_an_invalid_course_key(self):
        with pytest.raises(CommandError, match="Invalid course key"):
            self.run_command("--course", "not-a-key")
        with pytest.raises(CommandError, match="Invalid course key"):
            self.run_command("--all", "--start-after", "not-a-key")

    def test_start_after_goes_with_all(self):
        with pytest.raises(CommandError, match="--start-after goes with --all"):
            self.run_command("--course", str(self.course_key), "--start-after", str(self.course_key))
