"""HomeCoursesViewSet for getting courses available to the logged-in user (v4)."""

from ccx_keys.locator import CCXLocator
from django.core.exceptions import PermissionDenied
from django.db.models import F
from django.http import HttpRequest
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, inline_serializer
from edx_rest_framework_extensions.auth.jwt.authentication import JwtAuthentication
from edx_rest_framework_extensions.auth.session.authentication import (
    SessionAuthenticationAllowInactiveUser,
)
from edx_rest_framework_extensions.mixins import StandardizedErrorMixin
from edx_rest_framework_extensions.paginators import DefaultPagination
from opaque_keys.edx.locator import CourseLocator
from rest_framework import serializers as _serializers
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from cms.djangoapps.contentstore.api.views.utils import get_bool_param
from cms.djangoapps.contentstore.rest_api.v4.serializers.home import (
    CourseHomeTabSerializerV4,
)
from cms.djangoapps.contentstore.utils import get_course_context_v2
from cms.djangoapps.contentstore.views.course import (
    AccessListFallback,
    _get_candidate_course_keys,
)
from cms.lib.spectacular import CmsAutoSchema
from common.djangoapps.student.auth import has_studio_read_access
from common.djangoapps.student.roles import GlobalStaff
from openedx.core.djangoapps.content.course_overviews.models import CourseOverview


class _HomeCoursesAutoSchema(CmsAutoSchema):
    """Custom AutoSchema that treats the 'list' action as a single-object response."""

    def _is_list_view(self, serializer=None):
        if self.view.action == 'list':
            return False
        return super()._is_list_view(serializer)


class HomePageCoursesPaginator(DefaultPagination):
    """
    ADR 0032 - standard pagination for the Studio home courses list (v4).

    Extends ``DefaultPagination`` (edx-rest-framework-extensions) which
    provides the 7-field response envelope:
    ``count``, ``num_pages``, ``current_page``, ``start``,
    ``next``, ``previous``, ``results``.

    Overrides ``paginate_queryset`` to handle ``filter`` objects returned
    by ``get_course_context_v2``.
    """

    page_size_query_param = "page_size"

    def paginate_queryset(self, queryset, request, view=None):
        """
        Paginate a queryset, converting ``filter`` objects to lists first.

        ``get_course_context_v2`` may return a ``filter`` object; the base
        ``PageNumberPagination`` cannot measure its length without materialising
        it first, so we do that here.
        """
        if isinstance(queryset, filter):
            queryset = list(queryset)
        return super().paginate_queryset(queryset, request, view)


def _query_param(
    name: str, description: str, deprecated: bool = False
) -> OpenApiParameter:
    """Build a string-typed, optional query parameter for OpenAPI docs."""
    return OpenApiParameter(
        name=name,
        description=description,
        required=False,
        type=str,
        location=OpenApiParameter.QUERY,
        deprecated=deprecated,
    )


_PICKER_ORDERINGS = {
    "display_name": (F("display_name").asc(nulls_last=True), "id"),
    "-display_name": (F("display_name").desc(nulls_last=True), "id"),
    "created": (F("created").asc(nulls_last=True), "id"),
    "-created": (F("created").desc(nulls_last=True), "id"),
}

_HOME_COURSES_QUERY_PARAMETERS = [
    _query_param(
        "picker",
        "When true, use the Studio picker contract: authoritative readable courses, "
        "picker filters, and results.visible_orgs.",
    ),
    _query_param("course_key", "Exact course key filter (picker mode only)."),
    _query_param("org", "Filter by course org; case-insensitive in picker mode."),
    _query_param(
        "search",
        "Filter by course name, org, or number; picker mode also matches raw run and course key.",
    ),
    _query_param(
        "ordering",
        "Order by course field: display_name, org, number, or run (ADR 0033 standard parameter). "
        "Picker mode accepts display_name, -display_name, created, or -created (default created).",
    ),
    _query_param(
        "order",
        "Deprecated alias for 'ordering' (ADR 0033). Use 'ordering' instead.",
        deprecated=True,
    ),
    _query_param("active_only", "Filter to active courses only"),
    _query_param("archived_only", "Filter to archived courses only"),
    _query_param("page", "Page number for pagination"),
    _query_param("page_size", "Number of courses per page (default 10, max 100)"),
]

_UNAUTHENTICATED_RESPONSE = OpenApiResponse(
    description="The requester is not authenticated."
)

# ADR 0033: emitted as an HTTP ``Deprecation`` header when the legacy ``order``
# parameter is used instead of the DRF-standard ``ordering``.
_LEGACY_ORDER_DEPRECATION_HEADER = (
    "Parameter 'order' is deprecated. Use 'ordering' instead. "
    "Support will be removed in release '<release_name>'."
)


def _maybe_set_legacy_order_deprecation_header(
    request: Request, response: Response
) -> Response:
    """Set the ADR 0033 Deprecation header when the legacy ``order`` parameter is used."""
    if "order" in request.query_params:
        response["Deprecation"] = _LEGACY_ORDER_DEPRECATION_HEADER
    return response


def _canonical_org_names(orgs):
    ordered = sorted(
        {org for org in orgs if isinstance(org, str) and org},
        key=lambda org: (org.casefold(), org),
    )
    canonical = []
    seen = set()
    for org in ordered:
        key = org.casefold()
        if key not in seen:
            seen.add(key)
            canonical.append(org)
    return canonical


def _get_picker_courses(request, user):
    if not user.is_active:
        raise PermissionDenied("An active account is required to browse Studio courses.")

    clean_request = HttpRequest()
    clean_request.user = user
    if GlobalStaff().has_user(user) or user.is_superuser:
        candidate_keys = CourseOverview.get_all_courses().values_list("id", flat=True)
    else:
        try:
            candidate_keys = _get_candidate_course_keys(clean_request)
        except AccessListFallback:
            candidate_keys = CourseOverview.get_all_courses().values_list("id", flat=True)

    eligible_keys = {
        course_key
        for course_key in candidate_keys
        if isinstance(course_key, CourseLocator)
        if not isinstance(course_key, CCXLocator)
        if course_key.course != "templates"
        if has_studio_read_access(user, course_key)
    }
    if not eligible_keys:
        return [], []

    base_courses = CourseOverview.get_all_courses(filter_={"id__in": list(eligible_keys)})
    visible_orgs = _canonical_org_names(base_courses.values_list("org", flat=True).distinct())

    course_key = request.query_params.get("course_key")
    if course_key is not None and course_key not in {str(key) for key in eligible_keys}:
        return [], visible_orgs

    active_only = get_bool_param(request, "active_only", False)
    archived_only = get_bool_param(request, "archived_only", False)
    courses = CourseOverview.get_courses_by_status(active_only, archived_only, base_courses)

    org = request.query_params.get("org")
    if org is not None:
        courses = courses.filter(org__iexact=org)
    search_query = request.query_params.get("search")
    if search_query:
        courses = CourseOverview.get_courses_matching_query(search_query, course_overviews=courses)
    if course_key is not None:
        courses = courses.filter(id=course_key)

    ordering = request.query_params.get("ordering")
    courses = courses.order_by(*_PICKER_ORDERINGS.get(ordering, _PICKER_ORDERINGS["created"]))
    return courses, visible_orgs


@extend_schema(tags=["openedx-platform-sdk"])
class HomeCoursesViewSet(StandardizedErrorMixin, viewsets.ViewSet):
    """
    ViewSet for course listing (v4). Registered via DefaultRouter (basename ``home-courses``).

    Router-generated URLs::

        GET  /api/contentstore/v4/home/courses/  → list

    Supersedes ``HomePageCoursesViewV2`` at ``/api/contentstore/v2/home/courses``.

    ADR compliance:
        - 0025: ``serializer_class`` attribute for schema generation
        - 0026: explicit ``authentication_classes`` and ``permission_classes``
        - 0027: ``drf_spectacular`` for OpenAPI documentation
        - 0028: ViewSet with DefaultRouter registration
        - 0029: standardized error envelope via ``StandardizedErrorMixin``
        - 0032: 7-field pagination envelope via ``DefaultPagination``
        - 0033: ``ordering`` parameter; ``order`` kept as deprecated alias
        - 0036: **out of scope.** This endpoint returns a flat paginated list
          governed by ADR 0032; ADR 0036 explicitly excludes flat lists from
          its ``?view=`` / ``?depth=`` / minimal-by-default requirements. Each
          course item carries only thin top-level fields (``course_key``,
          ``display_name``, ``lms_link``, ``cms_link``, ``number``,
          ``display_number``, ``org``, ``display_org``, ``rerun_link``,
          ``run``, ``url``, ``is_active``, ``created``) — no nested
          children, no embedded full sub-objects, no tree shape. Per-item
          ``?fields=`` subset filtering is a possible follow-up (would require
          a dynamic-fields serializer mixin and per-field schema documentation)
          but is intentionally NOT added here to keep the v4 contract stable
          for the existing Studio frontend.
        - 0034: already compliant. ``authentication_classes`` is
          ``(JwtAuthentication, SessionAuthenticationAllowInactiveUser)`` — no
          ``BearerAuthentication`` / ``OAuth2Authentication`` to remove.
          Explicit declaration kept so ``SessionAuthenticationAllowInactiveUser``
          is used instead of the default ``SessionAuthentication``.
    """

    schema = _HomeCoursesAutoSchema()
    authentication_classes = (JwtAuthentication, SessionAuthenticationAllowInactiveUser)
    permission_classes = (IsAuthenticated,)
    serializer_class = CourseHomeTabSerializerV4

    def get_serializer(self, *args, **kwargs):
        """Instantiate and return the configured serializer class."""
        return self.serializer_class(*args, **kwargs)

    @extend_schema(
        summary="List courses for the Studio home page (paginated)",
        description=(
            "Returns a paginated list of all courses available to the logged-in user, "
            "with optional filtering and ordering. "
            "Supersedes ``GET /api/contentstore/v2/home/courses``."
        ),
        parameters=_HOME_COURSES_QUERY_PARAMETERS,
        responses={
            200: OpenApiResponse(
                response=inline_serializer(
                    name="PaginatedV4HomeCoursesResponse",
                    fields={
                        "count": _serializers.IntegerField(help_text="Total number of courses."),
                        "num_pages": _serializers.IntegerField(help_text="Total number of pages."),
                        "current_page": _serializers.IntegerField(help_text="Current page number."),
                        "start": _serializers.IntegerField(
                            help_text="Zero-based index of the first item on this page."
                        ),
                        "next": _serializers.CharField(
                            allow_null=True, help_text="URL for the next page, or null."
                        ),
                        "previous": _serializers.CharField(
                            allow_null=True, help_text="URL for the previous page, or null."
                        ),
                        "results": CourseHomeTabSerializerV4(),
                    },
                ),
                description="Paginated course list retrieved successfully.",
            ),
            401: _UNAUTHENTICATED_RESPONSE,
        },
    )
    def list(self, request: Request):
        """
        Get a paginated list of all courses available to the logged-in user.

        **Picker mode (?picker=true)**

        Supports exact course_key (unreadable or unmatched keys return empty
        courses), case-insensitive org, active_only/archived_only, search, and
        ordering limited to display_name, -display_name, created, and -created
        (default created, undated last, course-key tie-break). Inactive accounts
        receive 403. Ordinary Studio Home behavior is unchanged without
        picker=true.

        **Example Request**

            GET /api/contentstore/v4/home/courses/
            GET /api/contentstore/v4/home/courses/?org=edX
            GET /api/contentstore/v4/home/courses/?search=E2E
            GET /api/contentstore/v4/home/courses/?ordering=-org
            GET /api/contentstore/v4/home/courses/?order=-org
            GET /api/contentstore/v4/home/courses/?active_only=true
            GET /api/contentstore/v4/home/courses/?archived_only=true
            GET /api/contentstore/v4/home/courses/?page=2
            GET /api/contentstore/v4/home/courses/?page_size=20

        **Pagination Parameters**

            - ``page`` (int): Page number to retrieve. Default is 1.
            - ``page_size`` (int): Items per page. Default is 10, max is 100.

        **Response Envelope (ADR 0032)**

            - ``count`` (int): Total number of courses matching the filters.
            - ``num_pages`` (int): Total number of pages.
            - ``current_page`` (int): The current page number.
            - ``start`` (int): The 0-based index of the first course on this page.
            - ``next`` (str|null): URL for the next page, or null on the last page.
            - ``previous`` (str|null): URL for the previous page, or null on the first page.
            - ``results`` (dict): Course data for the current page. Picker mode
              also includes ``results.visible_orgs``, all readable orgs
              independent of filters and page.

        **Example Response**

        ```json
        {
            "count": 1,
            "num_pages": 1,
            "current_page": 1,
            "start": 0,
            "next": null,
            "previous": null,
            "results": {
                "courses": [
                    {
                        "course_key": "course-v1:edX+E2E-101+course",
                        "display_name": "E2E Test Course",
                        "lms_link": "//localhost:18000/courses/course-v1:edX+E2E-101+course",
                        "cms_link": "//localhost:18010/course/course-v1:edX+E2E-101+course",
                        "number": "E2E-101",
                        "org": "edX",
                        "rerun_link": "/course_rerun/course-v1:edX+E2E-101+course",
                        "run": "course",
                        "url": "/course/course-v1:edX+E2E-101+course",
                        "is_active": true,
                        "created": "2024-01-16T13:09:11.540615Z"
                    }
                ],
                "in_process_course_actions": []
            }
        }
        ```
        """
        if get_bool_param(request, "picker", False):
            courses, visible_orgs = _get_picker_courses(request, request.user)
            paginator = HomePageCoursesPaginator()
            courses_page = paginator.paginate_queryset(courses, request, view=self)
            serializer = self.get_serializer(
                {
                    "courses": courses_page,
                    "in_process_course_actions": [],
                    "visible_orgs": visible_orgs,
                }
            )
            response = paginator.get_paginated_response(serializer.data)
            return _maybe_set_legacy_order_deprecation_header(request, response)

        courses, in_process_course_actions = get_course_context_v2(request)
        paginator = HomePageCoursesPaginator()
        courses_page = paginator.paginate_queryset(courses, request, view=self)
        serializer = self.get_serializer(
            {
                "courses": courses_page,
                "in_process_course_actions": in_process_course_actions,
            }
        )
        response = paginator.get_paginated_response(serializer.data)
        return _maybe_set_legacy_order_deprecation_header(request, response)
