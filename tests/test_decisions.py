"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class LampScopeTests(EvidenceCase):
    def test_query_alias_normalizes_full_width_digit(self):
        self.seed()
        found = self.find(alley_hint="果园里　４ 弄")
        self.assertEqual(found["decision"], self.sample["first"])

    def test_new_notice_revision_needs_diagram_from_same_revision(self):
        self.seed()
        self.amend("later-notice", {"notice": 8})
        result = self.find()
        self.assertEqual(result["decision"], {"state": "notice_lineage_incomplete", "issuable": False, "notice": 8})
        self.assertEqual([row["document"] for row in result["citations"]], ["later-notice"])

    def test_double_notice_entry_inflates_recorded_count(self):
        self.seed()
        self.amend("parallel-signed-entry", {"lamps": ["L41"], "recorded_count": 1})
        report = self.find()["decision"]["diagnostic"]
        self.assertEqual(report["expected"]["affected_lamps"], 4)
        self.assertEqual(report["observed"]["notice_lamps"], 3)
        self.assertEqual(report["failed"], ["notice_count"])

    def test_old_lamp_elsewhere_and_boundary_hour_cannot_affect_notice(self):
        self.seed()
        self.assertFalse(self.find(hour=1258)["decision"]["during_notice"])
        self.assertEqual(self.find(lamp="L49")["decision"]["state"], "lamp_outside_notice")
