"""Local-rules-only privacy mode: no processor, no network, bounded time."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.privacy import sanitize
from probability_router.privacy_store import PrivacyError
from probability_router import runtime_config

SETTINGS = {'enabled': True, 'local_only': True, 'processor_url': '', 'model': '', 'api_key_env': '',
            'trusted_origin': '', 'review_with_startlux': False, 'timeout_seconds': 10,
            'default_space': 'rules_fixture'}

# Construct pattern-shaped test data, never use an actual person's identifiers.
PHONE = '130' + '0' * 8
DOCUMENT = '9' * 6 + '19000101' + '0' * 4
CARD = '6' * 18
BUSINESS = '91' + '0' * 16


class LocalRulesOnly(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def run_sanitize(self, text, settings=None, **kwargs):
        return sanitize([{'role': 'user', 'content': text}], settings or SETTINGS,
                        space='rules_fixture', root=self.root, **kwargs)

    def test_identifiers_are_replaced_without_any_model_call(self):
        def forbidden(*args, **kwargs):
            raise AssertionError('processor must not be called in local-only mode')
        text = (f'甲某在示例科技任职，邮箱 data@example.test，电话 {PHONE}，'
                f'身份证 {DOCUMENT}，卡号 {CARD}，'
                f'统一社会信用代码 {BUSINESS}，令牌 sk-' + 'x' * 24 + '。')
        messages, metadata = self.run_sanitize(text, transport=forbidden)
        content = messages[0]['content']
        for raw in ('data@example.test', PHONE, DOCUMENT, CARD, BUSINESS):
            self.assertNotIn(raw, content)
        self.assertEqual(metadata['status'], 'sanitized')
        self.assertGreaterEqual(metadata['count'], 5)
        self.assertIn('甲某', content)  # names stay; documented limit

    def test_free_text_names_are_a_documented_gap(self):
        messages, metadata = self.run_sanitize('乙某是示例公司的采购负责人。')
        self.assertIn('乙某', messages[0]['content'])
        self.assertIn('示例公司', messages[0]['content'])
        self.assertEqual(metadata['count'], 0)

    def test_sixty_thousand_chars_stay_fast(self):
        text = (f'甲某在示例科技任职，邮箱 data@example.test，电话 {PHONE}，请评估接口重试方案。' * 1200)[:60000]
        started = time.monotonic()
        messages, metadata = self.run_sanitize(text)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0)
        self.assertGreater(metadata['count'], 0)
        self.assertNotIn('data@example.test', messages[0]['content'])

    def test_pseudonyms_are_stable_across_requests(self):
        first, _ = self.run_sanitize('邮箱 zhangming@example.test')
        second, _ = self.run_sanitize('再问一次：zhangming@example.test')
        token = first[0]['content'].split('邮箱 ')[1]
        self.assertIn(token, second[0]['content'])

    def test_disabled_still_passes_text_through_unchanged(self):
        messages, metadata = self.run_sanitize('a@example.test', settings={**SETTINGS, 'enabled': False})
        self.assertEqual(messages[0]['content'], 'a@example.test')
        self.assertEqual(metadata['status'], 'disabled')


class ConfigValidation(unittest.TestCase):
    def test_local_only_needs_no_processor(self):
        value = runtime_config.validate_privacy({'enabled': True, 'local_only': True})
        self.assertTrue(value['local_only'])

    def test_nonlocal_processors_are_not_configurable(self):
        with self.assertRaises(ValueError):
            runtime_config.validate_privacy({'enabled': True, 'local_only': False})
        with self.assertRaises(ValueError):
            runtime_config.validate_privacy({'enabled': True, 'local_only': False,
                                             'processor_url': 'https://example.test/v1',
                                             'model': 'fixture'})

    def test_unknown_privacy_field_is_rejected(self):
        with self.assertRaises(ValueError):
            runtime_config.validate_privacy({'local_only': True, 'bogus': 1})


if __name__ == '__main__':
    unittest.main(verbosity=2)
