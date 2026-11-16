from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.views.debug import SafeExceptionReporterFilter


class AccountFormsInErrorReportsTests(TestCase):
    """What the account forms receive is shown masked in an error report."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="pass-for-tests")

    def test_account_forms_are_masked_in_error_reports(self):
        reporter = SafeExceptionReporterFilter()
        for name in (
            "register",
            "login",
            "login_verify",
            "two_factor_enrol",
            "two_factor_codes",
            "two_factor_off",
            "password_change",
            "account_leave",
        ):
            with self.subTest(name):
                self.client.force_login(self.user)
                response = self.client.post(reverse(name), {"field": "typed-value"})
                posted = reporter.get_post_parameters(response.wsgi_request)
                self.assertEqual(posted["field"], reporter.cleansed_substitute)
