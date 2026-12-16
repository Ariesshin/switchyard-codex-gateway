"""Local transcript projection and attempt capture regressions, no production I/O."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from probability_router.advisor_transcript import append_transcript
from probability_router.advisor_log import read_logs

class AdvisorLogs(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();(self.root/'.runtime').mkdir()
        self.path=self.root/'.runtime/synergy-advisor-transcript.jsonl'
        self.record={'decisionid':'fixture','advisor':{'privacy':{'status':'sanitized','count':1}}}
        self.candidate={'id':'fixture-model'}

    def test_only_advisor_input_and_answer_are_logged(self):
        prompt=[{'role':'user','content':'[PERSON_0001] wants help'}]
        self.record['advisor']['attempts']=[{'status':200, 'latency_ms':10, 'response_text':'PRIVATE'}]
        meta=append_transcript(self.path,self.record,self.candidate,prompt,'Actual output')
        self.assertEqual(meta['status'],'recorded')
        entry=read_logs(self.root)['entries'][0]
        self.assertNotIn('original_messages', entry)
        self.assertNotIn('PRIVATE', self.path.read_text())
        self.assertEqual(entry['messages'],prompt)
        self.assertEqual(entry['advice'],'Actual output')
        self.assertNotIn('request', entry)
        self.assertEqual(entry['status'],'completed')
        self.assertNotIn('Authorization',json.dumps(entry))

    def test_failed_attempt_is_not_synthesized_into_success(self):
        self.path.write_text(json.dumps({'status':'failed','raw_response':'PRIVATE','response_text':'PARTIAL'}))
        self.assertEqual(read_logs(self.root)['entries'], [])

    def test_legacy_and_missing_raw_are_explicit(self):
        self.path.write_text(json.dumps({'advice':'ANSWER','original_messages':['PRIVATE']}))
        self.assertEqual(read_logs(self.root)['entries'], [])

    def test_symlink_is_rejected(self):
        other=self.root/'other';other.write_text('{"secret":"not readable"}')
        self.path.symlink_to(other)
        result=read_logs(self.root)
        self.assertEqual(result['entries'],[])
        self.assertTrue(result['warnings'])

    def test_newest_first_rotation_and_partial_line(self):
        sample={'schema_version':3,'decisionid':'test','status':'completed','privacy':{'status':'sanitized'},'model':'a','messages':[]}
        self.path.write_text(json.dumps({**sample,'at':'new','advice':'new'})+'\n{"broken"')
        self.path.with_name(self.path.name+'.1').write_text(json.dumps({**sample,'at':'old','advice':'old'})+'\n')
        self.assertEqual([e['at'] for e in read_logs(self.root)['entries']],['new','old'])

if __name__=='__main__':unittest.main(verbosity=2)
