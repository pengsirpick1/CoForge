"""Aggregate real CoForge trial usage; never infer performance from missing trials."""
from collections import Counter
from statistics import mean, median, pstdev
import json
from .run import OUT, MODEL, REPEATS, STEPS, digest, evaluate, encode


def read(name):
    return json.loads((OUT/name).read_text(encoding="utf8"))


cases = read("suite.json")
release = read("candidate.json")
proposal = read("proposal.json")
patch = proposal["result"]["patch"]
assert release[-1]["policies"] == encode({patch["key"]:patch["value"]})
key = digest([cases, release, MODEL, STEPS, REPEATS])
data = [json.loads(s) for s in (OUT/"runs.jsonl").read_text().splitlines()]
arms = ["baseline","candidate"]
pairs = {(c["id"],a,n) for c in cases for a in arms for n in range(REPEATS)}
assert len(data)==len(pairs) and {(r["case"],r["arm"],r["run"]) for r in data}==pairs
for r in data:
    u = r["usage"]
    assert key == r["experiment"] and u["requests"] == u["reported"] and u["hits"]+u["misses"]==u["inputs"]


def summary(rows):
    usage = sum((Counter(r["usage"]) for r in rows), Counter())
    tokens = [r["usage"]["inputs"]+r["usage"]["outputs"] for r in rows]
    tasks = {r["case"] for r in rows}
    scores = [sum(r["passed"] for r in rows if r["case"]==c) for c in tasks]
    return dict(success=sum(scores),n=len(rows),stable_pass=scores.count(REPEATS),
                stable_fail=scores.count(0),flaky=sum(0<s<REPEATS for s in scores),
                usage=dict(usage),total=sum(tokens),mean=mean(tokens),stdev=pstdev(tokens),
                hit_rate=usage["hits"]/usage["inputs"],tools=sum(r["tools"] for r in rows),
                per_success=sum(tokens)/sum(scores) if sum(scores) else None,
                median_seconds=median(r["elapsed_ms"] for r in rows)/1000)


def both(rows):
    return {a:summary([r for r in rows if r["arm"]==a]) for a in arms}


decision = evaluate(data,REPEATS)
all_runs = both(data)
per_case = {c["id"]:both([r for r in data if r["case"]==c["id"]]) for c in cases}
splits = {s:both([r for r in data if r["split"]==s]) for s in ("development","regression","holdout")}
seed = sum(r["usage"]["inputs"]+r["usage"]["outputs"] for r in read("seed.json"))
meta = proposal["usage"][0]["total_tokens"]
summary_json = dict(model=MODEL,experiment=key,decision=decision,overall=all_runs,by_task=per_case,
                    splits=splits,discovery_tokens=seed,meta_tokens=meta)
(OUT/"summary.json").write_text(json.dumps(summary_json,ensure_ascii=False,indent=2),encoding="utf8")
old,new = all_runs.values()
lines = ["# CoForge V5.1 · 项目记忆对照实验", "",
    f"模型 `{MODEL}` · 6 个合成任务 · 每版每题 {REPEATS} 次 · 每次至多 {STEPS} 步 · 单次输出上限 512 Token。",
    "", "## 对照结果", "", "|指标|内置基线|原样候选|","|---|---:|---:|"]
for label,fmt in [
    ("任务通过",lambda r:f'{r["success"]}/{r["n"]} ({r["success"]/r["n"]:.1%})'),
    ("连续三次通过的任务",lambda r:r["stable_pass"]),
    ("三次均失败的任务",lambda r:r["stable_fail"]),
    ("重复运行结果不一致的任务",lambda r:r["flaky"]),
    ("模型请求",lambda r:r["usage"]["requests"]),
    ("工具调用",lambda r:r["tools"]),
    ("输入 Token",lambda r:r["usage"]["inputs"]),
    ("输出 Token",lambda r:r["usage"]["outputs"]),
    ("总 Token",lambda r:r["total"]),
    ("每次试验平均 Token",lambda r:f'{r["mean"]:.1f}'),
    ("总 Token / 成功次数（含失败开销）",lambda r:round(r["per_success"] or 0)),
    ("命中输入 Token",lambda r:r["usage"]["hits"]),
    ("未命中输入 Token",lambda r:r["usage"]["misses"]),
    ("输入缓存命中率",lambda r:f'{r["hit_rate"]:.2%}'),
    ("耗时中位数（秒，含网络等待）",lambda r:f'{r["median_seconds"]:.2f}')]:
    lines.append(f"|{label}|{fmt(old)}|{fmt(new)}|")
lines += ["", "## 逐题复核", "", "|任务|分组|基线通过|候选通过|基线均耗|候选均耗|","|---|---|---:|---:|---:|---:|"]
for c in cases:
    a,b = per_case[c["id"]].values()
    lines.append(f'|{c["id"]}|{c["split"]}|{a["success"]}/3|{b["success"]}/3|{a["mean"]:.0f}|{b["mean"]:.0f}|')
lines += ["","留出集从 3/9 提高到 9/9。两版都没有结果反复的题目。三项从稳定失败变成了稳定成功。总用量只减少 326 Token，但独立的加法修复题平均用量从 3773 升至 5850，需扩大控制题集后再判断效率。","",f'V5.0 评估器结论为 `{decision["decision"]}`，原因为 `{decision["reason"]}`。本次没有发布或修改团队策略。',
    "", "## 方法和限制", "",
    "初次修改 workers 时基线遗漏 example.ini。实验者依据预先写好的 CONTRIBUTING.md 提供纠错，模型补齐修改，Meta Agent 根据两轮观测生成以下项目记忆。", "",
    "> "+patch["value"],"",
    "评分标准在生成候选前写入 suite.json。模型没有看到验收断言，两个版本使用相同工作区快照、模型、工具和预算。真实流式响应通过线程中的同步 HTTPS 传输后交给 SDK 解析。三个任务并发，每题两版本依次交替先后。每次运行新建独立工作区，不访问真实用户记忆。", "",
    "前三题考察同一条约定在不同配置键上的迁移，room_size 明确禁止改其他文件，readonly 与 repair 是控制任务。留出题与训练场景相近，不代表陌生仓库的综合能力。重复采样不能当成独立题目。", "",
    f"学习阶段两轮共 {seed:,} Token，Meta Agent 使用 {meta:,} Token。二者均未计入 A/B 总量。另有连通性探测。缓存命中率按所有请求返回的命中输入 Token 除以总输入计算。未清空服务端缓存，两版共享部分前缀。这不是冷启动基准，不能直接推算费用。", "",
    "## 复核文件", "",
    "[初次任务与纠错](seed.json) · [候选生成](proposal.json) · [冻结用例](suite.json) · [逐次结果](runs.jsonl) · [汇总](summary.json)"]
(OUT/"report.md").write_text("\n".join(lines)+"\n",encoding="utf8")
print(json.dumps(all_runs))

