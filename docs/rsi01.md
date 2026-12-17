# RSI 01 · 第一次真实 DeepSeek 项目记忆实验

2026-12-17，CoForge V5.1，模型 `deepseek-v4-pro`。本次验证一条明确的项目约定能否从纠错反馈迁移到新配置项。**候选在这组任务上通过 18/18，基线通过 9/18。两版均没有同一题时而成功、时而失败的情况。** 样本只有六个合成任务，其中三个考察同一约定。结果支持局部迁移，无法证明通用编程能力或长期效率提高。

## 从错误到候选

1. [实验脚本](../experiments/rsi01/run.py) 创建独立文件工作区。CONTRIBUTING.md 要求修改 defaults.ini 的默认值时同步 example.ini 对应项，保留其他行，用户明确的例外优先。
2. 基线把 workers 从 2 改成 5，示例文件仍为 2。实验者根据预设规范明确纠错，模型随后补齐。见[两轮输入、回复及文件状态](../experiments/rsi01/seed.json)。
3. Meta Agent 依据最近两轮观测生成[项目级候选](../experiments/rsi01/proposal.json)，键为 `memory.project_sync_defaults_to_example`。它要求更新同名项并保留其他行。实验脚本将其编码为[候选快照](../experiments/rsi01/candidate.json)，没有改写提案正文。
4. 实验直接加载候选测试效果。没有向 Hub 提交，也没有经过 Mentor 审批或生产发布。评估器返回 `review / quality_gain`，含义是具备人工复核价值。

## 比较方法与结果

[六个用例及验收断言](../experiments/rsi01/suite.json) 在候选生成前冻结。每版每题重复三次，每次独立工作区，最多六步，输出上限 512 Token。三个任务并行，每题两版交替先后。对照阶段 36 次试验，145 次主循环请求，全都返回用量。

| 指标 | 基线 | 候选 |
|---|---:|---:|
| 总通过次数 | 9/18 | 18/18 |
| 开发集 / 回归集 / 留出集 | 0/3、6/6、3/9 | 3/3、6/6、9/9 |
| 三次均成功 / 三次均失败 / 结果不一致的题数 | 3 / 3 / 0 | 6 / 0 / 0 |
| 模型请求 / 工具调用 | 75 / 57 | 70 / 76 |
| 输入 / 输出 Token | 94,188 / 3,994 | 93,072 / 4,784 |
| 总 Token | 98,182 | 97,856 |
| 命中 / 未命中输入 Token | 84,736 / 9,452 | 86,528 / 6,544 |
| 加权前缀命中率 | 89.96% | 92.97% |
| 单次耗时中位数 | 5.96 秒 | 6.21 秒 |

- retry_limit、timeout_ms、video_mode 三题从每题 0/3 变为 3/3。room_size 明确禁止同步，另有只读查询和 Python 加法修复，两版都通过。留出题与学习场景相近，重复三次不等于三个不同问题。
- 总用量少 326 Token，约 0.33%。加法修复题平均用量反而从 3,773 升至 5,850。平均每次成功开销按总 Token 除以成功次数计算，会受成功率影响，不能据此断言同一工作量消耗减半。
- 缓存采用命中输入之和除以输入之和。按未舍入数值计算增加约 3.00 个百分点。两版可能共用已预热的服务端前缀，没有控制冷启动。网络等待计入耗时。学习阶段两轮 11,747 Token，外循环 975 Token，均另计。
- 当时异步连接不稳定，实验脚本使用线程内同步 HTTPS 传输后交由 SDK 解析。生产请求路径未改。失败的连接探测不进入任务评分。

## 只读复核

优先查看[自动生成的逐题报告](../experiments/rsi01/report.md)、[汇总 JSON](../experiments/rsi01/summary.json)和[逐次记录](../experiments/rsi01/runs.jsonl)。在 CoForge 目录可用以下 PowerShell 命令只读核对总量。

```powershell
$rows = Get-Content .\experiments\rsi01\runs.jsonl -Encoding utf8 | ConvertFrom-Json
$rows | Group-Object arm | ForEach-Object {
    $usage = $_.Group.usage
    $inputs = ($usage | Measure-Object inputs -Sum).Sum
    $outputs = ($usage | Measure-Object outputs -Sum).Sum
    $hits = ($usage | Measure-Object hits -Sum).Sum
    [pscustomobject]@{
        Arm = $_.Name
        Trials = $_.Count
        Passed = @($_.Group | Where-Object passed).Count
        Tokens = $inputs + $outputs
        HitRate = "{0:P2}" -f ($hits / $inputs)
    }
}
```

[汇总脚本](../experiments/rsi01/report.py) 会校验实验指纹和配对完整性，并重写 summary.json 与 report.md。仅阅读时不要运行它。run.py 的 seed 与 compare 会访问真实 API；seed 使用排他创建，compare 会跳过已有记录。后续实验应使用独立目录、编号与新留出题，保留本次原始证据。
