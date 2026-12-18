# 官方评分维度 → v2 产物与证据映射

依据：题目 `task.md` 的评分表所列五项 100 分与 GitHub 公开链接附加 5 分（评分维度摘要亦见 [`docs/METHOD.md`](docs/METHOD.md)）。下面是**证据索引**，不是自评分或获奖声明。官方固定三案例的实际表现与增益由平台生成；v1 的正式结果为 attempt `168993` 的 `71.6667/100 partial`，v2 尚未评分。

| 官方维度与分值 | 官方考察点 | v2 对应实现/产物 | 可复核证据或边界 |
|---|---|---|---|
| 实际效果 40（完成度15） | 按字段结构和字典真正完成缺失、异常、重复、格式转换、质量报告 | `SKILL.md` 协议；`cleaning_core.py` 字典/规则发现；`cleaning_pipeline.py` 逐格分型、单位、范围、日期、冲突去重；`contract_adapter.py` 把合同字段转为真实值/文件 | `selftest.py` 端到端；`contract_selftest.py` 5/5；公开合成夹具 10/10 validator PASS；正式三案例待平台 |
| 实际效果 40（正确性15） | 不误填缺失/无效；真零；按指标量纲/范围；真实键去重；报告数字与表一致；可逆转换 | `cell_audit.jsonl` 逐格保留原值/动作；`transform_log.jsonl` 记录 Decimal 因子/偏移/公式；`quality_report.json` 行守恒；独立 `validate_output.py` 从账本/表重算 | v2 修复示例参考输出被误纳：7→6 行、0 伪冲突；`gain_benchmark.py` 的 6 个期望语义记录全部正确（基线值+单位 1/6、完整0/6）；未知单位/无效输入仍保守置空 |
| 实际效果 40（完整性5） | 覆盖五类处理、字段问题清单、记录 | `field_issues.csv`/报告每 `(group,field)`；原始快照；正文/数据/报告/代码副本/规则/manifest；支持合同别名与枚举 | validator 检查必要产物、合同字段、类型、枚举、路径存在、账本完整性；公开夹具 10/10 合同字段 resolved；实际隐藏完整性待官方 |
| 实际效果 40（可核验5） | 输入、规则、日志、输出能被独立复核/复跑 | `raw_snapshot/` 字节+SHA-256；`source_snapshot.json`/`raw_tables.json`；`rules_applied.json` 规则来源；`run_manifest.json` 输出哈希；合同声明的 `replay.py` 使用随结果代码副本重放并跑独立验证 | `selftest.py`、`validate_output.py` 27 项；两次运行 8 个数据产物逐字节一致；生成 `replay.py` 已在一份异构夹具输出上实际执行，exit0、重放自检27/27；不把合成结果当官方成绩 |
| 使用增益 25（质量15） | 相同输入/权限下，加载作品后相对基础 Agent 提升清洗质量与报告一致性 | 同输入本地诊断：`scripts/gain_benchmark.py`、`scripts/naive_baseline.py`、根 `gain_report.json`；Skill 结果与独立重算 | 透明朴素基线值+目标单位正确1/6、完整正确0/6；Skill 两项6/6；缺失/非法值保持null 0/3→3/3；QC真阳性0→1；报告不可用→27/27。仅一个7行合成小例，不能外推官方提升率 |
| 使用增益 25（效率5） | 减少人工改表、返工轮次、端到端耗时 | 固定 probe→run→validate；确定性计算与早期 partial 减少交互试错；`gain_report.json` 记实测时间与人工修正记录定义 | 合成小例需人工修正记录6→0；但最终报告 Skill 子进程墙钟约1.34–1.39s，朴素基线进程内约0.00016s，**本地小例更慢**，已如实记录。官方效率以平台同权限三案例重复对照为准 |
| 使用增益 25（可验证5） | 公平对照证明质量或效率改善 | 基线源码全文、同输入、独立语义期望、比较定义、原始时间/哈希/验证结果都在包内；评审可替换基线重算 | `python3 -B scripts/gain_benchmark.py` 重生成 `gain_report.json`；不冒称官方 base-agent，不把旧结果当新分，不隐藏不利墙钟 |
| 创新增益 15（新增能力5） | 形成基础方案不具备或难稳定的能力 | 字典/逐指标驱动动态策略；长表 metric 复合键/跨表；Decimal可逆单位与账本；独立报告对账；v2 通用合同/别名/枚举/真实产物适配 | `contract_selftest.py`；公开异构合成夹具10/10对比 v1 同组仅1/10 validator PASS（差异来自交付合同/输入防污染）；合成自证不代替官方案例 |
| 创新增益 15（方法改进5） | 缺失/异常/去重/格式/报告方法有实质改进 | 八态缺失与真零不混；声明 QC 动作 flag/null/cap/drop_row；同键冲突双侧值/待审/quarantine；CSV 有效位尾零；不静默猜；合同枚举只允许诚实映射 | `docs/METHOD.md`、脚本/测试；`SUBMISSION.md` 表格；不把其他仓库自设指标当官方标准 |
| 创新增益 15（创新证据5） | 证明创新相对已有方案的边界与价值 | v2 前后对照（真实示例缺陷修复、合同回归、公开夹具泛化）；`CHANGELOG.md`；公开竞品调研记录在 SUBMISSION，只作旁证 | 公开唯一披露官方分基线70.6667 partial；本 v1 71.6667 partial；不宣称已存在更高公开官方分，不用自评当官方分 |
| 可靠体验 10（调用易用3） | Agent 能正确触发，用户可完成清洗 | YAML frontmatter 的实际工作流说明；明确 run 命令、兼容包装兜底、输入输出/局限；`examples/minimal_case.json` 合成演示 | `selftest.py` 按真实入口运行；v2 修正示例目录污染，随包示例实际7→6；只依赖标准库、无需联网/个人文件 |
| 可靠体验 10（稳定性4） | 不同表结构/编码/规模/重复运行稳定 | 多编码/分隔符/包装探测；异常隔离/早期partial；确定性排序；离线规则；公开夹具多种表结构 | 本地 water/wide/GB18030/Base64/空表/冲突回归；两次数据产物哈希一致；未宣称覆盖任意规模/所有格式，内存/复杂表受限见 LIMITATIONS |
| 可靠体验 10（异常处置3） | 空表、全缺列、乱码、未知单位、键冲突、损坏/权限不足 | 显式 partial/error 产物、error_report/run.log；unknown unit/日期拒绝不猜；冲突待审/quarantine；坏材料记录；无法读文件给可读失败路径 | `selftest.py`/开发期回归 fault；独立验证不把失败写通过；合同部分只对可诚实映射项转ok，未知保留partial；权限不足行为依运行环境，不伪造成功 |
| 生态贡献 10（文档3） | 字段约定、依赖、配置、示例、适用范围、限制、维护齐全 | `SKILL.md`、`README.md`、`SUBMISSION.md`、`RUBRIC.md`、`docs/USAGE.md`/`METHOD.md`/`LIMITATIONS.md`/`CHANGELOG.md`、规则资源、示例 | 每文件明确合成/示意边界；路径与命令可离线跑；v2 变更与旧版隔离 |
| 生态贡献 10（复用4） | Skill/规则/脱敏样例/字典模板/脚本可复用 | 外置 `default_policy.json`/`unit_rules.json`（116单位+别名）；数据/指标规则发现；可复制代码副本；通用 contract_adapter、baseline/gain harness、replay模板 | 全部 UTF-8 文本，无硬编码正式答案/个人路径；`examples/profile.example.json` 可改；运行期只读输入；复用价值由官方评估 |
| 生态贡献 10（分享3） | 沉淀可分享案例、规则表、报告模板、经验 | 合成最小输入+示意输出；公开研究笔记在 SUBMISSION；透明记录 v1 官方分、v2 改动/限制；离线自测入口 | 不把他人源码复制入包；不冒称高分仓库或官方白板；v2 尚未得官方分 |
| GitHub 公开链接 +5 | 未登录可打开并找到本次作品 | `GITHUB_URL.txt` 第一行 v2 公开仓库、第二行 `SKILL.md`；提交包根即仓库根 | 推送后用匿名 raw/HTTP 实测；详见最终提交回执；若不可访问不得计分，本表不预填已得分 |

## 证据复跑

```bash
python3 -B scripts/selftest.py
python3 -B scripts/contract_selftest.py
python3 -B scripts/gain_benchmark.py
```

增益报告是本地合成诊断；官方完整原始日志不可由本账号访问，故不虚构分项分。若 v2 官方分未超过 v1，保留 v1 仓库与本地快照，可回退，不以削弱基线/夸大计时制造“提升”。
