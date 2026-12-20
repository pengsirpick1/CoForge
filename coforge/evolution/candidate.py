"""Pure Skill candidate construction and validation."""
from .store import validate_patch


class SkillCandidateBuilder:
    def validate(self, annotation):
        if not isinstance(annotation, dict) or annotation.get("kind") != "skill":
            raise ValueError("不是 Skill 候选")
        patch = annotation.get("patch")
        if not isinstance(patch, dict):
            raise ValueError("Skill 候选缺少 patch")
        patch = dict(patch, uncertainty=annotation.get("uncertainty", ""))
        validate_patch(patch)
        return patch

    def build(self, annotation, *, base, old, evidence):
        patch = self.validate(annotation)
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("Skill 候选缺少证据")
        return dict(schema=2, base=base, old=old, patch=patch,
                    evidence=evidence, status="local_draft")
