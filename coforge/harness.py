"""Approved, append-only release history. Never read policies from model output."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re

from .context.skill_selection import references, select


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Release:
    version: int
    policies: dict
    fingerprint: str


def read_releases(path, root):
    releases = [Release(1, {}, digest([]))]
    if path is None:
        return releases
    path = Path(path).absolute()
    if path.resolve().is_relative_to(root) or path.is_relative_to(root):
        raise ValueError("Harness 配置须位于工作区之外")
    if path.stat().st_size > 1_000_000:
        raise ValueError("Harness 发布记录过大")
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError("Harness 配置须为发布记录数组")
    for version, row in enumerate(rows, 2):
        if (not isinstance(row, dict) or set(row) != {"version", "parent", "source", "reason", "policies"}
                or type(row["version"]) is not int or row["version"] != version
                or type(row["parent"]) is not int or row["parent"] != version - 1
                or row["source"] not in ("manual", "rsi", "rollback")
                or not isinstance(row["reason"], str) or not row["reason"].strip()):
            raise ValueError(f"Harness v{version} 版本链或来源不合法")
        policies = row["policies"]
        if (not isinstance(policies, dict) or len(json.dumps(policies, ensure_ascii=False)) > 8000
                or any(not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", k)
                       or not isinstance(v, str) or not v.strip() for k, v in policies.items())):
            raise ValueError("Harness 策略格式或长度不合法")
        if row["source"] == "rsi":
            policies = {k: v for k, v in policies.items() if k.startswith("rsi.")}
        releases.append(Release(version, policies, digest([releases[-1].fingerprint, row])))
    return releases


def skills(policies):
    return {k: v for k, v in policies.items() if re.fullmatch(r"skill\.[a-z][a-z0-9_]{0,42}", k)}


def policy_text(policies):
    manual = {k: v for k, v in policies.items() if not k.startswith("rsi.")}
    if not manual:
        return ""
    return "Coding preferences (subject to core rules and user requirements): " + json.dumps(
        manual, sort_keys=True, ensure_ascii=False)


class Harness:
    def __init__(self, path, root):
        self.path, self.root = path, root
        self.base = self.active = read_releases(path, root)[-1]
        self.pending = None
        self.deltas = []
        self.epoch = 1
        self.selected = {}
        self.query = ""
        self.available = 0
        self.anchor = 1
        self.layers = {}
        self.layer_base = {}
        self.waiting = None

    @staticmethod
    def merge(layers):
        merged = {}
        for scope in ("user", "project", "global"):
            for k, v in skills(layers.get(scope, {}).get("policies", {})).items():
                merged["rsi." + k] = str(v)
        return merged

    def stage(self, layers, boundary):
        if layers == (self.waiting or self.layers):
            return
        if boundary == 1:
            self.layer_base = self.layers = layers
            self.waiting = None
        else:
            self.waiting = layers if layers != self.layers else None

    def append_changes(self, boundary, added):
        text = policy_text(added)
        if text:
            self.deltas.append((boundary, {"role": "system", "content": text}))

    def catalog(self, rebuild=False):
        release = (self.pending or self.active) if rebuild else self.base
        layers = (self.waiting or self.layers) if rebuild else self.layer_base
        policies = {**release.policies, **self.merge(layers)}
        return {k: v for k, v in policies.items() if k.startswith("rsi.skill.")}

    def choose(self, query, available, boundary):
        self.query, self.available = query, available
        chosen = select(self.catalog(), query, available)
        if chosen != self.selected:
            if self.selected:
                self.epoch += 1
            self.selected = chosen
            self.anchor = boundary

    def references(self, rebuild=False):
        if rebuild:
            return references(select(self.catalog(True), self.query, self.available))
        return references(self.selected)

    def preview(self, query, available):
        catalog = self.catalog()
        chosen = select(catalog, query, available) if query else self.selected
        return json.dumps({"available": sorted(k[4:] for k in catalog),
                           "matched": [k[4:] for k in chosen]}, ensure_ascii=False)

    def runtime(self, name, default, low, high):
        return default

    def layer_versions(self):
        return {k: v["version"] for k, v in self.layers.items()}

    def reload(self, boundary):
        if self.path is None:
            raise ValueError("请先通过 --harness 指定可信发布文件")
        releases = read_releases(self.path, self.root)
        latest = releases[-1]
        known = self.pending or self.active
        if latest.version < known.version or releases[known.version-1] != known:
            raise ValueError("禁止重写已加载的版本，请追加新版本")
        if latest == known:
            return
        old = self.active.policies
        if self.pending or any(k.startswith("rsi.") for k in latest.policies) or not old.items() <= latest.policies.items():
            self.pending = latest
            return
        added = {k: v for k, v in latest.policies.items() if k not in old}
        self.append_changes(boundary, added)
        self.active = latest

    def system(self, template, *, rebuild=False):
        extra = self.prompt_policy(rebuild=rebuild)
        return template + ("\n" + extra if extra else "")

    def prompt_policy(self, *, rebuild=False):
        release = (self.pending or self.active) if rebuild else self.base
        return policy_text(release.policies)

    def prompt_policy_version(self, *, rebuild=False):
        release = (self.pending or self.active) if rebuild else self.base
        return f"v{release.version}:{release.fingerprint}"

    def consolidate(self, boundary=1):
        self.base = self.active = self.pending or self.active
        self.pending = None
        self.layer_base = self.layers = self.waiting or self.layers
        self.waiting = None
        self.selected = select(self.catalog(), self.query, self.available)
        self.anchor = boundary
        self.deltas.clear()
        self.epoch += 1

    def report(self):
        pending = f" · 待重建 v{self.pending.version}" if self.pending else ""
        disabled = sum(len(row["policies"]) - len(skills(row["policies"])) for row in self.layers.values())
        disabled += sum(k.startswith("rsi.") and not k.startswith("rsi.skill.") for k in self.active.policies)
        if disabled:
            pending += f" · 已停用 {disabled} 个旧版非 Skill 策略"
        if self.layers:
            pending += f" · RSI {self.layer_versions()}" + (" 待合并" if self.waiting else "")
        return (f"Harness 基线 v{self.base.version} · 生效 v{self.active.version} "
                f"({self.active.fingerprint[:12]}) · 增量 {len(self.deltas)}"
                f"{pending} · Skill {len(self.selected)}/{len(self.catalog())} · cache_epoch {self.epoch}")

