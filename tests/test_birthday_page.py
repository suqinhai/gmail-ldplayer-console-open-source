import sys
import unittest
from itertools import count
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gmail_register_local as worker


class BirthdayPageTests(unittest.TestCase):
    def setUp(self):
        self.account = worker.Account("sample", "unused", "A", "B", "March", 15, 1988)
        self.page = ["Basic information", "Enter your birthday and gender", "March", "15", "1988", "Next"]
        self.driver = Mock()
        self.driver.is_keyboard_shown.return_value = False
        self.driver.find_elements.side_effect = self.find_elements
        self.driver.execute_script.side_effect = self.choose_option
        self.field = Mock(rect={"x": 36, "y": 430, "width": 468, "height": 86})
        self.field.get_attribute.return_value = ""
        self.field.click.side_effect = self.open_menu
        self.option = Mock(id="rather-not-say", rect={"x": 36, "y": 670, "width": 468, "height": 74})
        self.menu_open = False
        self.submit = self.mock_worker("submit_next", return_value=True)
        self.read = self.mock_worker("visible_texts", return_value=self.page)
        self.mock_worker("log")
        self.mock_worker("adb_tap", side_effect=AssertionError("Unexpected coordinate tap"))
        # Advance Selenium's polling clock without sleeping on failed selections.
        clock = patch("selenium.webdriver.support.wait.time")
        clock.start().monotonic.side_effect = count()
        self.addCleanup(clock.stop)

    def mock_worker(self, name, **kwargs):
        patched = patch.object(worker, name, **kwargs)
        self.addCleanup(patched.stop)
        return patched.start()

    def find_elements(self, by, selector):
        if by == worker.By.XPATH and "android.widget.Spinner" in selector and "gender" in selector:
            return [self.field]
        if by == worker.By.XPATH and "android.widget.ListView" in selector and "Rather not say" in selector:
            return [self.option] if self.menu_open else []
        return []

    def open_menu(self):
        self.menu_open = True

    def choose_option(self, command, params):
        self.assertTrue(self.menu_open)
        self.assertEqual(command, "mobile: clickGesture")
        self.assertEqual(params, {"elementId": self.option.id})
        self.field.get_attribute.return_value = "Rather not say"
        self.menu_open = False

    def test_new_form_fills_all_fields(self):
        self.read.side_effect = [self.page[:2], self.page]
        month = self.mock_worker("select_spinner_item", return_value=True)
        date = self.mock_worker("input_birthday_with_keycodes", return_value=True)
        with patch.object(worker.time, "sleep"):
            worker.submit_birthday_page(self.driver, self.account)
        month.assert_called_once_with(self.driver, "Month", "March")
        date.assert_called_once_with(self.driver, 15, 1988)
        self.assertEqual(self.field.get_attribute("text"), "Rather not say")
        self.submit.assert_called_once()

    def test_resume_with_missing_gender_preserves_date_and_selects_before_submitting(self):
        self.page.append("Please select your gender")
        self.driver.is_keyboard_shown.return_value = True
        month = self.mock_worker("select_spinner_item")
        date = self.mock_worker("input_birthday_with_keycodes")
        self.submit.side_effect = lambda *args, **kwargs: (
            not self.menu_open and self.field.get_attribute("text") == "Rather not say"
        )
        worker.submit_birthday_page(self.driver, self.account)
        month.assert_not_called()
        date.assert_not_called()
        self.driver.hide_keyboard.assert_called_once()
        self.field.click.assert_called_once()
        self.submit.assert_called_once_with(self.driver, timeout=20)

    def test_menu_text_alone_does_not_allow_submission(self):
        self.driver.execute_script.side_effect = None  # Appium reports success, but the menu stays open.
        self.page.extend(["Female", "Male", "Rather not say", "Custom"])
        with self.assertRaisesRegex(RuntimeError, "Gender"):
            worker.submit_birthday_page(self.driver, self.account)
        self.assertEqual(self.driver.execute_script.call_count, 3)
        self.field.click.assert_called_once()
        self.submit.assert_not_called()

    def test_retry_if_menu_closes_without_a_value(self):
        def missed_tap(command, params):
            self.menu_open = False
            self.driver.execute_script.side_effect = self.choose_option

        self.driver.execute_script.side_effect = missed_tap
        worker.submit_birthday_page(self.driver, self.account)
        self.assertEqual(self.field.click.call_count, 2)
        self.submit.assert_called_once()

    def test_unexpected_selection_after_tap_is_not_submitted(self):
        def wrong_choice(command, params):
            self.menu_open = False
            self.field.get_attribute.return_value = "Male"

        self.driver.execute_script.side_effect = wrong_choice
        with self.assertRaisesRegex(RuntimeError, "Gender"):
            worker.submit_birthday_page(self.driver, self.account)
        self.submit.assert_not_called()

    def test_existing_selection_is_preserved_when_only_spinner_order_is_available(self):
        self.field.get_attribute.return_value = "Female"
        month = Mock(rect={"width": 148, "height": 86})
        self.driver.find_elements.side_effect = lambda by, selector: (
            [month, self.field] if by == worker.By.CLASS_NAME else []
        )
        worker.submit_birthday_page(self.driver, self.account)
        self.field.click.assert_not_called()
        month.click.assert_not_called()
        self.driver.execute_script.assert_not_called()
        self.submit.assert_called_once()

    def test_day_cannot_be_matched_inside_the_year(self):
        self.account.day = 1
        self.page.remove("15")
        self.mock_worker("input_birthday_with_keycodes", return_value=True)
        with patch.object(worker.time, "sleep"), self.assertRaisesRegex(RuntimeError, "出生年月日"):
            worker.submit_birthday_page(self.driver, self.account)
        self.submit.assert_not_called()

    def test_validation_error_stops_wait_for_address_page(self):
        self.field.get_attribute.return_value = "Rather not say"
        self.read.side_effect = [self.page, self.page, self.page + ["Please select your gender"]]
        with self.assertRaisesRegex(RuntimeError, "Please select your gender"):
            worker.create_account_flow(self.driver, self.account, resume_from_screen=True)
        self.submit.assert_called_once()

    def test_failed_module_load_stops_before_interacting_with_form(self):
        self.read.return_value = ["Basic information", "Module load failure: Consecutive load failures (-1)"]
        with self.assertRaisesRegex(RuntimeError, "模块加载失败"):
            worker.submit_birthday_page(self.driver, self.account)
        self.assertEqual(self.driver.method_calls, [])
        self.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
