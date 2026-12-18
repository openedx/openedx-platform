"""
Toggles for bulk_email app
"""

from edx_toggles.toggles import SettingToggle

# .. toggle_name: bulk_email.EMAIL_USE_COURSE_ID_FROM_FOR_BULK
# .. toggle_implementation: DjangoSetting
# .. toggle_default: False
# .. toggle_description: If False, use the same BULK_EMAIL_DEFAULT_FROM_EMAIL or DEFAULT_FROM_EMAIL as the from_addr for all bulk email, to avoid issues with spam filtering
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2020-10-01
# .. toggle_tickets: OSPR-4957
EMAIL_USE_COURSE_ID_FROM_FOR_BULK = SettingToggle(
    "EMAIL_USE_COURSE_ID_FROM_FOR_BULK", default=False, module_name=__name__
)

# .. toggle_name: BULK_EMAIL_SEND_USING_EDX_ACE
# .. toggle_implementation: DjangoSetting
# .. toggle_default: False
# .. toggle_description: If True, use edx-ace to send bulk email messages
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2022-02-10
# .. toggle_tickets: https://github.com/openedx/build-test-release-wg/issues/100
BULK_EMAIL_SEND_USING_EDX_ACE = SettingToggle(
    "BULK_EMAIL_SEND_USING_EDX_ACE", default=False, module_name=__name__
)


def is_email_use_course_id_from_for_bulk_enabled():
    return EMAIL_USE_COURSE_ID_FROM_FOR_BULK.is_enabled()


def is_bulk_email_edx_ace_enabled():
    return BULK_EMAIL_SEND_USING_EDX_ACE.is_enabled()
