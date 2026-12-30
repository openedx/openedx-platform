"""
Tests for how ESG maps ORA XBlock handler responses to errors
"""
import json
from unittest.mock import Mock, patch

import ddt
import pytest
from django.test import TestCase

from lms.djangoapps.ora_staff_grader import ora_api
from lms.djangoapps.ora_staff_grader.errors import (
    LockContestedError,
    XBlockInternalError,
    XBlockPermissionDeniedError,
)

# The message ORA returns when a user lacks staff grading access. It is translated,
# so the platform must not match on it.
PERMISSION_DENIED_BODY = json.dumps({"error": "You do not have permission to access ORA staff grading."})
LOCK_CONTESTED_BODY = json.dumps({"error": "ERR_LOCK_CONTESTED"})

USAGE_ID = "block-v1:edX+test+run+type@openassessment+block@test"
SUBMISSION_UUID = "a8c4a6b2-1b3a-4c7e-9f9a-0d7f2c1e5b6a"

# (handler name, function calling it with fixed arguments)
API_CALLS = {
    "list_staff_workflows": lambda: ora_api.get_submissions(Mock(), USAGE_ID),
    "list_assessments_to": lambda: ora_api.get_assessments(Mock(), USAGE_ID, "list_assessments_to", SUBMISSION_UUID),
    "get_submission_info": lambda: ora_api.get_submission_info(Mock(), USAGE_ID, SUBMISSION_UUID),
    "get_assessment_info": lambda: ora_api.get_assessment_info(Mock(), USAGE_ID, SUBMISSION_UUID),
    "submit_staff_assessment": lambda: ora_api.submit_grade(Mock(), USAGE_ID, {}),
    "check_submission_lock": lambda: ora_api.check_submission_lock(Mock(), USAGE_ID, SUBMISSION_UUID),
    "claim_submission_lock": lambda: ora_api.claim_submission_lock(Mock(), USAGE_ID, SUBMISSION_UUID),
    "delete_submission_lock": lambda: ora_api.delete_submission_lock(Mock(), USAGE_ID, SUBMISSION_UUID),
    "batch_delete_submission_lock": lambda: ora_api.batch_delete_submission_locks(Mock(), USAGE_ID, []),
}
LOCK_HANDLERS = ("claim_submission_lock", "delete_submission_lock")


def handler_response(status_code, content):
    """A stand-in for the webob response returned by call_xblock_json_handler"""
    return Mock(status_code=status_code, content=content.encode())


@ddt.ddt
@patch("lms.djangoapps.ora_staff_grader.ora_api.call_xblock_json_handler")
class TestHandlerErrors(TestCase):
    """
    ORA refuses users without staff grading access with a 403 and a JSON body.
    """

    @ddt.data(*API_CALLS)
    def test_permission_denied(self, handler_name, mock_call_handler):
        """A 403 from any staff grader handler is a permission denial"""
        mock_call_handler.return_value = handler_response(403, PERMISSION_DENIED_BODY)

        with pytest.raises(XBlockPermissionDeniedError) as ctx:
            API_CALLS[handler_name]()

        assert ctx.value.context == {"handler": handler_name}

    @ddt.data(*LOCK_HANDLERS)
    def test_permission_denied_non_json(self, handler_name, mock_call_handler):
        """A lock 403 that is not ORA's contested-lock body is a permission denial"""
        mock_call_handler.return_value = handler_response(403, "<div>Forbidden</div>")

        with pytest.raises(XBlockPermissionDeniedError):
            API_CALLS[handler_name]()

    @ddt.data(*LOCK_HANDLERS)
    def test_lock_contested(self, handler_name, mock_call_handler):
        """A contested lock is still reported as such"""
        mock_call_handler.return_value = handler_response(403, LOCK_CONTESTED_BODY)

        with pytest.raises(LockContestedError):
            API_CALLS[handler_name]()

    @ddt.data(*API_CALLS)
    def test_other_errors_are_internal(self, handler_name, mock_call_handler):
        """Any other non-200 response is still an internal error, not a permission denial"""
        mock_call_handler.return_value = handler_response(500, json.dumps({"error": "boom"}))

        with pytest.raises(XBlockInternalError) as ctx:
            API_CALLS[handler_name]()

        assert not isinstance(ctx.value, XBlockPermissionDeniedError)
