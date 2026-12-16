"""Deterministic residual review regressions; no real model or network."""
import copy
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from probability_router.privacy_review import review
from probability_router.privacy_store import PrivacyError


def answer(choice='safe', probabilities=None):
    return {'answers':{'privacy':{'type':'choice','choice':choice,'probabilities':probabilities or {'safe':.98,'sensitive':.01,'uncertain':.01}}}}


class ReviewTests(unittest.TestCase):
    def run_review(self, text, response=None):
        with patch('probability_router.privacy_review.post_request', return_value=response or answer()) as call:
            result=review([{'role':'user','content':text}],time.monotonic()+2,'http://127.0.0.1:8321',threading.Lock())
            return result,call

    def test_pseudonyms_are_neutralized_only_in_review_copy(self):
        text='[PERSON_0001]在[ORG_0001]任职，邮箱[EMAIL_0001]，电话[PHONE_0001]。'
        result,call=self.run_review(text)
        request=json.loads(call.call_args.args[1])
        self.assertTrue(result)
        self.assertEqual(request['state']['text'],'REDACTED在REDACTED任职，邮箱REDACTED，电话REDACTED。')
        self.assertIn('[PERSON_0001]',text)

    def test_actual_values_are_never_removed_from_review(self):
        text='甲某在示例科技工作，电话130' + '0' * 8 + '。'
        _,call=self.run_review(text)
        self.assertEqual(json.loads(call.call_args.args[1])['state']['text'],text)

    def test_sensitive_and_low_confidence_safe_do_not_pass(self):
        for response,code in [(answer('sensitive',{'safe':.1,'sensitive':.8,'uncertain':.1}),'privacy_review_sensitive'),
                              (answer('safe',{'safe':.56,'sensitive':.41,'uncertain':.03}),'privacy_review_uncertain')]:
            with self.assertRaises(PrivacyError) as cm:self.run_review('fixture',response)
            self.assertEqual(cm.exception.code,code)

    def test_timeout_and_busy_have_specific_codes(self):
        for message,code in [('estimator_timeout','privacy_review_timeout'),('estimator_http_429','privacy_review_busy')]:
            with patch('probability_router.privacy_review.post_request',side_effect=ValueError(message)):
                with self.assertRaises(PrivacyError) as cm:
                    review([{'role':'user','content':'fixture'}],time.monotonic()+2,'http://127.0.0.1:8321',threading.Lock())
                self.assertEqual(cm.exception.code,code)

    def test_malformed_and_nonfinite_results_fail_closed(self):
        for probs in ({'safe':float('nan'),'sensitive':0,'uncertain':0}, {'safe':1}, {'safe':.4,'sensitive':.4,'uncertain':.4}):
            with self.assertRaises(PrivacyError) as cm:self.run_review('fixture',answer('safe',probs))
            self.assertEqual(cm.exception.code,'privacy_review_invalid_response')

    def test_all_text_including_suffix_is_reviewed(self):
        _,call=self.run_review('x'*1500+'TAIL_FIXTURE')
        payloads=[json.loads(c.args[1])['state']['text'] for c in call.call_args_list]
        self.assertGreater(len(payloads),1)
        self.assertTrue(any('TAIL_FIXTURE' in text for text in payloads))

if __name__=='__main__':unittest.main(verbosity=2)
