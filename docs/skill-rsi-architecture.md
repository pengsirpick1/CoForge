# Skill-level RSI 架构

CoForge 的 RSI 只允许进化 Skill。Task Agent 的运行时、工具权限、评估器、评测集和发布控制器属于固定可信基座，不由 RSI 自动修改。

## 目标与边界

```text
固定基座
  Task Agent runtime
  Tool / Hook / Permission
  Evaluation Harness
  Grader and holdout policy
  Skill Release Controller

可进化对象
  user/project/global 层的 skill.* 策略
```

Skill 是结构化流程，不是权限声明。它只能提供适用条件、步骤、验证方式和限制，不能授权工具调用、改变系统提示词优先级、修改参数、绕过审批或直接改源码。

## 四个职责

### Trajectory Analyst

实现：[analyst.py](../coforge/evolution/analyst.py)

接口：

```python
class TrajectoryAnalyst:
    def __init__(self, client, model, usage): ...
    async def analyze(self, payload: str) -> dict: ...
```

输入由宿主预览并脱敏后的轨迹片段。输出是 JSON 标注或 `{"kind": "none"}`。它只负责观察行为、用户依据和可复用假设。

权限：只能读取宿主传入的 payload；没有 Workspace、Shell、MCP、评测集或发布 API；不能自行选择未授权轨迹，不能评估或写入 Skill。

### Skill Candidate Builder

实现：[candidate.py](../coforge/evolution/candidate.py)

接口：

```python
class SkillCandidateBuilder:
    def validate(self, annotation: dict) -> dict: ...
    def build(self, annotation: dict, *, base, old, evidence: list) -> dict: ...
```

它是纯校验和构造组件，不调用模型。它检查 `skill.*` 键、scope、原因、不确定性、结构化 Skill 字段、证据和版本基线，并创建 `local_draft`。

权限：不能访问工作区、运行评测或写入已发布版本，只能构造宿主随后审阅的候选对象。

### Skill Evaluator

实现：[evaluator.py](../coforge/evolution/evaluator.py) 和 [assessment.py](../coforge/evolution/assessment.py)

接口：

```python
class SkillEvaluator:
    def __init__(self, client, model, journal): ...
    async def evaluate(self, key: str, suite: str) -> dict: ...
```

评估器冻结 baseline/candidate 策略快照，在隔离工作区中运行开发集、回归集和留出集，比较正确性、稳定性、成本和阻塞情况。它把结果写入私有报告，并通过 `Journal.assessed()` 更新候选状态。

权限：可以读取冻结候选和评测集，可以创建临时评估工作区并运行 Task Agent；不能修改生产 Harness、评测断言或 holdout，也不能批准、发布或回滚候选。

### Skill Release Controller

实现：[controller.py](../coforge/evolution/controller.py) 和 [store.py](../coforge/evolution/store.py)

接口：

```python
class SkillReleaseController:
    def approve(self, key: str, *, members=None, expected=None): ...
    def reject(self, key: str, reason: str): ...
    def rollback(self, target: int, *, expected: int): ...
```

它不生成候选，也不重新解释评估结果，只执行版本链规定的审核、拒绝和回滚。项目和全局范围仍然需要独立成员确认及相应发布权限。

## 数据流

```mermaid
flowchart LR
    T[Task Agent] --> L[Transcript and Ledger]
    L --> P[Host-selected preview]
    P --> A[Trajectory Analyst]
    A --> N[Annotation JSON]
    N --> B[Skill Candidate Builder]
    B --> D[Local or shared draft]
    D --> F[Baseline/Candidate freeze]
    F --> E[Skill Evaluator]
    E --> R[Evaluation report]
    R --> H[Human or authorized reviewer]
    H --> C[Skill Release Controller]
    C --> V[Versioned Skill journal]
    V --> S[Harness activation boundary]
    S --> T
```

关键数据规则：

1. 原始 transcript 只在宿主选择和脱敏后进入 Analyst。
2. Analyst 输出的是假设和标注，不是发布命令。
3. Candidate Builder 必须保留 evidence、base 和 old，不能接受模型自填的评估结论。
4. Evaluator 读取冻结版本和独立 suite，不读取 Analyst 的未验证判断作为分数。
5. Release Controller 只接受 Journal 中已有候选和独立评估结果。
6. Holdout 的具体内容不能流入 Analyst 或 Candidate Builder。
7. 发布后的 Skill 需要通过 Harness 的新会话或成功 L5 边界才激活。

## 状态转换

```text
annotation -> confirmed annotation -> local_draft / proposed
  -> review / inconclusive / failed -> published / rejected
  -> active after activation boundary
```

`completed` 只表示 Task Agent 循环结束，不代表 Skill 有效。Skill 是否有效由独立评估报告、回归结果、留出表现和人工审核共同决定。

## 为什么不让 Meta Agent 拥有完整工具

当前 RSI 目标是 Skill 进化。分析器需要的是可信轨迹证据和现有 Skill catalog，而不是再次执行编码任务。给它 Workspace、Shell 或 MCP 会扩大数据泄漏面，也会让候选生成和任务执行纠缠在一起。

如果未来需要自动设计评测集或生成候选实验，可以新增独立 Optimizer，但它仍然只能写隔离 candidate 目录，不能修改 grader、holdout 或发布状态。当前版本保持分析、评估和发布三条权限边界独立。

## 测试边界

- `tests/test_evolution_roles.py` 验证 Candidate Builder 和 Release Controller 的职责契约。
- `tests/test_evolution.py` 验证端到端 Skill 提案、评估、批准、拒绝、回滚和权限边界。
- `tests/test_learning.py` 验证分析取消、提醒释放和后台任务生命周期。
- `tests/test_evaluation.py` 验证独立重放、holdout 隔离、成本和回归判定。
