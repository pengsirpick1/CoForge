"""Independent Skill evaluator facade."""
from .assessment import assess


class SkillEvaluator:
    def __init__(self, client, model, journal):
        self.client, self.model, self.journal = client, model, journal

    async def evaluate(self, key, suite):
        if not suite:
            raise ValueError("请指定评估集")
        return await assess(self.client, self.model, self.journal, key, suite)
