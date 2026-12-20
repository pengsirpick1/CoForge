"""选择和确认只在当前会话内有效，审计记录留在会话目录。"""
import json
import re
from uuid import uuid4

from .reader import clip, fragment, validate_selection
from ..evolution.analyst import TrajectoryAnalyst
from ..evolution.meta import analyze
from ..evolution.candidate import SkillCandidateBuilder
from ..evolution.store import LayerFull, SKILL_LIMIT, layer_size, structured, updated
from ..harness import digest, skills
from ..memory.store import validate
from ..team.server import load, save

HELP = """/trace list | show 轮次 [起止记录] | select 轮次 [起止记录] [skill.名称]
/trace preview | analyze | edit 标注ID 观察 | 期望 | 不确定性
/trace confirm 标注ID | cancel | merge 已有Skill键（仅新增超限后）
选择后可用 /trace manual JSON 直接录入，格式见 docs/evolution.md。"""


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def record_digest(path, ids):
    # 会话可以继续追加，旧证据仅绑定所引用的记录。
    records = []
    with path.open(encoding="utf8") as file:
        for number, line in enumerate(file, 1):
            if number in ids:
                row = json.loads(line)
                if row["id"] != number:
                    raise ValueError("证据记录号错误")
                records.append(row)
            if len(records) == len(ids):
                break
    if not records or len(records) != len(ids):
        raise ValueError("缺少引用记录")
    return digest(records)


def terms(value):
    # 只在本地排序。英文按词，中文按相邻两个字。匹配不等于可以合并。
    if isinstance(value, dict):
        parts = [value.get("title", ""), *value["when"], *value["steps"]]
        value = " ".join(s for s in parts if isinstance(s, str))
    words = set(re.findall(r"[a-z0-9_]{2,}", value.casefold()))
    words.update(re.findall(r"(?=([一-鿿]{2}))", value))
    return words


def related(policies, proposed):
    query = terms(proposed)
    matches = []
    for name, text in policies.items():
        current = terms(structured(text) or text)
        common = query & current
        if common:
            matches.append((len(common) / len(query | current), name))
    return [name for _, name in sorted(matches, reverse=True)[:3]]


class Review:
    def __init__(self, engine):
        self.engine = engine
        self.agent = engine.agent
        self.candidates = SkillCandidateBuilder()
        self.reset()

    def reset(self):
        self.selection = self.preview = self.draft = self.confirmed = None
        self.overflow = self.merge = self.key = None

    def prepare(self):
        data = fragment(self.agent, *self.selection)
        heads = self.engine.heads()
        data["capacity"] = {scope: dict(used=layer_size(skills(head["policies"])), limit=SKILL_LIMIT)
                            for scope, head in heads.items()}
        if self.merge:
            data["merge"] = self.merge
            heads = {self.merge["scope"]: heads[self.merge["scope"]]}
        if self.key:
            data["skills"] = {scope: value for scope, head in heads.items()
                              if (value := skills(head["policies"]).get(self.key))}
            if any(clip(value) == "[redacted]" for value in data["skills"].values()):
                raise ValueError("现有 Skill 可能含敏感数据")
            if not data["skills"]:
                raise ValueError("未找到指定 Skill")
            data["key"] = self.key
        validate_selection(data)
        return data

    def check(self, data):
        if self.preview is None or self.prepare() != self.preview or self.heads != self.engine.heads():
            raise ValueError("请重新选择并预览当前证据与版本")
        if not isinstance(data, dict) or set(data) != {
                "kind", "records", "basis", "observed", "expected", "uncertainty", "patch"}:
            raise ValueError("标注字段不合法")
        for field in ("observed", "expected", "uncertainty"):
            text = data[field]
            if not isinstance(text, str) or not text.strip() or len(text) > 500 or clip(text) != text:
                raise ValueError("标注为空、过长或含敏感信息")
        events = {e["record"]: e for e in self.preview["events"]}
        for field in ("records", "basis"):
            refs = data[field]
            if not isinstance(refs, list) or not refs or any(type(i) is not int or i not in events for i in refs):
                raise ValueError("需要有效的片段内记录号")
            for i in refs:
                event = events[i]
                if event["content"] in ("[redacted]", "[artifact omitted]") or (
                        field == "basis" and (event["role"] != "user" or not event["content"].strip())):
                    raise ValueError("依据必须来自有效用户记录")
        patch = data["patch"]
        if not isinstance(patch, dict) or not isinstance(patch.get("scope"), str):
            raise ValueError("候选格式不合法")
        scope, key = patch["scope"], patch["key"]
        if not isinstance(key, str):
            raise ValueError("候选键无效")
        if clip(dump(patch)) == "[redacted]":
            raise ValueError("候选可能包含敏感信息")
        if self.merge and (data["kind"] != "skill" or scope != self.merge["scope"]
                           or key != self.key or patch.get("value") is None):
            raise ValueError("合并仅能修订已预览的同层 Skill")
        if data["kind"] == "skill":
            head = self.heads[scope]
            old = head["policies"].get(key)
            if "uncertainty" in patch:
                raise ValueError("不确定性应放在标注中")
            if (self.key and (self.key != key or old is None)) or (not self.key and old is not None):
                raise ValueError("修订需选择并预览对应 Skill")
            updated(head["policies"], dict(patch, uncertainty=data["uncertainty"]))
            return head["version"], old
        if data["kind"] != "memory" or set(patch) != {"scope", "key", "text", "reason"}:
            raise ValueError("无效候选类型")
        validate(**patch, base=0)
        history = self.agent.memory.store.history(scope, key)
        return (history[-1]["version"], history[-1]["text"]) if history else (0, None)

    def current(self, token):
        if not self.draft or self.draft["id"] != token or self.confirmed:
            raise ValueError("无此待确认标注")
        return self.draft

    def evidence(self, draft):
        data = draft["annotation"]
        if self.check(data) != (draft["base"], draft["old"]):
            raise ValueError("基线已变化")
        ids = set(data["records"] + data["basis"])
        return dict(session=self.agent.memory.store.session, turn=self.preview["turn"],
                    fingerprint=record_digest(self.agent.transcript.path, ids),
                    annotation=draft["id"], records=data["records"], basis=data["basis"],
                    selection=digest(self.preview))

    def verify_saved(self, item):
        refs = item.get("evidence")
        if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict):
            raise ValueError("候选缺少可核验标注")
        ref = refs[0]
        for field in ("session", "annotation"):
            if not isinstance(ref.get(field), str) or not re.fullmatch("[0-9a-f]{32}", ref[field]):
                raise ValueError("证据标识错误")
        root = self.agent.transcript.path.parent.parent
        folder = root / ref["session"]
        saved = load(folder / "annotations" / (ref["annotation"] + ".json"), {})
        if saved.get("confirmed") is not True or saved.get("evidence") != ref:
            raise ValueError("确认记录缺失或已变化")
        data = saved["annotation"]
        patch = dict(data["patch"], uncertainty=data["uncertainty"])
        ids = set(data["records"] + data["basis"])
        if (data["kind"] != "skill" or patch != item["patch"] or saved["base"] != item["base"]
                or record_digest(folder / "transcript.jsonl", ids) != ref["fingerprint"]):
            raise ValueError("候选与标注或原始证据不符")

    async def command(self, args):
        if not args:
            return HELP
        op, *rest = args
        ledger = self.agent.evaluation
        if op == "list" and not rest:
            return dump([dict(number=i, **{k: t[k] for k in ("id", "first", "last", "triggers", "outcome")})
                         for i, t in enumerate(ledger.recent, ledger.count-len(ledger.recent)+1)])
        if op == "show" and len(rest) in (1, 2):
            return dump(fragment(self.agent, *rest))
        if self.agent.workspace.read_only:
            raise ValueError("只读会话不能沉淀经验")
        if op == "cancel":
            self.reset()
            return "已清除本次选择"
        if op == "select" and 1 <= len(rest) <= 3:
            self.reset()
            self.key = rest.pop() if rest[-1].startswith("skill.") else None
            if len(rest) not in (1, 2):
                raise ValueError(HELP)
            self.selection = rest
            self.prepare()
            return "已选择，请用 /trace preview 核对待发送数据"
        if op == "merge" and len(rest) == 1 and self.overflow:
            scope = self.overflow["scope"]
            if self.heads != self.engine.heads() or self.prepare() != self.preview:
                raise ValueError("证据或版本变化，请重新选择")
            if rest[0] not in skills(self.heads[scope]["policies"]):
                raise ValueError("请指定同层已有 Skill")
            self.key = rest[0]
            self.merge = self.overflow
            self.preview = self.overflow = None
            return "请 /trace preview 核对原流程和新增建议，再决定是否 /trace analyze"
        if op == "preview" and self.selection and not rest:
            self.draft = self.confirmed = self.overflow = None
            if self.merge and self.heads != self.engine.heads():
                raise ValueError("合并基线已变化，请重新选择")
            self.heads = self.engine.heads()
            self.preview = self.prepare()
            return dump(self.preview) + "\n仅 /trace analyze 会将以上数据发送到模型，请核对脱敏。"
        if op in ("manual", "analyze") and self.preview and not self.confirmed:
            if self.heads != self.engine.heads() or self.prepare() != self.preview:
                raise ValueError("内容变化，请重新预览")
            self.draft = self.overflow = None
            if op == "analyze" and not rest:
                data = await analyze(self.agent, dump(self.preview))
            elif op == "manual":
                data = json.loads(" ".join(rest))
            else:
                raise ValueError(HELP)
            if data == {"kind": "none"}:
                self.agent.learning.resolve(self.preview["turn"])
                return "没有可沉淀的候选"
            try:
                base, old = self.check(data)
            except LayerFull:
                patch = data["patch"]
                scope = patch["scope"]
                self.overflow = dict(scope=scope, proposed=patch["value"])
                names = related(skills(self.heads[scope]["policies"]), patch["value"])
                hint = "、".join(names) if names else "未发现词语重合的 Skill"
                return (f"{scope} 层新增将超过 {SKILL_LIMIT} 字符，未创建候选。相关项：{hint}。"
                        "仅当场景相关时用 /trace merge 已有Skill键，否则 /trace cancel。")
            self.draft = dict(id=uuid4().hex, source=op, confirmed=False, base=base, old=old, annotation=data)
            return dump(self.draft)
        if op == "edit" and len(rest) >= 2:
            draft = self.current(rest[0])
            observed, expected, uncertainty = " ".join(rest[1:]).split("|")
            data = dict(draft["annotation"], observed=observed, expected=expected, uncertainty=uncertainty)
            self.check(data)
            draft.update(annotation=data, source="edited")
            return dump(draft)
        if op == "confirm" and len(rest) == 1:
            draft = self.current(rest[0])
            ref = self.evidence(draft)
            data = draft["annotation"]
            dream = self.agent.memory.dream
            if data["kind"] == "memory" and dream.proposals:
                raise ValueError("请先处理 /memory pending")
            save(self.agent.transcript.path.parent / "annotations" / (draft["id"] + ".json"),
                 dict(draft, confirmed=True, evidence=ref, model=self.agent.model))
            self.confirmed = draft
            if data["kind"] == "skill":
                return "已确认标注，用 /rsi propose 生成待评估候选"
            key = draft["id"][:10]
            dream.proposals[key] = dict(data["patch"], base=draft["base"], evidence=[draft["id"]], model=self.agent.model)
            dream.review[key] = dict(dream.proposals[key], previous=draft["old"], annotation=data)
            self.agent.learning.resolve(ref["turn"])
            return dump(dream.review)
        raise ValueError(HELP)

    def propose(self):
        draft = self.confirmed
        if not draft or draft["annotation"]["kind"] != "skill":
            raise ValueError("请先 /trace confirm 确认 Skill 标注")
        evidence = [self.evidence(draft)]
        data = draft["annotation"]
        patch = self.candidates.validate(data)
        if patch["scope"] == "user":
            item = self.engine.personal.propose(patch, draft["base"], self.agent.memory.store.actor, evidence)
        else:
            item = self.candidates.build(data, base=draft["base"], old=draft["old"], evidence=evidence)
            item["id"] = draft["id"]
            save(self.engine.home / "drafts" / (item["id"] + ".json"), item)
        self.agent.learning.resolve(evidence[0]["turn"])
        self.reset()
        return item
