# 流 A-deep — 深审（`/marshal deep` 本地工作区，或 `/marshal deep [<repo>] <PR#>`）

常规 `/marshal` 的对抗审是**单发/视角**(一个 lens 一个 agent 一 shot)。deep 把它换成
**闭包 → 假说枚举 → 逐假说证真/证伪**,买的是**严谨度**(触发优先、自我 refute、棘轮
先例接地),不是原始召回。**opt-in**,只给值得的 PR 跑。

## 何时用(否则走常规)
- high-tier / 共识面(state/receipt/logs_root、digest、序列化字节)/ econ 守恒 / 跨仓签名。
- 用户显式 `/marshal deep`。
- **成本**:实测 ~5–8× 常规(prove 扇出 × high-effort 是大头)。**用聚焦 lens 集(2–4),
  不是全扇出** —— PoC 证明 2-lens 已够撞 ground truth;全 11-lens(~4M)性价比差。

## 流程

### 1. 分级 + 聚焦 lens 选择(确定性)
- `cli classify --repo <r> --paths …` → tier / review_dimensions / security_hazards。
- `cli review-lenses --repo <r> --paths … --ratchet-top <N>` → `{base, hazards, ratchet, all}`
  (name+prompt)。`base` = tier 基集 + 路径触发(含 consensus-surface);`ratchet` = 从
  逃逸史投的 top-N 定向探针(见 `ratchet-flow.md` 背景)。**deep 取 `all`,但裁到 3–4 条
  风险最相关的**(base 里对症的 + 1–2 条 ratchet);若 `all` 少于 3 条，就用
  `review-orchestration.md` 的通用 correctness/spec/test-validity prompt 补到 3 条并标
  fallback。空逃逸史本身不算 degraded;别把全部 lens 都派。

### 2. 变更闭包(L1 共享前缀)

在已有基线索引的 Rust 试点（目前为 CBFS）中，context-builder 可按当前 diff 提出具体的源码问题。例如，检查某个函数的直接调用方时运行
`"$PY" -m marshal_core.cli impact-query --repo-root "$CHECKOUT" --scope "$COMPONENT" --head "$HEAD_SHA" --relation callers --symbol "$SYMBOL"`。
可用 `--path` 区分同名定义，删除的行为查 base SHA。`field-users` 接受产生返回值的函数名，`member --member "$FIELD"` 查找结构体或枚举的字段、所属变体及相邻属性。
`definition` 可定位 trait，`callers` 可查已解析的模块导入，以及由返回 `Self` 的固有工厂函数直接产生接收者的方法调用。一般变量接收者、宏、重导出和工作树改动仍需搜索源码。查询为空或被截断时核对对应版本，只把能回答当前问题的位置交给 reviewer。

调查已提交 Rust diff 的并发快照一致性时，可以运行
`"$PY" -m marshal_core.cli protocol-check --repo-root "$CHECKOUT" --scope "$COMPONENT" --base "$BASE_SHA" --head "$HEAD_SHA"`，其中 base 取此次比较的基线。
把相关的写入顺序和恢复读取位置交给 scout。若 `observed` 为 `both`，先查本次改动如何影响该顺序的可达性。确认锁的覆盖范围及混合版本的恢复后果，再向委员会提交意见。

若仓库已有恢复性质并提供可信的本地探针，可在隔离的测试环境运行
`"$PY" -m marshal_core.cli recovery-check --repo-root "$CHECKOUT" --base "$BASE_SHA" --head "$HEAD_SHA" --driver "$TRUSTED_DRIVER"`。
向委员会提供两端的控制结果、最短中断前缀及重启读数。只在 head 违反的性质优先核查本次回归，两端均违反的性质保留已有行为的归因。记录 `inconclusive` 的原因。

怀疑补丁漏改了另一处实现时，可运行 `"$PY" -m marshal_core.cli review-omissions --repo-root "$CHECKOUT" --base "$BASE_SHA" --head "$HEAD_SHA" --limit 3`。优先阅读候选的 head 行和发起变更处，核对两边是否受同一契约约束。历史共改次数用于选择阅读位置。只有能说明遗漏会造成什么行为差异时，才将该问题交给委员会。

若受审的可信 Python 仓库有可复用的写入器回归样本，可按 README 的 `behavior-replay` 命令分别运行 base 和 head。核对绑定的公共入口是否覆盖本次改动，再将新出现的行为差异、触发输入和实际调用位置交给委员会；导入失败单列。若默认入口漏过变更函数，可加 `--learn-bindings` 从此次修改的测试中提取调用方式。核对原例读回结果、新覆盖的函数和独立进程复测；若基线缺少入口，报告 head 上的观察，并保留版本归因的不确定性。 若已有可信 pytest 工作流产出的调用记录，可用 `--call-bank` 在两端重放同一组原始样本，并核对原例对照和独立进程复测。

若要核实对象构造顺序、渲染文本或异常时机，且两个版本的 Python 代码、测试及 conftest 均可信，可运行 `"$PY" -m marshal_core.cli assertion-replay --repo-root "$CHECKOUT" --base "$BASE_SHA" --head "$HEAD_SHA" --package "$PACKAGE" --tests "$TEST_DIR"`。若基线 CI 已保存测试执行图，可加 `--test-graph "$BASE_GRAPH" --limit 4`，从改动函数反查当时通过的具体用例。核对实际命中的变更行，再判断旧断言约束了什么。代码改动未触及测试时，也可用 `--test 文件::测试函数` 指定一条已有契约。优先核对 `prior_contract_changed` 的旧断言、变更行和复测结果，再由委员会判断兼容性是否受损。`head_contract_distinguishes` 可用于解释修复或新增能力。默认摘要可直接用于取证，参数化用例明细按需读取。

可信 Python TOML 写入器的变更可在执行图重放命令中加 `--generate toml`。对 `generated_checks.findings` 中的结果，核对基线原例、生成的操作、标准库读回差异和变更行，再判断该操作是否属于公共契约。

派一个 context-builder subagent:对每个改动 hunk 抽**其外层函式的完整函式体**(PR 读 head，
本地读当前工作树；Markdown/配置读完整所属章节,非 diff 片段)+ 1 跳呼叫方/被呼叫方 + 命中的 contract/不变量正文,组成一份
**中立**(不评判 bug)的 closure bundle,上限 ~1500 行(超了按 execution/storage 优先并
**显式记 truncation**,不静默截断)。这份 closure 是下面所有 scout/prove agent 的**共享
前缀**——同一份逐字复用命中 prompt cache(L1),把输入成本压回 prove 自身。

### 3. scout —— 假说枚举(medium effort,广而便宜)
按裁定的 lens 集**并行**派 scout agent,每个吃 `[closure + diff + lens.prompt]`,只**列
失败假说**(每 lens ≥6,含无聊的),不下判决。格式 `{title, claim: "if <状态/输入> then
<哪条不变量破>", where: file::fn|file:line, invariant_broken, priority 1–5}`。

试用“数据反例回放”时，若仓库已有可调用的契约检查，直接复用 claim 中的输入、选项和期望结果。只有实测能区分不同判断，而原意见缺少关键细节时，本轮 correctness scout 才补全例子，例如迭代器在哪一步被消费或应抛出哪个异常。每个 PR 最多回放 3 个输入。

### 3b. 完整性闸(barrier)—— 所有 lens 未齐,不进后续任何一步
派出的 scout **全部返回后**才做去重/prove/聚合/GateDecision。**绝不「先回先定」**:
scout 是并行的,最慢的 lens 往往载着**头条发现**(经验:审 CIP-36 时最慢的 spec-conformance
lens 花 428s 才回,而它抓的「未声明的白皮书宪法抵触」是整场最重的一类;若按先回 3 个就
出终审判决,会系统性漏掉最严重的问题)。规则:
- 显式记录**期望的 lens 集**(§1 裁定的那批),逐个核对是否都回了。
- 未齐就**等**;真等不到(某 lens 崩/超时)→ 该次 review **标 degraded(lens-incomplete)**,
  GateDecision verdict 至少 escalate,并**明说哪条 lens 缺席**——绝不把「少一路」当「审全了」。
- 这与流 A 的 `/code-review ultra` 拉不起就少一路显式标 degraded 是同一条纪律(barrier 而非
  first-N)。

### 4. 去重 + 上限(L2,唯一会爆的量卡在这)
跨 lens 按 where+claim 邻近去重;按 priority 砍到**每 lens ≤6、全局 ≤ ~18**。**若截断,
`log`/告诉用户丢了几条**(不静默)。
**注意 scout 间 priority 标度不可比**(不同 lens 各按自己的 1–5,有的 1=最高有的 5=最高)——
去重排序**按内容判严重度**,别直接信 scout 给的数字。

### 5. prove —— 逐假说证真/证伪(high effort,深度在此)
每条存活假说一个 fresh high-effort agent,吃 `[closure + diff + 假说]`,**必须**产出
**具体触发**(inputs/state → 错误输出/halt/fork)**或** refute(给出挡住它的守卫/前置/
设计事实)。追不到触发也排除不掉 → `uncertain`(degraded,保留待人看)。**demonstrated
> asserted:没有触发不得 confirm。**

在 Rust 索引试点回放中，prove 可以直接复用 scout 已提出的假说。补查前记下能区分两种结果的条件，补查后记录对应提交、源码行以及判断是否改变。仅定位到符号时记作“定位”，证真或证伪仍需说明源码怎样满足或排除触发条件。

对于附有数据反例的假说，由原定的 prove 审查员通过既有测试入口，把同一输入和选项作为数据送给 base 和 head，运行同一条契约检查。遇到 base 通过、head 失败，在新进程复测两端，记录输入、版本、违反的契约和可观察后果。两端通过只说明该输入没有复现。回放器无法表达输入时，保留原意见并标明原因。如果仓库已有能接收同一输入的入口，可用原例核实。模型提供的文本始终作为待处理的数据。

### 6. 聚合(复用已修的 ④)
把 prove 的 confirmed/uncertain 汇成 findings(带 file/line/dimension/severity/source),
过 `cli review-quorum --findings-json … [--proximity 10]` → `{escalate, confirmed,
advisory, dropped}`(proximity 聚类合并同一 bug 的多视角报点、单源中危浮为 advisory;
见 `review-orchestration.md`)。prove 已内建收敛,故此处主要做去重 + 分层。
- deep 的 confirmed/escalate **可跳过**二段对抗验证 gauntlet(prove 的触发已是证据);
  仍照 `review-orchestration.md` 把 advisory 列进报告、不送 gauntlet。

### 7. GateDecision(同流 A 第 5–7 步)
不变量 fail→block;高危 + 确认高 severity(**带触发**)→ escalate;跑不起来/超预算/
闭包建不成 → escalate+degraded;否则 pass。deep 的发现附**触发路径**,报告里带上。

## 杠杆(内建)
- **L1** 共享 closure 当缓存前缀;**L2** 假说去重 + 上限;**L3** 只对 high-tier/共识 PR 跑;
  **L4** effort 分层(scout medium、prove high)。综合把倍率从 ~8× 压向 ~4–5×。

## 降级不谎报
闭包建不成 / 任一步跑不起 / **任一 scout lens 未返回(§3b 完整性闸)** → 显式标 degraded
(注明缺哪步/哪条 lens),verdict 至少 escalate;闭包/scout 整体起不来则**回退常规流 A**。
**绝不假装跑过 deep,绝不在 lens 未齐时出终审判决。**

## 可选:测量化 harness
需确定性 + 实测 token 时,用归档的 Workflow 脚本 `harness/deep_review.js`
（scout→dedup/cap→prove,读 `args`={closure,diff,baseLenses,ratchetLenses,lensSubset,
caps}）。`budget.spent()` 给真实 token。PoC 复现见 `docs/superpowers/poc/2026-07-13-deep-review/`。
