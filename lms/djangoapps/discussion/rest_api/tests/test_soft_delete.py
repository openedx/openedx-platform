"""
Tests for soft deleting, listing and restoring discussion content.

These tests use the forum app itself rather than mocking its API.
"""
from unittest import mock

import ddt
from django.test.utils import override_settings
from django.urls import reverse
from edx_toggles.toggles.testutils import override_waffle_flag
from forum import api as forum_api
from forum.toggles import ENABLE_SOFT_DELETE
from rest_framework.test import APIClient

from common.djangoapps.student.roles import CourseStaffRole
from common.djangoapps.student.tests.factories import CourseEnrollmentFactory, UserFactory
from lms.djangoapps.discussion.rest_api.tasks import delete_course_post_for_user, restore_course_post_for_user
from openedx.core.djangoapps.django_comment_common.models import Role
from openedx.core.djangoapps.django_comment_common.utils import seed_permissions_roles
from openedx.core.djangolib.testing.utils import skip_unless_lms
from xmodule.modulestore.tests.django_utils import SharedModuleStoreTestCase
from xmodule.modulestore.tests.factories import CourseFactory


@ddt.ddt
@skip_unless_lms
@override_settings(ENABLE_DISCUSSION_SERVICE=True)
class SoftDeleteTest(SharedModuleStoreTestCase):
    """
    Tests for the soft delete API.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = CourseFactory.create(org="org", course="c1", run="r1")
        cls.org_course = CourseFactory.create(org="org", course="c2", run="r1")
        cls.other_course = CourseFactory.create(org="other", course="c3", run="r1")

    def setUp(self):
        super().setUp()
        for target in ("forum.handlers", "forum.backends.mysql.api"):
            patcher = mock.patch(f"{target}.get_document_search_backend")
            patcher.start()
            self.addCleanup(patcher.stop)
        flag = override_waffle_flag(ENABLE_SOFT_DELETE, active=True)
        flag.__enter__()  # pylint: disable=unnecessary-dunder-call
        self.addCleanup(flag.__exit__, None, None, None)

        for course in (self.course, self.org_course, self.other_course):
            seed_permissions_roles(course.id)
        self.learner = self.create_user("learner")
        self.moderator = self.create_user("moderator", role="Moderator")
        self.url = {
            name: reverse(name, kwargs={"course_id": str(self.course.id)})
            for name in ("deleted_content", "bulk_delete_user_posts", "bulk_restore_user_posts")
        }

    def create_user(self, username, role=None):
        """Create a user who is enrolled in the course, with a discussion role."""
        user = UserFactory(username=username)
        CourseEnrollmentFactory(user=user, course_id=self.course.id)
        if role:
            Role.objects.get(name=role, course_id=self.course.id).users.add(user)
        forum_api.create_user(str(user.id), username)
        return user

    def create_org_moderator(self):
        """Create a learner who is a moderator and staff in another course of the same org."""
        user = self.create_user("org_moderator")
        CourseEnrollmentFactory(user=user, course_id=self.org_course.id)
        Role.objects.get(name="Moderator", course_id=self.org_course.id).users.add(user)
        CourseStaffRole(self.org_course.id).add_users(user)
        return user

    def client_for(self, user):
        """Return an API client for the user."""
        client = APIClient()
        client.force_authenticate(user)
        return client

    def create_content(self, course=None, **kwargs):
        """Create a thread with a response and a reply, and return their IDs."""
        course_id = str((course or self.course).id)
        user_id = str(self.learner.id)
        thread = forum_api.create_thread(
            title="Title", body="Body", course_id=course_id, user_id=user_id, **kwargs
        )
        response = forum_api.create_parent_comment(thread["id"], "Response", user_id, course_id, False, False)
        reply = forum_api.create_child_comment(response["id"], "Reply", user_id, course_id, False, False)
        return thread["id"], response["id"], reply["id"]

    def get_deleted(self, **params):
        """Return the deleted content that the moderator sees."""
        response = self.client_for(self.moderator).get(self.url["deleted_content"], params)
        assert response.status_code == 200
        return response.json()

    def restore(self, content_type, content_id, user=None, course=None):
        """Restore content and return the status code."""
        return self.client_for(user or self.moderator).post(
            reverse("restore_content"),
            {
                "content_type": content_type,
                "content_id": content_id,
                "course_id": str((course or self.course).id),
            },
            format="json",
        ).status_code

    def test_delete_and_restore_thread(self):
        """A moderator can see who deleted a thread, and restore it."""
        thread_id, response_id, reply_id = self.create_content()
        thread_url = reverse("thread-detail", kwargs={"thread_id": thread_id})
        learner, moderator = self.client_for(self.learner), self.client_for(self.moderator)
        assert "is_deleted" not in learner.get(thread_url).json()

        assert moderator.delete(thread_url).status_code == 204

        assert learner.get(thread_url).status_code == 404
        assert moderator.get(thread_url).status_code == 404
        deleted = self.get_deleted(username="learner")
        assert deleted["pagination"]["count"] == 3
        items = {item["content_type"]: item for item in deleted["results"]}
        assert {name: item["id"] for name, item in items.items()} == {
            "thread": thread_id, "response": response_id, "comment": reply_id,
        }
        for item in items.values():
            assert item["author"] == "learner"
            assert item["is_deleted"]
            assert item["deleted_at"]
            assert item["deleted_by"] == "moderator"
            assert item["deleted_by_label"] == "Moderator"
            assert item["editable_fields"] == []
            assert not item["can_delete"]
        assert items["response"]["thread_title"] == items["comment"]["thread_title"] == "Title"

        assert self.restore("thread", thread_id) == 204
        assert learner.get(thread_url).status_code == 200
        assert self.get_deleted()["pagination"]["count"] == 2
        assert self.restore("thread", thread_id) == 404

    def test_permanent_delete_when_flag_is_disabled(self):
        """Deleted content can't be restored in courses that don't enable soft delete."""
        thread_id, *_ = self.create_content()
        with override_waffle_flag(ENABLE_SOFT_DELETE, active=False):
            url = reverse("thread-detail", kwargs={"thread_id": thread_id})
            assert self.client_for(self.learner).delete(url).status_code == 204
        assert self.get_deleted()["results"] == []
        assert self.restore("thread", thread_id) == 404

    def test_show_deleted(self):
        """Only privileged users can open a deleted thread and the comments in it."""
        thread_id, response_id, reply_id = self.create_content()
        forum_api.delete_thread(thread_id, str(self.course.id), deleted_by=str(self.moderator.id))
        ta_user = self.create_user("ta", role="Community TA")
        requests = (
            (reverse("thread-detail", kwargs={"thread_id": thread_id}), {}, None),
            (reverse("comment-list"), {"thread_id": thread_id}, response_id),
            (reverse("comment-detail", kwargs={"comment_id": response_id}), {}, reply_id),
        )
        org_moderator = self.create_org_moderator()
        for url, params, expected_id in requests:
            assert self.client_for(self.moderator).get(url, params).status_code == 404
            params["show_deleted"] = "true"
            for user in (self.learner, ta_user, org_moderator):
                assert self.client_for(user).get(url, params).status_code == 403
            response = self.client_for(self.moderator).get(url, params)
            assert response.status_code == 200
            if expected_id:
                assert [item["id"] for item in response.json()["results"]] == [expected_id]

    @ddt.data(
        (None, False), ("Community TA", False), ("Group Moderator", False), ("org moderator", False),
        ("Moderator", True), ("Administrator", True), ("staff", True), ("global staff", True),
    )
    @ddt.unpack
    def test_permissions(self, role, is_allowed):
        """Only staff and moderators of the course can see and restore deleted content."""
        thread_id, *_ = self.create_content()
        forum_api.delete_thread(thread_id, str(self.course.id))
        if role == "org moderator":
            user = self.create_org_moderator()
        else:
            user = self.create_user("requester", role=role if role and role[0].isupper() else None)
        if role == "staff":
            CourseStaffRole(self.course.id).add_users(user)
        elif role == "global staff":
            user.is_staff = True
            user.save()
        client = self.client_for(user)

        assert client.get(self.url["deleted_content"]).status_code == (200 if is_allowed else 403)
        bulk_restore = client.post(f"{self.url['bulk_restore_user_posts']}?username=learner")
        assert bulk_restore.status_code == (202 if is_allowed else 403)
        assert self.restore("thread", thread_id, user=user) == (204 if is_allowed else 403)
        course_url = reverse("discussion_course", kwargs={"course_id": str(self.course.id)})
        assert client.get(course_url).json()["can_restore_deleted_content"] == is_allowed

    def test_anonymous_user_is_not_allowed(self):
        """Logged out users can't see or restore deleted content."""
        client = APIClient()
        assert client.get(self.url["deleted_content"]).status_code == 401
        assert client.post(self.url["bulk_restore_user_posts"]).status_code == 401
        assert client.post(reverse("restore_content"), {}, format="json").status_code == 401

    def test_content_of_another_course_cannot_be_restored(self):
        """A moderator of one course can't restore content in another course."""
        thread_id, response_id, _ = self.create_content(self.other_course)
        forum_api.delete_thread(thread_id, str(self.other_course.id))

        assert self.restore("thread", thread_id) == 404
        assert self.restore("response", response_id) == 404
        assert self.restore("thread", thread_id, course=self.other_course) == 403

        assert forum_api.get_deleted_contents(str(self.other_course.id))["count"] == 3

    def test_restore_comments(self):
        """Responses and comments are restored one by one."""
        thread_id, response_id, reply_id = self.create_content()
        forum_api.delete_comment(response_id, str(self.course.id))
        assert self.restore("response", response_id) == 204
        assert self.restore("comment", reply_id) == 204
        response = self.client_for(self.learner).get(reverse("comment-list"), {"thread_id": thread_id})
        [result] = response.json()["results"]
        assert (result["id"], result["child_count"]) == (response_id, 1)

    @ddt.data(
        {},
        {"content_type": "user"},
        {"course_id": "invalid"},
        {"content_id": ""},
    )
    def test_invalid_restore_request(self, changes):
        """Restoring content requires valid values for all fields."""
        data = {"content_type": "thread", "content_id": "1", "course_id": str(self.course.id)}
        data = {**data, **changes} if changes else {}
        response = self.client_for(self.moderator).post(reverse("restore_content"), data, format="json")
        assert response.status_code == 400

    def test_unknown_content(self):
        """Restoring content that never existed returns 404."""
        assert self.restore("thread", "999999") == 404
        assert self.restore("comment", "999999") == 404

    def test_list_validation_and_pagination(self):
        """The list of deleted content is paginated, and its parameters are validated."""
        for _ in range(2):
            thread_id, *_ = self.create_content()
            forum_api.delete_thread(thread_id, str(self.course.id))
        page = self.get_deleted(page=2, page_size=4)
        assert (page["pagination"]["count"], page["pagination"]["num_pages"]) == (6, 2)
        assert len(page["results"]) == 2
        client = self.client_for(self.moderator)
        assert client.get(self.url["deleted_content"], {"page": 3, "page_size": 4}).status_code == 404
        assert client.get(self.url["deleted_content"], {"page": "x"}).status_code == 400
        assert client.get(self.url["deleted_content"], {"username": "nobody"}).status_code == 404

    def test_author_of_anonymous_content_is_not_revealed(self):
        """Anonymous content is not listed as content of its author."""
        thread_id, response_id, reply_id = self.create_content(anonymous=True)
        forum_api.delete_thread(thread_id, str(self.course.id))
        by_author = [item["id"] for item in self.get_deleted(username="learner")["results"]]
        assert sorted(by_author) == sorted([response_id, reply_id])
        [thread] = [item for item in self.get_deleted()["results"] if item["content_type"] == "thread"]
        assert thread["author"] is None

    def test_bulk_delete_and_restore(self):
        """All the content of a user can be deleted and restored, in a course or an org."""
        CourseEnrollmentFactory(user=self.moderator, course_id=self.org_course.id)
        org_moderator_role = Role.objects.get(name="Moderator", course_id=self.org_course.id)
        for course in (self.course, self.org_course, self.other_course):
            self.create_content(course)
        client = self.client_for(self.moderator)

        def bulk(name, scope, execute, task):
            """Call a bulk endpoint, running the task directly."""
            with mock.patch(f"lms.djangoapps.discussion.rest_api.views.{task.__name__}.apply_async") as apply_async:
                apply_async.side_effect = lambda args: task(*args)
                url = f"{self.url[name]}?username=learner&course_or_org={scope}&execute={execute}"
                response = client.post(url)
            assert response.status_code == 202
            assert apply_async.called == (execute == "true")
            return response.json()

        def count_deleted():
            """Return the number of deleted items in each course."""
            return [
                forum_api.get_deleted_contents(str(course.id))["count"]
                for course in (self.course, self.org_course, self.other_course)
            ]

        delete = ("bulk_delete_user_posts", "org", "true", delete_course_post_for_user)
        assert bulk(*delete) == {"thread_count": 2, "comment_count": 4}
        assert count_deleted() == [3, 3, 0]
        assert self.get_deleted()["results"][0]["deleted_by"] == "moderator"

        restore = ("bulk_restore_user_posts", "course")
        counts = {"thread_count": 1, "comment_count": 2}
        assert bulk(*restore, "false", restore_course_post_for_user) == counts
        assert count_deleted() == [3, 3, 0]
        with mock.patch("lms.djangoapps.discussion.rest_api.tasks.tracker.emit") as emit:
            assert bulk(*restore, "true", restore_course_post_for_user) == counts
        assert count_deleted() == [0, 3, 0]
        event_name, event_data = emit.call_args.args
        assert event_name == "edx.discussion.bulk_restore_user_posts"
        assert event_data["triggered_by"] == "moderator"
        assert event_data["number_of_posts_restored"] == 1
        assert event_data["number_of_comments_restored"] == 2

        # Content is only restored in the courses that the requester moderates.
        bulk(*delete)
        restore = ("bulk_restore_user_posts", "org", "true", restore_course_post_for_user)
        assert bulk(*restore) == counts
        assert count_deleted() == [0, 3, 0]
        org_moderator_role.users.add(self.moderator)
        assert bulk(*restore) == counts
        assert count_deleted() == [0, 0, 0]

        bad_scope = client.post(f"{self.url['bulk_restore_user_posts']}?username=learner&course_or_org=all")
        assert bad_scope.status_code == 400

    def test_stats(self):
        """Only privileged users see, and can sort by, the amount of deleted content."""
        thread_id, *_ = self.create_content()
        forum_api.delete_thread(thread_id, str(self.course.id))
        url = reverse("discussion_course_activity_stats", kwargs={"course_key_string": str(self.course.id)})

        response = self.client_for(self.moderator).get(url, {"order_by": "deleted"})
        assert response.status_code == 200
        [stats] = [item for item in response.json()["results"] if item["username"] == "learner"]
        assert (stats["threads"], stats["deleted_count"]) == (0, 3)

        learner = self.client_for(self.learner)
        assert "deleted_count" not in learner.get(url).json()["results"][0]
        assert learner.get(url, {"order_by": "deleted"}).status_code == 400

    def test_course_metadata_when_flag_is_disabled(self):
        """The frontend doesn't offer to restore content if soft delete is disabled."""
        url = reverse("discussion_course", kwargs={"course_id": str(self.course.id)})
        client = self.client_for(self.moderator)
        assert client.get(url).json()["can_restore_deleted_content"]
        with override_waffle_flag(ENABLE_SOFT_DELETE, active=False):
            assert not client.get(url).json()["can_restore_deleted_content"]
