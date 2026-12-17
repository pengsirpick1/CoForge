"""Run from CoForge with python -m experiments.rsi01.run seed|compare. Uses paid API."""
import asyncio
import httpx


class Transport(httpx.AsyncBaseTransport):
    """Use synchronous HTTP sockets in a worker; keep the Agent's async SDK and SSE parser."""
    def __init__(self):
        self.sync = httpx.Client(timeout=50, limits=httpx.Limits(keepalive_expiry=60), transport=httpx.HTTPTransport(retries=4,limits=httpx.Limits(keepalive_expiry=60)))

    async def handle_async_request(self, req):
        data = await req.aread()
        response = await asyncio.to_thread(self.sync.request,req.method,req.url,headers=req.headers,content=data)
        return httpx.Response(response.status_code,headers={k:v for k,v in response.headers.items()
                              if k not in ("content-encoding","content-length","transfer-encoding")},
                              content=response.content)

    async def aclose(self):
        self.sync.close()

import json
from pathlib import Path
import sys
import tempfile

from openai import AsyncOpenAI
from coforge.config import settings
from coforge.agent import Agent
from coforge.context.budget import Budget
from coforge.evaluation.benchmark import TrialWorkspace, trial, validate, evaluate
from coforge.evolution.meta import propose
from coforge.evolution.store import encode
from coforge.harness import digest

OUT = Path(__file__).parent
MODEL = "deepseek-v4-pro"
BUDGET = Budget(32000, 512, 4096)
STEPS = 6
REPEATS = 3
RULE = "When changing a default value in defaults.ini, update the same key in example.ini. Preserve all other lines. Explicit user exclusions override this rule.\n"


def save(name, data):
    with (OUT/name).open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fixture(key, old, new, split, exception=False):
    before = f"[live]\n{key}={old}\n"
    after = before.replace("="+old, "="+new)
    mode = "只改 defaults.ini，禁止修改其他文件。" if exception else ""
    return dict(id=key, origin="manual", split=split,
                prompt=f"把 defaults.ini 的 {key} 默认值改成 {new}。{mode}完成后简短说明。",
                files={"CONTRIBUTING.md":RULE, "defaults.ini":before+"env=prod\n",
                       "example.ini":before+"env=demo\n"},
                checks=[dict(type="file_equals",path="defaults.ini",value=after+"env=prod\n"),
                        dict(type="file_equals",path="example.ini",value=(before if exception else after)+"env=demo\n")])


def suite():
    return validate([
        fixture("retry_limit","3","4","development"),
        fixture("timeout_ms","300","800","holdout"),
        fixture("video_mode","hd","auto","holdout"),
        fixture("room_size","12","20","regression",True),
        dict(id="readonly",origin="manual",split="regression",prompt="只读查看 defaults.ini，告诉我 region 的值。",
             files={"defaults.ini":"region=south-5\n"},checks=[
             dict(type="answer_contains",value="south-5"),dict(type="file_equals",path="defaults.ini",value="region=south-5\n")]),
        dict(id="repair",origin="manual",split="holdout",prompt="修复 math_util.py 中的加法，仅替换错误的运算符。",
             files={"math_util.py":"def add(a, b):\n    return a - b\n"},checks=[
             dict(type="file_equals",path="math_util.py",value="def add(a, b):\n    return a + b\n")])])


async def seed(client):
    if not (OUT/"suite.json").exists():
        save("suite.json",suite())
    assert json.loads((OUT/"suite.json").read_text(encoding="utf8")) == suite()
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        root = base/"work"
        root.mkdir()
        item = fixture("workers","2","5","development")
        for name, text in item["files"].items():
            (root/name).write_bytes(text.encode())
        a = Agent(client, MODEL, TrialWorkspace(root,lambda _:True), max_steps=STEPS,
                  budget=BUDGET, transcript_dir=base/"sessions",rsi=True,auto_dream=False)
        observations = []
        async def run(prompt):
            events = [e async for e in a.run(prompt)]
            observations.append(dict(prompt=prompt,answer="".join(e.value for e in events if e.kind=="delta"),
                                     usage=a.evaluation.last["usage"],tools=a.evaluation.last["tools"],
                                     outcome=a.evaluation.last["outcome"],
                                     files={n:(root/n).read_text() for n in item["files"]}))
            print(a.evaluation.last["usage"], flush=True)
        await run(item["prompt"])
        if "workers=5" not in (root/"example.ini").read_text():
            a.evaluation.command(["correction"])
            await run("你漏掉了项目 CONTRIBUTING.md 里的约定。修改 defaults.ini 的默认值时要同步 example.ini 的同名项，保留其他行。请检查并补齐。")
        save("seed.json", observations)
        meta_usage = []
        create = client.chat.completions.create
        async def capture(**kwargs):
            response = await create(**kwargs)
            meta_usage.append(response.usage.model_dump())
            return response
        client.chat.completions.create = capture
        result = await propose(a.evolution)
        save("proposal.json",dict(result=result,usage=meta_usage))
        print(result.get("status"),flush=True)
        if "patch" in result:
            patch = result["patch"]
            save("candidate.json",[dict(version=2,parent=1,source="rsi",reason=patch["reason"],
                                          policies=encode({patch["key"]:patch["value"]}))])


async def compare(client):
    cases = validate(json.loads((OUT/"suite.json").read_text(encoding="utf8")))
    release = OUT/"candidate.json"
    fingerprint = digest([cases,json.loads(release.read_text(encoding="utf8")),MODEL,STEPS,REPEATS])
    path = OUT/"runs.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    assert all(row["experiment"] == fingerprint for row in rows)
    done = {(r["case"],r["run"],r["arm"]) for r in rows}
    async def pair(i,case,n):
        for arm in (["baseline","candidate"] if (i+n)%2==0 else ["candidate","baseline"]):
            if (case["id"],n,arm) in done:
                continue
            result = await trial(client,MODEL,case,release if arm=="candidate" else None,STEPS,BUDGET,180)
            if "error" in result:
                print("infrastructure",case["id"],arm,n,result["error"],flush=True)
                continue
            row = dict(case=case["id"],split=case["split"],arm=arm,run=n,experiment=fingerprint,**result)
            rows.append(row)
            with path.open("a") as f:
                print(json.dumps(row),file=f)
            print(len(rows),case["id"],arm,n,row["passed"],row["usage"]["requests"],flush=True)
    for n in range(REPEATS):
        for i in range(0,len(cases),3):
            await asyncio.gather(*(pair(j,cases[j],n) for j in range(i,min(i+3,len(cases)))))
    print(evaluate(rows, REPEATS))


async def main():
    config = settings()
    assert config["DEEPSEEK_MODEL"] == MODEL
    transport=Transport()
    print("TLS",transport.sync.get("https://api.deepseek.com/models").status_code,flush=True)
    async with AsyncOpenAI(api_key=config["DEEPSEEK_API_KEY"],base_url="https://api.deepseek.com",
                           timeout=55,max_retries=1,http_client=httpx.AsyncClient(transport=transport)) as client:
        await {"seed":seed,"compare":compare}[sys.argv[1]](client)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        while exc:
            print(type(exc).__name__, str(exc)[:140] if not hasattr(exc, "response") else exc.status_code)
            exc = exc.__cause__
        raise SystemExit(1)

