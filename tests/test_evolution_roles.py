import unittest
from unittest.mock import Mock

from coforge.evolution.candidate import SkillCandidateBuilder
from coforge.evolution.controller import SkillReleaseController


def annotation():
    return {"kind": "skill", "uncertainty": "bounded", "patch": {
        "scope": "user", "key": "skill.verify", "cause": "missed check",
        "reason": "run verification", "value": {
            "title": "Verify changes", "when": ["after edits"],
            "steps": ["run tests"], "verification": ["read output"],
            "limitations": ["tests must exist"]}}}


class SkillRoleTests(unittest.TestCase):
    def test_candidate_builder_validates_and_builds_draft(self):
        item = SkillCandidateBuilder().build(annotation(), base=2, old=None,
                                             evidence=[{"annotation": "a"}])
        self.assertEqual(item["status"], "local_draft")
        self.assertEqual(item["patch"]["key"], "skill.verify")
        with self.assertRaises(ValueError):
            SkillCandidateBuilder().validate({"kind": "memory", "patch": {}})

    def test_release_controller_delegates_review_actions(self):
        journal = Mock()
        journal.decide.side_effect = lambda action, key, actor, *args, **kwargs: action
        controller = SkillReleaseController(journal, "alice")
        self.assertEqual(controller.approve("id", expected=3), "approve")
        self.assertEqual(controller.reject("id", "reason"), "reject")
        self.assertEqual(controller.rollback(2, expected=4), "rollback")
        self.assertEqual(journal.decide.call_count, 3)
