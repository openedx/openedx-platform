"""
Tests for the registration field order, which every request builds from shared settings.
"""
import threading

from django.conf import settings
from django.test import TestCase, override_settings

from openedx.core.djangoapps.user_authn.api.helper import RegistrationFieldsContext
from openedx.core.djangoapps.user_authn.views.registration_form import RegistrationFormFactory
from openedx.core.djangolib.testing.utils import skip_unless_lms


class BarrierList(list):
    """
    A list whose extend() and remove() wait until a second thread calls one of them too.

    Code that works on a copy never calls either one, so the barrier only comes into play if
    the in-place changes come back. Both threads then change the list at the same moment.
    """

    def __init__(self, items, barrier):
        super().__init__(items)
        self.barrier = barrier

    def extend(self, items):
        self.barrier.wait()
        super().extend(items)

    def remove(self, item):
        self.barrier.wait()
        super().remove(item)


def run_in_two_threads(func):
    """
    Call func on two threads at once and return the exceptions they raised.
    """
    errors = []

    def target():
        try:
            func()
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(exc)

    threads = [threading.Thread(target=target) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    return errors


@skip_unless_lms
class RegistrationFieldOrderTest(TestCase):
    """
    Building the registration fields must leave REGISTRATION_FIELD_ORDER unchanged.
    """

    @override_settings(REGISTRATION_FIELD_ORDER=['first_name', 'last_name'])
    def test_fields_context_does_not_change_the_setting(self):
        RegistrationFieldsContext()
        assert settings.REGISTRATION_FIELD_ORDER == ['first_name', 'last_name']

    @override_settings(REGISTRATION_FIELD_ORDER=['first_name', 'last_name'])
    def test_form_factory_does_not_change_the_setting(self):
        RegistrationFormFactory()
        assert settings.REGISTRATION_FIELD_ORDER == ['first_name', 'last_name']

    def test_form_factory_on_two_threads_adds_no_duplicates(self):
        field_order = BarrierList(['first_name'], threading.Barrier(2, timeout=2))
        with override_settings(REGISTRATION_FIELD_ORDER=field_order):
            errors = run_in_two_threads(RegistrationFormFactory)
        assert not errors
        assert field_order == ['first_name']

    def test_fields_context_on_two_threads_keeps_year_of_birth_in_setting(self):
        field_order = BarrierList(RegistrationFieldsContext.EXTRA_FIELDS, threading.Barrier(2, timeout=2))
        contexts = []
        with override_settings(
            REGISTRATION_FIELD_ORDER=field_order,
            REGISTRATION_EXTRA_FIELDS={'year_of_birth': 'required'},
            ENABLE_COPPA_COMPLIANCE=True,
        ):
            errors = run_in_two_threads(lambda: contexts.append(RegistrationFieldsContext()))
        assert not errors
        assert 'year_of_birth' in field_order
        # Neither form shows the field, so the flag above was in effect.
        assert all('year_of_birth' not in context.valid_fields for context in contexts)
