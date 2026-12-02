# ③ 对抗式 review 编排

## 视角 = tier 基集 ∪ 路径触发(classify 已给 review_dimensions,直接照单派)
tier 定**基集**(有序前缀):
- high: correctness, spec, cross-repo, security, econ, determinism(全 6)
- mid: correctness, spec, cross-repo(前 3)
- low: correctness(1)

**路径触发视角**(命中 diff 路径子串即并入,不看 tier;补基集会漏的横切面):
- `consensus-surface`:碰 receipt/`_root`/digest/event/logs/extra_data → 问"是否变更进入共识哈希的字节(state/receipt/logs_root、block digest)、是否 flag-day"。**专治 mid 档改到 receipt/事件组装却拿不到共识面**(否则静默分叉类改动没人问)。
- `test-validity`:碰测试文件(`/tests/`、`test_`、`_test.`、`tests.rs`)→ 对 PR 自带测试做心智 mutation,查 false-green / 只覆盖部分形态。

纯附加、去重,绝不删基集视角(只增覆盖不减)。availability/DoS 暂折进 `security` prompt(资源无界→单笔放大停机),待有干净路径触发器再拆独立视角。这些都是 pack 数据(`REVIEW_DIMENSIONS` + `PATH_REVIEW_DIMENSIONS`),core 只收 `review_dimensions` 名单——换 pack 即换视角集。

## 原则
1. **对抗式而非背书式**:prompt 是"找出这个改动会怎样出错/违反哪条 CIP 不变量",默认怀疑。
2. **防相关性盲区**:视角互异;靠分歧和 quorum 标问题。高危发现即便 review 全绿也保留 escalate。
3. **结构化输出**:每条发现带 {dimension, severity(low/mid/high), confidence, location}。

## spec 视角:JIT 读取被引用的规格正文
「spec」视角不能空喊"是否偏离 CIP 意图"——要把被引用 CIP/白皮书的**正文**读进来当依据:
1. 收集本次改动相关的 `spec_ref`(来自命中的不变量/契约的 `spec_ref`,或 PR 关联的 CIP label)。
2. 对每个 ref 调 `"$PY" -m marshal_core.cli spec-source --ref <CIP-N|WP>` → 得 `{repo, path_glob}`;`source` 为 null 的(如 C-1/M-B)无正文源,跳过。
3. 把 glob 落到工作区:`<workspace>/<repo>/<path_glob>`(Cowboy 规格源在 `cowboy` 仓库,本地 `/home/ubuntu/workspace/cowboy`;远端 github.com/cowboyinc/cowboy `docs/{cips,whitepaper}`)。`ls`/glob 命中后**读该文件**,喂给 spec 视角的 agent。
4. 读不到(本地无 cowboy clone / glob 未命中)→ spec 视角**标 degraded**,别假装比对过。

## 跨仓调用的既有测试

审 Python 公共接口时，若已有可信下游 checkout 和覆盖该接口的 pytest 用例，可按 README 的 `assertion-replay --consumer-root … --consumer-rev … --consumer-package … --test …` 在两个上游版本执行同一断言。按部署版本固定下游提交，有成功与拒绝输入两种契约时各取一例。给 cross-repo 视角附上稳定失败的断言、下游调用位置和经过的上游变更行。核对支持版本及迁移约定后再定性，缺依赖或两端原本都失败的情况单列。

## 执行(多视角 fan-out → quorum 收敛)
1. 按 `review_dimensions` **并行派出每视角一个 subagent**(各自默认怀疑、独立、视角互异;可用不同模型增大多样性)。每个 agent 返回结构化发现:`{file, line, dimension, severity(low|mid|high), source:<lens名>, title}`。
2. 把所有发现汇成 JSON,过 quorum 聚合器:
   ```
   "$PY" -m marshal_core.cli review-quorum --findings-json '<findings>' [--quorum 2] [--proximity 10]
   ```
   → `{groups, escalate, confirmed, advisory, dropped, review_verdict}`。计票**按 file+行邻近聚类**(同文件内相邻发现行距 ≤`proximity` 即并入一组,dimension 不进键)——**修复旧 `file:line:dimension` 精确键的漏检**:同一 bug 被不同视角报在略不同行/不同 dimension 时旧键永不合并、confirmed 恒 0,真阳性全靠「高危→escalate」逃生、单源中危被当噪声杀。规则:**任一高危→escalate(终审归人,哪怕单视角)**;不同视角数达 quorum→confirmed;**单源中危→advisory(浮出为建议,不丢)**;单源低危→当噪声丢弃。
   - **advisory 必须在报告里列出**(单视角未达 quorum 的中危观察),它是给人看的线索,不阻断、**不进下面第 3 步的对抗验证 gauntlet**(skeptic 会再把它杀掉,违背「不丢真阳性」初衷)。over-merge(proximity 太大把不同 bug 并一坨)比 under-merge 更糟;默认 10 偏保守,组内保留全部 titles 故不丢信息。
3. **复核已提出的发现。** 从 quorum 输出的 `confirmed` 和 `escalate` 固定本轮 `claims` 清单，每项保留原 `key` 和 `severity`。每位复核员使用 `refute-lenses --count <N>` 分配的视角和同一个被审版本，独立返回 `{key, refuted:bool, reason, lens}`。
   - 常规三人委员会先并行派 `reachability` 和 `stale-basis`，各自复核整份清单。用下列命令检查两份完整选票。`disputed_keys` 非空时，将这些主张及其原始证据一次交给 `intended-design` 独立复核。前两人的选票和意见对第三人保密。
     ```sh
     "$PY" -m marshal_core.cli review-tiebreak --keys-json '<claims 中依次列出的 key>' --ballots-json '<前两份实名选票>'
     "$PY" -m marshal_core.cli review-verify --panel-json '{"claims":<原清单>,"ballots":<按 lens 组织的实收选票>}'
     ```
   - 两票同向即取得三席多数。第三票超时或只返回部分分歧项时，将实收选票交给 `--panel-json`。已达多数的项照常裁决，仍为一比一的项列入 `unverified`，报告逐条列出，prove 标 degraded，门禁至少 escalate。若前两份票缺项或选票校验失败，先重取缺失或错误的选票；仍失败则保留送审清单待核，报告 degraded。
   - 用户指定其他人数或要求全员同时复核时，按计划并行收齐各席选票，使用 `review-verify --votes-json`。计划内有人缺席时按 degraded 处理。
   - 三人按分歧补票时，审前的 expected lenses 登记无条件派发的首轮发现视角。prove 阶段保存固定的送审清单、`disputed_keys` 与实际补票结果。审前已列为必到的复核员都要按原计划派发。

   （⑧ review trace，默认启用）审前用 `review-run-open --change-ref <sha> ... --expected-lenses-json '[...]' --expected-commands-json '[...]' --expected-external-scans-json '[...]'` 保存 `run_id` 和不可变的审计计划；上面 `review-verify` 追加 `--run-id <id> --findings-json '[{key,title,claim,location,lens},…]'` 落库。用户终审必须在 close 之前用 `finding-verdict` 补录；关闭后的 run（包括 finding verdict）不可再写入。
   审计完成后用 `review-run-close --run-id <id> --status complete|degraded --evidence-json <manifest>` 关闭 trace，并用 `review-run-show --run-id <id>` 回读。manifest 至少记录 head/base/tree、platform/worktree/toolchain/context_ref、closure/scout/prove/invariant 状态、计划内 expected/returned/missing lenses、计划内命令和外部扫描状态。
   `complete` 只允许所有步骤、计划内命令、预定 lens 和外部扫描都已完成；缺失 lens、失败或不可用资源必须 `degraded`。外部扫描 `unavailable`/`degraded` 时省略 `findings`（或置 null），绝不能写成 `findings: 0`；只有实际完成的扫描才可记录整数 findings。两种 close 状态都必须使用 closure/scout/prove/invariant 四阶段和 open 时的计划；complete 还必须有 40/64 位十六进制 head/base/tree SHA、完整复现字段、argv/整数 exit_code/log_ref；pass 必须 exit 0 且无失败测试；关闭后不得重新写入。
5. 也可叠加 `/code-review ultra`(云端多 agent)作为额外一路视角喂进 quorum;它需人触发/计费,**skill 自己拉不起**——拉不到就少一路并**显式标 degraded**,绝不假装跑过。
- 如存活的高 severity 发现落在**已合并代码**,提议转流 C(棘轮)。

## 实验选项：按独立主张复核

回放冻结意见时，可以为每条可独立证伪的意见加上唯一字符串 `id` 和完整 `claim`。核对触发条件、出错的操作和后果，将三者一致的意见列在同一组。每组第一个 ID 指向能独立表达该主张的原文。难以判断等价时分别保留。

    "$PY" -m marshal_core.cli review-claims --findings-json '<findings>' --groups-json '[["f2","f1"],["f3"]]'

按输出的 `route` 派发。对每个 `verify` 的 `key`，各复核视角仅对代表原文投一票，所有定位均可作证据。用 `review-verify` 裁决，核对返回结果覆盖全部送审 key。报告中保留通过的代表原文，单列 `advisory`、缺票或仍存疑的项。若试验要判断受支持环境中的回归，各视角应回答同一个问题，并用被审版本的源码或契约说明触发条件是否受支持。
