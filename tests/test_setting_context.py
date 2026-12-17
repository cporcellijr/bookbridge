"""Read-only contextual visibility rules and canonical registry guards."""
import unittest

from src.utils.config_loader import ALL_SETTINGS, DEFAULT_CONFIG
from src.utils.user_config import PER_USER_FIELD_GROUPS
from src.web.service_visibility import _SERVICES, all_services_visible
from src.web.setting_context import ADVANCED_SETTINGS, SETTING_REQUIRES, setting_context


def rows_for(*keys):
    return [dict(row, location="sidebar" if row["key"] in keys else "gallery")
            for row in all_services_visible()]


class TestSettingContext(unittest.TestCase):
    def test_registry_uses_only_real_settings_and_service_keys(self):
        reader_keys = {key for _, fields in PER_USER_FIELD_GROUPS for key, _, _ in fields}
        registered = SETTING_REQUIRES.keys() | ADVANCED_SETTINGS
        self.assertLessEqual(registered, set(ALL_SETTINGS) | reader_keys)
        self.assertLessEqual(registered, DEFAULT_CONFIG.keys())
        self.assertLessEqual(set(SETTING_REQUIRES.values()), {"audio", *_SERVICES})

    def test_audio_signal_from_books_or_audio_services(self):
        audio = {key for key, requirement in SETTING_REQUIRES.items() if requirement == "audio"}
        self.assertTrue(audio)
        for services, books, hidden in (
            (rows_for(), False, True),
            (rows_for(), True, False),
            (rows_for("abs"), False, False),
            (rows_for("storyteller"), False, False),
            (rows_for("bookorbit"), False, True),
        ):
            with self.subTest(books=books, hidden=hidden, services=services):
                context = setting_context({}, services, books)
                self.assertEqual({key for key in audio if context[key]["hidden"]},
                                 audio if hidden else set())

    def test_service_in_gallery_is_not_in_use_and_advanced_is_independent(self):
        context = setting_context({}, rows_for(), False)
        self.assertEqual(context["HARDCOVER_ANNOTATION_SYNC"], {"hidden": True, "advanced": False})
        self.assertEqual(context["KINDLE_POLL_SECONDS"], {"hidden": True, "advanced": True})
        self.assertEqual(context["JOB_MAX_RETRIES"], {"hidden": False, "advanced": True})
        context = setting_context({}, rows_for("hardcover", "kindle"), False)
        self.assertEqual(context["HARDCOVER_ANNOTATION_SYNC"], {"hidden": False, "advanced": False})
        self.assertEqual(context["KINDLE_POLL_SECONDS"], {"hidden": False, "advanced": True})

    def test_nondefault_checkbox_text_select_and_secret_are_never_hidden(self):
        values = {
            "CTC_ENABLED": "off",
            "WHISPER_CPP_TIMEOUT": "1234",
            "DEEPGRAM_API_KEY": "secret",
            "WHISPER_DEVICE": "cpu",
            "KINDLE_POLL_WAIT_FOR_SETTLE": "on",
            "JOB_MAX_RETRIES": "7",
            "CTC_QUARTZNET_MODEL_PATH": "/custom/model",
        }
        for flags in (setting_context(values, rows_for(), False),
                      setting_context(values, rows_for("abs"), True)):
            for key in values:
                self.assertEqual(flags[key], {"hidden": False, "advanced": False}, key)
        for spelling in ("on", "true"):
            flags = setting_context({"CTC_ENABLED": spelling}, rows_for(), False)
            self.assertTrue(flags["CTC_ENABLED"]["hidden"])
        for spelling in ("off", "false"):
            flags = setting_context({"KINDLE_POLL_WAIT_FOR_SETTLE": spelling}, rows_for(), False)
            self.assertTrue(flags["KINDLE_POLL_WAIT_FOR_SETTLE"]["hidden"])

    def test_reader_scope_and_inheritance_do_not_import_admin_preferences(self):
        context = setting_context({}, rows_for(), False, reader=True)
        self.assertNotIn("CTC_ENABLED", context)
        self.assertTrue(context["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])
        self.assertTrue(context["KOREADER_ANNOTATION_SYNC"]["hidden"])
        context = setting_context({}, rows_for(), True, reader=True)
        self.assertFalse(context["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])
        context = setting_context({"KOREADER_ANNOTATION_SYNC": "false"}, rows_for(), False, reader=True)
        self.assertEqual(context["KOREADER_ANNOTATION_SYNC"], {"hidden": False, "advanced": False})
        context = setting_context({}, rows_for(), False, reader=True,
                                  inherited_values={"EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK": "on"})
        self.assertFalse(context["EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK"]["hidden"])

    def test_validation_error_disables_contextual_and_advanced_hiding(self):
        self.assertEqual(setting_context({}, rows_for(), False, validation_error=True), {})
        self.assertEqual(setting_context({}, rows_for(), False, reader=True, validation_error=True), {})
