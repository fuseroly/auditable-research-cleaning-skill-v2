# 科研数据清洗与处理 —— 提交说明

作品名：**Auditable Research Cleaning Skill**（`weekly-skill`，版本 `2.0.0`）

入口：[`SKILL.md`](SKILL.md) · 评分维度映射：[`RUBRIC.md`](RUBRIC.md) · 包内合成增益证据：[`gain_report.json`](gain_report.json)

公开仓库：<https://github.com/fuseroly/auditable-research-cleaning-skill-v2>（作品位于仓库根目录；另见 `GITHUB_URL.txt`）。

## 好任务

**真实问题。** 科研汇总表从论文转到可用数据之前，常经历多次转录：表头/单位乱码、分号与小数点逗号、未加引号的千分位、`-999/NA/<LOD/未检出/未检测/真空缺/真零`混写、同一指标单位一处 `mg/L` 一处 `µg/mL`、同一样品在不同批次/表重复出现、日期/有效位在文本转换中丢失，最后质量报告的数字又和清洗表对不上。直接套通用脚本的典型后果是：不读字典、按均值填补、把“未检出”当 0、只删完全重复、误把不同批次或指标合并、未知单位静默错换、报告无法复核。

**为什么值得做。** 题目组织方 revision2 的实际输入是已发表汇总表的转录，并带明确注入的存储/编码故障、字典、逐指标单位/QC 规则和清洗工单。题目要求不推断总体、不填补缺失/无效源值，综合三个固定案例实际表现与提交材料评分。官方评分维度为实际效果 40、使用增益 25、创新增益 15、可靠体验 10、生态贡献 10，公开 GitHub 链接另有最高 5 分。本作品围绕这些官方维度设计，而不是写死某一位参赛者假设的字段。

## 好作品

### 怎么用

平台把本作品安装到 `/skills/weekly-skill`，对每个固定案例执行同一协议：

```bash
mkdir -p /app/work /app/output
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py probe \
  --input /input/case.json --out /app/work
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py run \
  --input /input/case.json --out /app/output --work /app/work
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/validate_output.py \
  --output-dir /app/output
```

`probe` 只读列出实际表/列/样例、字段规格、工单与 `output_contract`；Agent 按 SKILL 检查 `/app/work/case_probe.json`。识别不全时用 `--profile /app/work/profile.json` 补已核实规则，或在 `/app/work` 写仅重排布局、不改 raw 的适配器。`run` 一条命令完成清洗、报告、审计和交付；`validate_output.py` 独立重算。最终输出在 `/app/output`；是否 `complete/partial` 以实际 `result.json.status`、`uncertainty`、`output_contract_status` 和 `self_check.json` 为准。

### 关键流程与 v2 改进

1. **只读盘点与防参考输出污染（v2 修复）**：解析 case 内嵌或同目录的文本表、字典与规则；保留原字节 SHA-256。v1 在运行随包示例时会把相邻的示意输出误当额外源表；v2 通过文件名/结果对象双重识别，Reference/Expected/Golden/Example 输出、模板/profile 示例不进入源表也不进入原始快照，示例恢复为 **7 行输入→6 行保留、2 次单位换算、1 个声明 QC 越界、0 伪冲突**。
2. **编码/分隔符/格式修复**：UTF-8/BOM/无 BOM UTF-16/GB18030/CP1252/Latin-1 回退；常见 mojibake 仅在改善评分时修复；多分隔符、Markdown 表、标题前言行/脚注/重复表头、无歧义未引号千分位；ragged 行保留为问题。数值支持小数逗号/点、全角、科学计数、`×10⁻³`、`±`、内嵌单位；日期支持显式格式/顺序/Excel 序列/声明时区，歧义不猜。
3. **字段/指标语义**：从字典、逐指标规则、工单或 profile 得字段类型/角色、目标/源单位、允许单位与显式因子、开闭物理/QC 界、异常动作、缺失码/哨兵、精度；保留规则来源路径。
4. **五类处理共用同一账本**：缺失分型与真零；越界按声明 `flag/null/cap/drop_row`；单位 Decimal 精确换算和逆映射；重复按复合键、长表 metric、跨同模式表规范化识别，冲突双侧值/待审/quarantine 与备注差异分开；质量报告由实际单元格状态/最终表产生。
5. **真对账与可复跑**：独立验证器不信任报告，核对行守恒、CSV↔JSON↔账本、有效位尾零、缺失不填补、真零、Decimal 单位方程、重复成员/去向、manifest SHA-256。v2 通常检查 **27 项**，新增合同枚举词表与字符串产物路径存在性；源数据产物重跑字节一致。
6. **通用契约适配（v2 新增）**：`contract_adapter.py` 识别简单映射、`fields:[{name,type,enum}]`、字段名数组、JSON Schema（properties/$defs/$ref/anyOf/oneOf/allOf/enum）、嵌套 `artifacts` 与 `files` 字面量路径。把 `main/cleaned_records -> cleaned.csv`、`quality_summary/qc -> quality_report.json`、`audit_trail -> cell_audit.jsonl`、`change_log/decisions -> transform_log.jsonl`、`rules_manifest -> rules_applied.json` 等按类型投影为真实值；合同点名 `cells.csv/selected.tsv/lineage.csv/groups.json/qc.json/report.md/replay.py` 时写出真实同名文件。内部 `complete` 可按合同词表映射为 `ok/success`；内部 `partial` 只能映射为 partial/needs_review，绝不反向伪装成功。

### 创新/方法改进（对应官方创新增益 15 分）

- **按字典/逐指标规则驱动的动态策略**：长表按行内 metric 逐格取目标单位/QC/动作；同时支持宽表表头/单元格内嵌单位与显式授权因子；不做一刀切均值填补或统一范围。
- **可逆、证据优先转换**：Decimal 40 位；事件含 raw_numeric/source/target/factor/offset/formula/inexact；CSV 保留源有效位尾零；未知或量纲不兼容单位拒绝并置空+flag+uncertainty。
- **保守重复/冲突本体**：同键观测一致才删；同键冲突保留代表并标 review_required/列双侧值，或 quarantine；备注差异不制造冲突；缺失键不互并；不同批次/时间/metric 不误并；删除行可反查。
- **类型/枚举/产物感知合同**：不仅填字段名，还把声明类型、枚举、嵌套映射与字面文件兑现；`replay.py` 从原始快照重放随结果复制的代码并独立校验，已实际执行验证。无法诚实对应的未知字段仍如实 unresolved→partial，不伪造。
- **可复现工程与透明增益**：标准库、无网络、确定性排序；116 单位+别名的离线表、合成最小例子、示意输出、离线基础/契约自测、包内基线与增益脚本、完整使用/方法/边界/维护文档；运行代码/资源副本与 manifest 随结果保存。

### 运行必需资源与维护

- `scripts/clean_case.py`、`cleaning_core.py`、`cleaning_pipeline.py`、`contract_adapter.py`、`validate_output.py`；
- `scripts/selftest.py`、`contract_selftest.py`、`gain_benchmark.py`、`naive_baseline.py`；
- `resources/default_policy.json`、`resources/unit_rules.json`；
- `SKILL.md`、`README.md`、`RUBRIC.md`、`SUBMISSION.md`、`gain_report.json`、`docs/USAGE.md`、`docs/METHOD.md`、`docs/LIMITATIONS.md`、`docs/CHANGELOG.md`；
- `examples/minimal_case.json`、`examples/profile.example.json`、`examples/minimal_example_output.json`（均合成/示意，不是正式答案）。

Python ≥3.9 标准库即可；无第三方强依赖、无联网、无个人路径、无凭证。规则变化时用版本化 profile；改脚本递增版本并重跑基础/契约/增益自测。v1 冻结在旧仓库；本版独立版本 `2.0.0`。

## 好效果

> **事实边界**：官方固定三案例的对照、计时与最终 v2 分数由平台生成，目前尚未返回。下面区分官方已有分数、本地合成证据和公开仓库的合成夹具结果，不把三者混写。

### 1) 已获得的官方结果与本版可验证改动

- **v1 正式提交**：attempt `168993`，`scored / partial`，官方得分 **71.6667/100**，`harbor_errors=0`、`trace_factor=1`；评语 “Received and graded in full. Solid — refine for a more complete and rigorous solution.”。详细分项日志仅题目所有者/协作者/管理员可读，本账号不可见，因此不编造失分项分数。
- **公开竞品再调研**：再次检索 29 个 challenge-id 直接命中及 40 个更大范围筛选结果，克隆/刷新多个同题仓库，包括更新后的 `starbilibili` v2、`liang-92`、`ferrage110034`、`Larry-Fr` 等。未发现任何披露高于 71.6667 的新官方分数；唯一另有的官方披露仍是 `8731030lu` v1 的 **70.6667 partial**。竞品的自评、合成准确率不是官方分；其“包根缺 gain_report”的整改记录只作为增益可验证性的旁证，不作为官方硬性文件名要求。
- **v2 针对官方“实际效果/结果完整性/可核验性”的本地前后对照**：同一组 10 个公开异构合成夹具输入，v1 仅 1 个独立验证 PASS，9 个因未映射合同别名/嵌套/枚举而 `partial`；v2 **10/10 exit0、27/27 PASS、unresolved_fields 全空**。清洗主流程与数值规则未为这些夹具写死；变化来自通用契约投影、真实产物别名和输入防污染。

### 2) 包内可复跑质量增益（`gain_report.json`，合成小例）

官方使用增益 25 分由平台在相同固定案例/工具权限下对照；本包不冒充该官方对照。为让评审能离线核验，本包提供 `scripts/naive_baseline.py` 全文（常规表级清洗：casefold ID、修复可见 µ 符号乱码、数值强制转换、均值填补、规范键去重；无单位换算/QC/账本/复算）与 `scripts/gain_benchmark.py`。一键 `python3 -B scripts/gain_benchmark.py` 在随包 7 行合成输入上重算；最近一次实测：

| 指标 | 透明朴素基线 | 本 Skill |
|---|---:|---:|
| 输出保留行 / 目标 6 | 6 | **6** |
| 值+目标单位正确 | 1/6 | **6/6** |
| 值+单位+缺失语义+QC 完整正确行 | 0/6 | **6/6** |
| 删失/哨兵/非法值保持 null（目标 3） | 0/3（2 行被均值填补，-999 当数值） | **3/3** |
| 真零数值保留 | 1/1 | **1/1** |
| 声明上界异常 flag 真阳性 | 0/1 | **1/1** |
| 需人工改的记录 | 6 | **0** |
| 报告独立一致性 | 无报告/不可用 | **27/27 PASS** |
| 两次运行数据产物 SHA-256 | 不适用 | **8 个产物逐字节一致** |

- **质量增益**：缺失语义、单位换算、QC 标记与完整正确行均由 0/低基线提升到 6/6，且有源码/独立验证；小例不能外推总体提升率，不声称官方分必然提高。
- **效率增益**：可量化的手工修表记录由基线 6 降至 0、无需报告返工。诚实记录本机墙钟：最终报告基线进程内中位约 0.00016 秒，本 Skill 两次子进程约 1.34–1.39 秒（启动/独立验证开销），**小例墙钟更慢**；时间会随机器波动，以 `gain_report.json` 实际记录为准。不把脚本微基准冒充官方端到端效率，官方效率由平台三条件重复测量。
- **增益可验证性**：基线源码、输入、期望语义、比较定义、Skill 源码均可读；报告是实际运行生成，无预录官方数据；`gain_report.json` 保存哈希/验证结果，评审可替换基线重跑。

### 3) 回归、契约与异常证据

- **基础回归**：`python3 -B scripts/selftest.py` → `8 unit conversions, parser cases, and synthetic end-to-end with 27 validator checks`；v2 独立目录下重跑 v1 的完整本地合成测试套件（`water_long` 28→25、`wide_base64` GB18030/Base64 6→5、quarantine、空表 partial、四组旧公开夹具、稳定重跑、篡改后验证器拒绝）全部通过。开发期脚本在 `v2/work/`，不随仓库分发。
- **契约回归**：`python3 -B scripts/contract_selftest.py` → 5/5：简单映射+字面别名、嵌套 artifacts/counts/sources、JSON Schema 枚举、fields 列表、字段名数组；独立 validator 每组 PASS。公开异构夹具 10/10 PASS 是额外泛化检查，不是官方三案例。
- **异常与诚实降级**：坏 JSON/空表/坏 token/未知单位/冲突不会让整个进程无产物；早期 partial + error_report 保留；空表/仅表头 partial；内部错误不写成成功。未知/不合法合同字段仍 unresolved；合同枚举不允许成功时不会把 partial 写成 ok。
- **公开仓库匿名可访问**：提交前用未认证访问核验公开链接能看到 `SKILL.md`；本版新链接为 `auditable-research-cleaning-skill-v2`，v1 旧仓库和旧提交保持不动。

### 4) 实际调用示意（合成示例，非正式答案）

`examples/minimal_case.json`（合成 7 行）的实际 v2 结果为：`status=complete`、独立自检 27/27、仅一真实源表；`0.50 mg/L→500 µg/L`，规范键重复 `s-01/b1/lead 500 µg/L` 被删而计入行守恒；`<0.05` 左删失、`-999` 哨兵、`abc` 非法解析均保持 null/分型；`0` 保留为真零；`1200 µg/L` 超声明上界 1000 保留值并 flag；单位换算事件 2、越界事件 1、冲突 0。随包 `examples/minimal_example_output.json` 是较早的示意输出片段，不冒充正式案例；以实际运行及 `gain_report.json` 为准。

### 5) 已知局限与诚实声明

- 本实现是汇总表转录清洗，不做原始实验分析/总体推断/统计填补；复杂自然语言或未知布局若未被识别，需要 Agent 按 SKILL 写 profile/适配或 keep honest partial。
- 契约适配字段映射基于通用语义与声明类型，不是对所有可能自定义语义的保证；未知字段不会靠空值/假数据转绿。详细官方分项日志不可见，避免针对不可观测条目编故事。
- v2 尚未取得平台最终分数；是否高于 v1 的 71.6667 以平台实际复评为准。本包不保证必然提分，但将改动限制在可回归的合同交付、输入防污染和可验证增益证据，并保留 v1 可回退。
