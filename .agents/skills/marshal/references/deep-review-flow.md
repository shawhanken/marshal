# 流 A-deep — Codex 深审（$marshal deep）

常规审查是每个 lens 一次检查；deep 将它替换为“变更闭包 → scout 假说 → prove 证真/证伪”。它购买的是严谨度，不是无上限召回，只对 high-tier、共识面、经济守恒、跨仓签名或用户显式要求的改动使用。

## 1. 分级与 lens 选择

- cli classify --repo <r> --paths … 得到 tier、review_dimensions、security_hazards。
- cli review-lenses --repo <r> --paths … --ratchet-top <N> 得到 base、hazards、ratchet、all。
- 从 all 中选 3–4 个与风险最相关的 lens：对症的 base + 1–2 个 ratchet。若 all 少于 3 个，用 review-orchestration 中的通用 correctness、spec、test-validity prompt 补到 3 个并标为 fallback；空逃逸史只表示没有历史探针，不是 degraded。不要全量扇出。

## 2. 构造变更闭包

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

派一个 context-builder subagent。对每个改动 hunk 收集 PR head（本地模式则当前工作树）的完整外层函数；Markdown/配置等非代码文件收集完整所属章节；再加 1 跳调用方/被调用方，以及命中的 contract 和 invariant 正文，形成中立、不预判 bug 的 closure bundle。

- 上限约 1500 行；超出时按执行、存储和共识风险优先。
- 任何截断都必须显式记录。
- 后续 scout/prove 使用同一份闭包，避免各自读取不同版本。

## 3. Scout 假说枚举

按选定 lens 并行派出 medium-effort subagent。每个 agent 只枚举失败假说，不做最终判断：

    {title, claim, where, invariant_broken, priority}

claim 必须采用“if <状态/输入> then <不变量如何破坏>”的可检查形式。每个 lens 至少给出 6 条，包括看似无聊的边界条件。

试用“数据反例回放”时，若仓库已有可调用的契约检查，直接复用 claim 中的输入、选项和期望结果。只有实测能区分不同判断，而原意见缺少关键细节时，本轮 correctness scout 才补全例子，例如迭代器在哪一步被消费或应抛出哪个异常。每个 PR 最多回放 3 个输入。

## 4. 完整性闸

所有预定 scout lens 返回后才允许去重和 prove。不得按“先回的前 N 个”提前收敛。

- lens 崩溃或超时：标 degraded(lens-incomplete)，列出缺席 lens，GateDecision 至少 escalate。
- 当前会话没有并行 subagent 能力时，可顺序执行同一组 lens；不能省略。

## 5. 去重与上限

跨 lens 按 where + claim 邻近去重。每个 lens 最多保留 6 条，全局最多约 18 条。若截断，记录原始数、保留数和丢弃数。不同 scout 的 priority 标度不可直接比较，排序应回到具体风险内容。

## 6. Prove 证真/证伪

每条存活假说交给一个 fresh high-effort subagent。它必须返回：

- confirmed：给出具体 inputs/state → wrong output/halt/fork 触发路径。
- refuted：给出实际挡住路径的 guard、前置条件或设计事实。
- uncertain：既构造不出触发，也无法排除；保留并标 degraded。

没有具体触发不得 confirm。demonstrated > asserted。

对于附有数据反例的假说，由原定的 prove 审查员通过既有测试入口，把同一输入和选项作为数据送给 base 和 head，运行同一条契约检查。遇到 base 通过、head 失败，在新进程复测两端，记录输入、版本、违反的契约和可观察后果。两端通过只说明该输入没有复现。回放器无法表达输入时，保留原意见并标明原因。如果仓库已有能接收同一输入的入口，可用原例核实。模型提供的文本始终作为待处理的数据。

在 Rust 索引试点回放中，prove 可以直接复用 scout 已提出的假说。补查前记下能区分两种结果的条件，补查后记录对应提交、源码行以及判断是否改变。仅定位到符号时记作“定位”，证真或证伪仍需说明源码怎样满足或排除触发条件。

## 7. 聚合与判决

将 confirmed/uncertain 转为结构化 findings，运行：

    "$PY" -m marshal_core.cli review-quorum --findings-json '<findings>' --proximity 10

prove 已内建证伪，所以 confirmed/escalate 可以跳过常规二段 skeptic；advisory 仍需列出。

GateDecision 与流 A 相同：不变量 fail → block；确认的 high finding → escalate；闭包、lens 或 prove 不完整 → escalate + degraded；否则 pass。报告中的 confirmed finding 必须附触发路径。

## 降级纪律

闭包建不成、任何预定 lens 未返回、prove 超预算或工具失败时，明确标记 degraded 和缺失步骤。整体 deep 无法运行时回退常规流 A，但不得声称已经完成 deep review。
