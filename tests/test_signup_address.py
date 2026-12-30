import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gmail_register_local as worker


class SignupAddressTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(worker, "log"))
        stack.enter_context(patch.object(worker.time, "sleep"))
        self.read = stack.enter_context(patch.object(worker, "visible_texts"))
        self.driver = Mock()
        self.choice = [
            "Use an email address or\nphone number",
            "Email address or phone number",
            "Don’t have an email address or phone number?",
            "Next",
        ]
        self.address = ["How you’ll sign in", "Create a Gmail address", "Next"]

    def test_delayed_transition_clicks_only_the_exact_link_once(self):
        # The WebView exposes a curly apostrophe, so the exact XPath misses.
        elements = []
        for label in self.choice:
            element = Mock(rect={"width": 200, "height": 40})
            element.get_attribute.return_value = label
            elements.append(element)
        self.driver.find_elements.side_effect = lambda by, xpath: (
            elements if xpath == "//*[@text or @content-desc]" else []
        )
        self.read.side_effect = [self.choice, self.choice, [], self.address]
        self.assertEqual(worker.wait_for_gmail_address_page(self.driver), self.address)
        self.assertEqual([el.click.call_count for el in elements], [0, 0, 1, 0])
        self.driver.execute_script.assert_not_called()

    def test_direct_address_form_and_unrelated_screens_never_click(self):
        with patch.object(worker, "click_text") as click:
            self.read.return_value = self.address
            self.assertEqual(worker.wait_for_gmail_address_page(self.driver), self.address)
            for page in (["Sign in", "Email or phone"], ["Verify your phone number", "Next"]):
                with self.subTest(page=page), self.assertRaisesRegex(RuntimeError, "超时"):
                    self.read.return_value = page
                    worker.wait_for_gmail_address_page(self.driver, timeout=0)
            click.assert_not_called()

    def test_missing_link_does_not_submit_the_contact_form(self):
        self.read.return_value = self.choice[:2] + ["Next"]
        with patch.object(worker, "click_text", return_value=False) as click:
            with self.assertRaisesRegex(RuntimeError, "未找到"):
                worker.wait_for_gmail_address_page(self.driver)
            click.assert_called_once_with(self.driver, "Don't have an email address or phone number?", timeout=10)
        self.assertEqual(self.driver.method_calls, [])

    def test_resume_from_contact_page_waits_for_the_address_form(self):
        account = worker.Account("sample", "unused", "A", "B", "March", 15, 1988)
        self.read.side_effect = [self.choice, self.choice, self.choice, self.address]
        with (
            patch.object(worker, "submit_birthday_page") as birthday,
            patch.object(worker, "click_text", return_value=True) as click,
            patch.object(worker, "find_text", return_value=None),
            patch.object(worker, "input_edittext_index", return_value=True) as fill,
            patch.object(worker, "submit_next", return_value=False),
            self.assertRaisesRegex(RuntimeError, "Could not submit the Gmail address page"),
        ):
            worker.resume_registration_flow(self.driver, accept_terms=False, account=account)
        birthday.assert_not_called()
        click.assert_called_once_with(self.driver, "Don't have an email address or phone number?", timeout=10)
        fill.assert_called_once_with(self.driver, 0, account.username, timeout=10)


if __name__ == "__main__":
    unittest.main()
