"""
Tests for the Studio content search REST API.
"""
from __future__ import annotations

from unittest.mock import patch

import ddt
from django.test import override_settings
from opaque_keys.edx.keys import CourseKey
from openedx_search.adapters import CredentialScope, FilterGroup, FilterTerm
from rest_framework.test import APIClient

from common.djangoapps.student.auth import update_org_role
from common.djangoapps.student.roles import OrgStaffRole
from openedx.core.djangolib.testing.utils import skip_unless_cms
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase

from .search_engine import PUBLIC_URL, start_in_memory_search
from .test_models import StudioSearchTestMixin

try:
    # This import errors in the lms because content.search is not an installed app there.
    from .. import api
    from ..models import SearchAccess
except RuntimeError:
    SearchAccess = {}


STUDIO_SEARCH_ENDPOINT_URL = "/api/content_search/v2/studio/"
UNRESTRICTED = "unrestricted"


def scope(orgs: list[str], access_ids: list[int]) -> CredentialScope:
    """The credential scope ``org IN orgs OR access_id IN access_ids``."""
    terms = []
    if orgs:
        terms.append(FilterTerm("org", tuple(orgs)))
    if access_ids or not orgs:
        # No SearchAccess row has id 0, so with no orgs and no access ids the scope matches no document.
        terms.append(FilterTerm("access_id", tuple(access_ids) or (0,)))
    return CredentialScope(filters=(FilterGroup(tuple(terms)),))


NO_ACCESS = scope([], [])


@ddt.ddt
@skip_unless_cms
class StudioSearchViewTest(StudioSearchTestMixin, SharedModuleStoreTestCase):
    """
    General tests for the Studio search REST API.
    """
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.engine = start_in_memory_search(self)

    def assert_scopes(self, course, library) -> None:
        """
        One credential was minted per index, with these scopes. UNRESTRICTED stands for the whole index.
        """
        def expected(value):
            return CredentialScope(unrestricted=True) if value == UNRESTRICTED else value

        assert self.engine.credentials == [
            (api.STUDIO_COURSE_INDEX_NAME, expected(course), api.STUDIO_SEARCH_CREDENTIAL_LIFETIME),
            (api.STUDIO_LIBRARY_INDEX_NAME, expected(library), api.STUDIO_SEARCH_CREDENTIAL_LIFETIME),
        ]

    @override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None)
    def test_studio_search_unathenticated_disabled(self):
        """
        Whether or not search is enabled, the API endpoint requires authentication.
        """
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 401

    def test_studio_search_unathenticated_enabled(self):
        """
        Whether or not search is enabled, the API endpoint requires authentication.
        """
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 401

    @override_settings(OPENEDX_SEARCH_DEFAULT_BACKEND=None)
    def test_studio_search_disabled(self):
        """
        When no search backend is configured, the Studio search endpoint gives a 404
        """
        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 404

    def test_studio_search_enabled(self):
        """
        We've implemented fine-grained permissions on the search content,
        so any logged-in user can get a restricted search credential using the REST API.
        """
        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        assert result.data == {
            "course_index_name": "studio_content",
            "library_index_name": "studio_library_content",
            "course": {
                "engine": "in-memory",
                "url": PUBLIC_URL,
                "index_name": "studio_content",
                "api_key": "key-for-studio_content",
            },
            "library": {
                "engine": "in-memory",
                "url": PUBLIC_URL,
                "index_name": "studio_library_content",
                "api_key": "key-for-studio_library_content",
            },
            # Deprecated keys, kept for frontends that predate per-index credentials. They cover the course index.
            "url": PUBLIC_URL,
            "index_name": "studio_content",
            "api_key": "key-for-studio_content",
        }

    def test_studio_search_student_no_access(self):
        """
        Users without access to any courses or libraries will have all documents filtered out.
        """
        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        self.assert_scopes(NO_ACCESS, NO_ACCESS)

    def test_studio_search_staff(self):
        """
        Users with global staff access can search any document.
        """
        self.client.login(username='staff', password='staff_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        self.assert_scopes(UNRESTRICTED, UNRESTRICTED)

    def test_studio_search_course_staff_access(self):
        """
        Users with staff/instructor access to a course or library are limited to those
        contexts, and the two indexes are filtered independently: the course index by
        the user's course grants, the library index by their library grants.
        """
        self.client.login(username='course_staff', password='course_staff_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200

        expected_course_access_ids = list(SearchAccess.objects.filter(
            context_key__in=self.course_only_user_keys,
        ).only('id').values_list('id', flat=True))
        expected_course_access_ids.sort(reverse=True)

        expected_library_access_ids = list(SearchAccess.objects.filter(
            context_key__in=self.library_user_keys,
        ).only('id').values_list('id', flat=True))
        expected_library_access_ids.sort(reverse=True)

        self.assert_scopes(
            scope([], expected_course_access_ids),
            scope([], expected_library_access_ids),
        )

    @ddt.data(
        'org_staff',
        'org_instr',
    )
    def test_studio_search_org_access(self, username):
        """
        A legacy org staff/instructor role feeds the COURSE filter's org clause only;
        the library filter's org clause comes from authz ``lib:Org:*`` grants, which
        these users do not hold, so their library index stays empty-access.
        """
        self.client.login(username=username, password=f'{username}_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        self.assert_scopes(
            scope(['org1'], []),
            NO_ACCESS,
        )

    @patch('openedx.core.djangoapps.content.search.api._get_authz_org_keys_for_search')
    def test_studio_search_authz_org_glob_access(self, mock_authz_orgs):
        """
        A user with only an org-wide (glob) authz course grant -- and no legacy
        role -- is covered by the org clause (openedx/openedx-authz#417). The
        student has no legacy access, so 'org1' here comes purely from the authz
        org union wired into ``_get_user_orgs``.
        """
        mock_authz_orgs.return_value = {'org1'}

        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        # The authz org union is fed into _get_user_orgs, which is passed as omit_orgs
        # to the access_ids query, so org1's courses are covered by the org clause.
        mock_authz_orgs.assert_called_once()
        self.assert_scopes(
            scope(['org1'], []),
            NO_ACCESS,
        )

    @patch('openedx.core.djangoapps.content.search.api.authz_has_platform_access')
    def test_studio_search_authz_platform_glob_access(self, mock_platform_access):
        """
        A platform-wide (``course-v1:*``) authz COURSE grant is the authz analogue of
        global staff for courses, so the COURSE filter is empty (see-everything). It
        does NOT admit libraries: without a ``lib:*`` grant the LIBRARY filter stays
        restricted. This is the point of the split -- course and library visibility
        are independent (openedx/openedx-authz#417).
        """
        mock_platform_access.return_value = True

        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        mock_platform_access.assert_called_once()
        self.assert_scopes(
            UNRESTRICTED,
            NO_ACCESS,
        )

    @patch('openedx.core.djangoapps.content.search.api.authz_has_all_libraries_access')
    def test_studio_search_authz_all_libraries_access(self, mock_all_libraries):
        """
        A platform-wide (``lib:*``) authz LIBRARY grant empties the LIBRARY filter
        (see-every-library) but leaves the COURSE filter restricted -- the mirror of
        the course platform-grant case, confirming the two indexes resolve independently.
        """
        mock_all_libraries.return_value = True

        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        mock_all_libraries.assert_called_once()
        self.assert_scopes(
            NO_ACCESS,
            UNRESTRICTED,
        )

    @patch('openedx.core.djangoapps.content.search.models._get_authz_platform_course_keys_for_search')
    @patch('openedx.core.djangoapps.content.search.api._get_authz_platform_org_keys_for_search')
    @patch('openedx.core.djangoapps.content.search.api.authz_has_platform_access')
    def test_studio_search_authz_platform_glob_expansion(
        self, mock_platform_access, mock_platform_orgs, mock_platform_courses,
    ):
        """
        When the authz course authoring flag is NOT globally on, a platform-wide
        (``course-v1:*``) grant is not see-everything -- it expands to just the
        orgs/courses that carry a force-on override (openedx/openedx-authz#417
        follow-up). This exercises the assembled COURSE filter at the token endpoint:
        the force-on org lands in the ``org`` clause (via ``_get_user_orgs``) and a
        force-on course in a *different* org lands in the ``access_id`` clause (via
        ``get_course_access_ids_for_request``). Being a course grant, it does not
        touch the LIBRARY filter, which stays empty-access.
        """
        # Not see-everything: global switch is off, so the grant expands per-scope.
        mock_platform_access.return_value = False
        # A force-on org override surfaces this org in the org clause.
        mock_platform_orgs.return_value = {'platformorg'}
        # A force-on course override in a DIFFERENT (non-omitted) org surfaces this
        # course in the access_id clause. Give it a real SearchAccess row so its id resolves.
        expansion_course = CourseKey.from_string('course-v1:PlatformCourseOrg+PC101+2026')
        search_access = SearchAccess.objects.create(context_key=expansion_course)
        mock_platform_courses.return_value = {str(expansion_course)}

        self.client.login(username='student', password='student_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        # The student has no legacy access, so the course clauses come purely from the
        # platform-grant expansion: org from the force-on org, access_id from the
        # force-on course. The library index is unaffected (no view_library grant).
        self.assert_scopes(
            scope(['platformorg'], [search_access.id]),
            NO_ACCESS,
        )

    def test_studio_search_omit_orgs(self):
        """
        A legacy OrgStaffRole on org1 moves org1 into the COURSE filter's org clause,
        so org1 course access_ids are omitted from that clause. The LIBRARY filter's
        org clause is authz-only (``lib:Org:*``), which this user lacks, so the org1
        libraries stay in the library access_id clause rather than being omitted.
        """
        update_org_role(caller=self.global_staff, role=OrgStaffRole, user=self.course_staff, orgs=['org1'])
        self.client.login(username='course_staff', password='course_staff_pass')
        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200

        expected_course_access_ids = list(SearchAccess.objects.filter(
            context_key__in=[key for key in self.course_only_user_keys if key.org != 'org1'],
        ).only('id').values_list('id', flat=True))
        expected_course_access_ids.sort(reverse=True)

        expected_library_access_ids = list(SearchAccess.objects.filter(
            context_key__in=self.library_user_keys,
        ).only('id').values_list('id', flat=True))
        expected_library_access_ids.sort(reverse=True)

        self.assert_scopes(
            scope(['org1'], expected_course_access_ids),
            scope([], expected_library_access_ids),
        )

    @patch('openedx.core.djangoapps.content.search.api._get_user_orgs')
    @patch('openedx.core.djangoapps.content.search.api.get_course_access_ids_for_request')
    def test_studio_search_limits(self, mock_get_access_ids, mock_get_user_orgs):
        """
        Users with access to many courses or orgs are limited to the most recent
        1_000 of each. The truncation is applied per index; here we exercise the
        course filter. The student has no library access, so the library index is
        empty-access.
        """
        self.client.login(username='student', password='student_pass')

        mock_get_access_ids.return_value = list(range(2000))
        expected_access_ids = list(range(1000))

        mock_get_user_orgs.return_value = [
            f"studio-search-org{x}" for x in range(2000)
        ]
        expected_user_orgs = [
            f"studio-search-org{x}" for x in range(1000)
        ]

        result = self.client.get(STUDIO_SEARCH_ENDPOINT_URL)
        assert result.status_code == 200
        mock_get_access_ids.assert_called_once()
        self.assert_scopes(
            scope(expected_user_orgs, expected_access_ids),
            NO_ACCESS,
        )
