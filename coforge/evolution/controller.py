"""Skill release control, separated from analysis and evaluation."""


class SkillReleaseController:
    def __init__(self, journal, actor):
        self.journal, self.actor = journal, actor

    def approve(self, key, *, members=None, expected=None):
        return self.journal.decide("approve", key, self.actor, members=members, expected=expected)

    def reject(self, key, reason):
        return self.journal.decide("reject", key, self.actor, reason)

    def rollback(self, target, *, expected):
        return self.journal.decide("rollback", str(target), self.actor, expected=expected)
