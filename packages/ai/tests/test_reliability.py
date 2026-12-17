import unittest
from dv_agent.reliability import recovery, source_index, completion_record


class ReliabilityTests(unittest.TestCase):
    def test_effect_certainty_overrides_transient_transport(self):
        self.assertFalse(recovery("NETWORK_ERROR", True, True)["retryable"])
        self.assertEqual(recovery("WEB_TIMEOUT", True, True)["nextAction"], "verify_outcome")
        self.assertEqual(recovery("EVAL_STALE_REFERENCE", False, False)["nextAction"], "read_page")
        self.assertEqual(recovery("WEB_AUTH_DENIED", False, False)["nextAction"], "request_access")
        self.assertTrue(recovery("NETWORK_ERROR", True, False)["retryable"])

    def test_repeat_sources_collapse_but_different_excerpts_remain(self):
        records={key:dict(id=key,url="https://example.org/#"+key,excerpt=excerpt)
                 for key,excerpt in [("a","same text"),("b","same  text"),("c","changed")]}
        index=source_index(records)
        self.assertEqual([r["id"] for r in index],["a","c"])
        self.assertTrue(all(r["changed"] for r in index))

    def test_completion_retains_missing_deliveries_and_unverified_actions(self):
        record=completion_record({"unresolvedUncertainActions":[1],"executionOutcome":"incomplete"},[],["notes.txt"])
        self.assertTrue(record["unverified"])
        self.assertEqual(record["missing"],["notes.txt"])
        self.assertEqual(record["outcome"],"incomplete")
