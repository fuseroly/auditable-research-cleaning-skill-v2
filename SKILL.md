---
name: weekly-skill
description: Auditable scientific table cleaning for dirty published-aggregate transcriptions with a data dictionary, per-metric unit/QC rules and a cleaning workorder. Use when /input/case.json asks for missing-value classification, outlier handling, duplicate resolution, encoding/numeric/date/unit conversion, field-level quality reports, or a reproducible result.json. Runs an offline Python standard-library engine, never imputes missing or invalid source values, preserves raw evidence and reconciles every reported count.
---

# 科研数据清洗与处理：可复核、非破坏、可复跑的工作流

本 Skill 把「脏表 + 数据字典 + 逐指标单位/QC 规则 + 清洗工单」转换为可直接用于下游统计的清洗长/宽表、字段级质量报告、外置规则、原始快照、逐单元格账本和符合 `output_contract` 的 `result.json`。适用官方 revision2：**已发表汇总表的转录 + 注入的存储/编码故障**；不把汇总值当原始实验观测，不做总体统计推断。

**v2 运行语义**：仍只做真实数据清洗，不改写源值。`contract_adapter.py` 在交付层把合同声明的别名、枚举和产物文件落实到 `result.json`/真实文件；`gain_benchmark.py` 与 `gain_report.json` 仅是随包合成对照证据，不参与正式案例输出、不冒充官方分。v1 冻结在上一仓库，v2 独立版本 `2.0.0`。

## 0. 开始前先认路（只读实际输入）

运行时约定：输入 `/input/case.json`（可带同目录表/字典/工单文件）和 `/input/task.md`；工作区 `/app/work`；最终交付 `/app/output`。**实际 `case.json`、数据字典、逐指标规则、工单和 `output_contract` 永远高于本说明。**

先读实际 `/input/task.md`，并用引擎的只读体检，不要凭文件名猜字段：

```bash
mkdir -p /app/work /app/output
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py probe --input /input/case.json --out /app/work
```

终端会给出概览，完整结果在 `/app/work/case_probe.json`。重点核对：

1. `case_id`、`output_contract` 的实际字段与声明类型；
2. `workorder_previews` 的明确要求、顺序和例外；
3. `tables` 是否找到全部真实表、列名、行数、分隔符和样例行（不要把 interface-example 当数据）；
4. `field_specs_detected` 的字段类型、别名、目标单位、上下界、缺失码、动作；
5. `primary_key_declarations`、`global_rules_hints` 和任何 `warnings`。

若材料里明确有引擎未识别出的字段规则或布局，先写 `/app/work/profile.json` 覆盖，再运行（格式见 §4）。

## 1. 默认执行（识别正常时只需这一步）

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py run \
  --input /input/case.json --out /app/output --work /app/work
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/validate_output.py --output-dir /app/output
```

引擎自己创建目录，只读输入；相同输入与 profile 重跑时只替换它标记过的产出。脚本退出 0 表示已生成完整或诚实的 partial 交付物，不等于每个源值都有效；一定要读 `/app/output/result.json` 的 `status`、`uncertainty`、`output_contract_status`，以及 `/app/output/self_check.json` 的 `overall`。若自检有 FAIL，修复实际原因后重跑，不要把 FAIL 写成通过。

### 必须检查的交付面

| 文件（位于 `/app/output`） | 用途 |
|---|---|
| `result.json` | `case_id`、诚实状态、摘要、`output_contract` 全部顶层字段（若有类型声明则按类型）、来源、不确定性、校验摘要 |
| `cleaned.csv` | 主清理表的直接可用视图；数值的 CSV 展示保留源有效位和小数尾零 |
| `cleaned_tables/*.csv` | 每个清理表组一份；同模式跨表联合并去重，可选备注列缺失用空值而非捏造 |
| `cleaned_data.json` | 清洗后的规范列和 JSON 数值，以及每表 `columns/rows/record_ids/row_flow` |
| `quality_report.json` / `.md` / `.csv` | 同一份数字的机器/人读/表格式字段级报告 |
| `rules_applied.json` | 实际生效的全局策略、字段/metric 规则、规则路径和未决项 |
| `cell_audit.jsonl` | 每个原始单元格（含被去重/剔除行）的 raw、clean、状态、flags、动作、行去向 |
| `row_map.csv` / `.jsonl` | 每个原始行的去向、保留行、重复组、原因 |
| `transform_log.jsonl` / `change_log.csv` | 有实质变化的逐格事件、因子/偏移、规则与理由 |
| `source_snapshot.json`、`raw_tables.json`、`raw_snapshot/` | 输入原字节/原单元格、散列与解码前证据 |
| `self_check.json` = `validation_report.json` | 独立验证器的重算结果 |
| `run_manifest.json`、`run.log`、`code/`、`resources/` | 版本、输入/输出 SHA-256、脚本与可复跑资源 |
| `output_contract_coverage.json` | 合同每字段的来源、声明类型、实际类型和未决字段 |
| `replay.py` 及合同点名的别名文件 | 若合同声明 `replay.py`/`main`/`artifacts`/`files` 等，生成真实可运行重放入口或真实内容别名（CSV/TSV/JSON/JSONL/MD），不是空占位 |

## 2. 硬规则（任何规则冲突时先遵守这些不变量）

1. **不填补、不推断总体统计。** 缺失、删失、无效源值保持为 `null`（除非明确工单要求对无法解析的日期/文本保留原文并标记），不按均值/中位数/回归/插值补值；不把分布诊断变成删除或盖帽。描述性计数可以输出，但不能冒充总体推断。
2. **真零是观测。** `0`、`0.0` 原样保留为数值 0；绝不能把 `0` 当缺失码或哨兵。字典若误把 0 列作 missing code，引擎拒绝静默执行。
3. **区分缺失语义。** 空/NA = 录入缺失；`未检测/not measured` = 未测；`ND/未检出` = 未检出；`<数值/<LOD/<LOQ/BDL/低于检出限` = 低于报告限的删失，可保留数值限于账本但清洗表为 `null`；`>数值` = 右侧删失；`-999/-9999` 或字典哨兵 = 哨兵缺失。删失/未检出绝不是 0，也不填补。
4. **先字典/规则，后保守默认。** 单位换算只做显式声明的目标单位或明确授权的因子；未知单位、量纲不兼容、无法判定的日期顺序绝不猜。字段类型、键、有效范围以字典/规则为准。
5. **任何改动有依据且可逆。** 原值/原字节都保留在快照/账本；单位转换写 `raw_numeric/source_unit/target_unit/factor/offset/dimension`；舍入只在规则声明 `decimals` 时发生并记录前后值；不静默丢有效数字或覆盖原文件。
6. **去重依据真实键。** 主键明确取工单/字典的复合键；没有明确键时才保守推断标识列，长表把 `metric` 纳入键，绝不按“测量值相似”合并。真实不同批次/时间/重复号必须保留。仅在键规范化后相同且观测一致时删重复；键同而观测冲突不能静默合并，保留代表行并标 `review_required`/不确定性（若工单要求隔离则按 `quarantine` 处理）。
7. **异常动作显式。** 异常筛选只看字段/指标的物理或 QC 上下界（可含开闭边界）；不混用不同量纲/指标算分布阈值。动作可为 `flag/retain`（保留并标记）、`null/exclude_value`（单元置空不填补）、`cap/winsorize`（到声明边界）、`drop_row`（仅明确规则才删行）。默认 `flag`；引擎不会执行均值替换。
8. **报告数字只有事实来源。** 数字来自实际账本和最终表；独立验证器从 `cell_audit.jsonl`、`cleaned_data.json`、CSV、转换事件重算并核对。禁止手改报告数字、伪造通过或把 partial 改成 complete。
9. **合同不能漏，也不能伪造。** `result.json` 必须有 `case_id` 以及实际 `output_contract` 的每个顶层字段，符合声明类型、枚举、嵌套产物映射。`status` 服从合同允许词表：内部 `complete` 可映射为 `complete/ok/success/passed`，内部 `partial` 映射为 `partial/needs_review/incomplete`；不能把真实 partial 映射成 ok/success。字面量文件路径要兑现为真实文件；未知字段不能删改，适配器无法给出真实对应时应保持未决并诚实 partial/说明。

## 3. 引擎如何执行五类处理（用于审查与人工兜底）

### 3.1 发现、解码、格式

- 递归发现 `case.json` 内嵌文本/Base64/行列表/列字典表，也发现 `/input` 同目录 CSV/TSV/纯文本/JSON/JSONL/YAML/Markdown 材料；`interface-example` 等参考表在有真实表时排除。明确标记为 example/expected/golden/reference 的参考输出、明显结果对象（同时含 `cleaned_rows` 与报告/outlier 键）以及模板/profile 示例不是源数据，原始快照也不复制参考输出，避免伪重复/伪冲突。
- 严格字节解码：BOM/UTF-8/GB18030/CP1252/Latin-1 回退，修复常见 UTF-8↔CP1252/Latin-1 mojibake（含 `Âµg/mL`、中文乱码）；原始字节快照与解码说明保留。
- 分隔符在 `, ; tab |` 间以一致列宽/覆盖率选择；跳过空行、`#` 注释、明确前言行和脚注并记录；修复未加引号千分位被误拆的存储故障（只对 1–3 位整数 + 三位数字组的无歧义模式），其余 ragged 行保留形状问题、不静默造值。
- 支持内嵌单位尾缀、小数逗号/点、千分位、全角数字、Unicode 负号、科学计数法与 `1.2×10⁻³`、`±`（主值入清洗表，不确定度入审计）、经声明授权的 Excel 日期序列；日期可显式格式/顺序（MDY/DMY），歧义则不猜。
- 表头括号内单位（`温度(°C)`、`Lead (µg/mL)`）与数值单元格尾随单位参与同一因子核算；输出目标单位标签按规则。

### 3.2 缺失与异常

- `classify_token` 产生明确 `missing_class`：`missing_blank / missing_token / sentinel_missing / not_measured / not_detected / left_censored / right_censored`；真零不进入 missing。
- 字典的 `missing` 分组/`missing_codes`/`sentinel_values` 优先。默认哨兵只在没有声明范围包含该值且匹配 `-999/-9999/-99999` 时生效。
- 每个字段/metric 规则支持 `min/max`（及开闭）、`qc` 嵌套规则、`outlier_action`、`action`、`units/target_unit/source_unit`、`unit_factors/custom conversion`。单位换算后（或对已有目标单位裸值不换算）再判范围。
- 超出显式界记录 `qc_out_of_range`：含原值、换算值、界限、单位、动作；`flag` 保留数值；`exclude_value/null` 清洗单元置空；`cap` 到边界并记录旧/新值；`drop_row` 行进 `removed_qc_invalid_rows`。不执行未授权的分布删改或填补。

### 3.3 重复、冲突与跨表

- 主键优先级：profile `primary_key` > 工单/字典复合键（`primary_key`, `composite_key_fields`, `group by` 等）> 字段 `primary_key` 角色 > 标识/时间列保守推断。长表键包含 `metric`，不会把同一指标的多个值混为一谈。
- 匹配键规范化：NFKC、大小写折叠、去首尾/折叠空白、统一连字符/下划线、纯数字标识数值等价（`001=1`）；数值观测在清洗后用 Decimal 精确比较，单位换算后数值等价才算一致；自由文本 `note/remark/comment` 的差异不把等价测量变成冲突。
- 键缺失的行不互并为重复；明确保留为 `kept_incomplete_key` 并标不确定性。
- 观测一致重复 → `exact_normalized_duplicate`/`approximate_duplicate`，按 `keep_policy`（默认最完整→有效→更早）保留，其余行 `removed_duplicate`，逐一写 `kept_record_id`。
- 同键观测冲突 → `key_conflict`：默认 `provisional_best_flagged` 留代表行并 `review_required=true`、列冲突字段/两侧值/策略；`quarantine` 时所有成员 `held_conflict_review` 不冒充干净记录。绝不无记录覆盖。
- 同规范模式的多表合并；仅备注/注释列不同的表视为同模式并补齐该可选列为空；`profile.relation="concat_all"` 可强制全合并。

### 3.4 单位与精度

- 内置离线单位表覆盖质量浓度、摩尔浓度、压力、长度、质量、体积、温度（C/F/K 仿射）、能量、放射性、比例/百分比、常见计数浓度、pH、NTU；转换用 `Decimal`（40 位精度），不经过二进制浮点，除显式 `decimals` 外不舍入。非十次幂因子只在明确规则/换算可行时使用并记公式/反向回算。
- **不自动**把 `ppm/ppb` 当 `mg/L`（量纲不同）；只有工单/字典明确授权因子（例如稀释水样 `ppb→mg/L ×0.001`）才作为 `explicit_case_factor` 执行并逐格记录来源。
- 质量浓度与摩尔浓度互转缺摩尔质量 → 拒绝、单元置空、写 `uncertainty`/`unit_conversion_refused`；未知单位同理。若同标签自定义单位（NTU、FNU）按标识/同量纲兼容保留。
- 单位列存在而该行缺单位/未知且规则要求目标单位 → 不猜、置空该数值并 flag；即使数值缺失，只要行单位可识别，单位列仍可规范到声明目标标签。
- CSV 投影保留有效位尾零（`1.20`、`0.00450`、`0.123450`），JSON 清洗值给精确等值数字；确切 Decimal 文本与因子在审计事件中。

### 3.5 质量报告与复算

- `quality_report.json.field_issues` 每 `(group, field)` 给原始/清洗后行数、缺失数/率/原因、无效数、越界数、转换/舍入/变更数、动作/flags、单位；长表按 `value[metric]` 分指标计。
- `row_flow` 守恒：`input = retained + removed_duplicate + removed_qc_invalid + held_conflict`；输出与输入数字来自同一账本/最终行。
- `validate_output.py` 独立检查（通常 27 项）：必要文件、严格 JSON/有限数、case_id 一致、合同字段/类型/枚举、字符串产物路径存在、行守恒与逐组守恒、row_map↔账本、原始/填充单元格完整、字段报告逐项重算、CSV↔JSON↔账本（含有效位数字比较）、缺失/删失/无效未被填值、真零保留、转换事件数及 Decimal 方程回放、重复组账目、日志连续编号、manifest SHA-256、无凭证样字符串。失败则 `overall=fail`，必须修复。

### 3.6 合同类型/别名/产物适配（v2）

- `contract_adapter.py` 自动识别：简单 `键->类型/字面量` 映射、`fields:[{name,type,enum}]`、字段名数组、JSON Schema（`properties/$defs/$ref/anyOf/oneOf/allOf/enum`）、嵌套 `artifacts` 映射、`files` 字面量列表。
- 常见语义字段是**同一份真实结果的投影**，不是第二套数字：`main/cleaned_records -> cleaned.csv`；`quality_summary/qc -> quality_report.json`；`audit_trail/ledger -> cell_audit.jsonl`；`change_log/decisions -> transform_log.jsonl`；`rules_manifest -> rules_applied.json`；`counts/rows -> row_flow` 派生计数；`unresolved ->` 有冲突/无效 flag 的真实 record IDs；`limits ->` 报告 limitations；`findings ->` field_issues 与不确定性；`replay ->` 可执行复算脚本。
- 合同明确写 `cells.csv`、`selected.tsv`、`lineage.csv`、`groups.json`、`change_log.json`、`qc.json`、`report.md` 等字面量时，引擎按语义从已生成的真实清洗表/报告/账本写出同名文件；字段值返回该相对路径。CSV/TSV 保留展示精度，JSON/JSONL 严格有限可解析，`replay.py` 从原始快照重放并独立验证。不得把别名写成空字符串、假路径或虚构数据。

## 4. 何时写 `profile.json` 覆盖

仅当 `case_probe.json` 显示识别不准/漏规则时写 `/app/work/profile.json`，然后带 `--profile /app/work/profile.json` 重跑（旧产出由引擎安全重建）。**不要修改 Skill 目录，不要伪造数据。**

```json
{
  "primary_key": ["sample_id", "batch_id", "metric"],
  "keep_policy": "most_complete",
  "conflict_policy": "provisional_best_flagged",
  "source_priority": ["authoritative_table", "older_table"],
  "relation": "concat_all",
  "dedupe": true,
  "missing_codes": ["NA", "N/R"],
  "fields": {
    "value": {"type": "number", "role": "value"},
    "unit": {"type": "string", "role": "unit"},
    "sample_id": {"type": "string", "role": "identifier", "aliases": ["sid", "Sample ID"]}
  },
  "metrics": {
    "Pb": {
      "type": "number", "target_unit": "µg/L", "source_unit": "mg/L",
      "min": 0, "max": 5000, "outlier_action": "cap",
      "decimals": 2, "date_formats": ["%Y/%m/%d", "%m/%d/%Y"],
      "unit_factors": {"ppb": {"target": "µg/L", "factor": "1"}}
    }
  }
}
```

- 字段/指标键也接受常见别名：`canonical_col`, `target_unit`, `canonical_unit`, `valid_min/max`, `qc` 嵌套, `missing`, `aliases`, `date_policy`, `precision_policy`, `sentinel_values`。
- `keep_policy`: `most_complete`（默认）、`first/earliest`、`last/latest`、`prefer_source`；`conflict_policy`: `provisional_best_flagged`（默认）、`quarantine`、`keep_first`、`keep_last`、`prefer_source`。`relation`: 默认按同核心模式合并，或 `concat_all` 强制合并全部表。
- `unit_factors` 仅放**工单/字典明确授权**的因子；不要凭经验把质量浓度换摩尔浓度或把 ppm/ppb 当 mg/L。`outlier_action`: `flag`、`null/exclude_value`、`cap`、`drop_row`，不要填 `mean/median/impute`。

### 非 JSON/非标准包装的兜底

若 probe 的 `tables_discovered=0` 或表格边界明显不对：先读 `/input/case.json`、同级原始文件及 `/input/task.md` 实际内容；在 `/app/work` 写一个**只重排布局、不改任何原始单元格**的适配脚本，输出标准包装 `/app/work/normalized_case.json`：

```json
{"case_id": "逐字复制实际ID",
 "data_dictionary": "从实际字典/规则提取或保留原结构",
 "rules": "从实际工单/QC规则提取",
 "materials": {"tables": [{"filename": "原名.csv", "content": "逐字原始表格文本", "encoding": "实际编码"}]},
 "output_contract": "逐字复制实际合同"}
```

然后以 `--input /app/work/normalized_case.json` 运行同一引擎，并把原始 `/input/case.json` 及原材料另行复制到 `/app/output/raw_snapshot/original/`、在结果来源与不确定性中说明使用了布局适配。不要改 raw 值、不要补出材料里没有的规则或数据。

## 5. 结束前的检查与失败处置

执行完引擎与独立验证器后：

1. `result.json.status`：正常有数据且完整对应工单为 `complete`；仅表头/空表、无表、有未决合同字段或核心表无法解析则保持 `partial`；不把失败写成成功。
2. `result.json.output_contract_status.unresolved_fields == []` 且 `output_contract_coverage.json` 无未决字段；检查 `output_contract_enums` 与 `output_contract_artifact_paths_exist` PASS。常见别名/嵌套/schema 已由适配器自动兑现；若仍有未知字段，读取其实际描述，把真实对应的结果/路径按声明类型补到 `result.json` 顶层；同步更新 coverage/manifest（最好写 profile/adapter 规则后重跑），再独立验证。不得删除字段、伪造报告或把未决状态改成成功。
3. `self_check.json.overall == "pass"`（独立再运行 `validate_output.py` 后 manifest 哈希检查也 PASS）。若 FAIL：读 `checks[].id/detail`，修规则/profile/适配，重跑；不要手改 `self_check.json`。
4. `uncertainty` 非空是诚实信号：在最终回复里逐条列出核心未决项（单位不明、无法解析日期/值、键冲突、空表、适配说明），同时给出行数守恒、转换数、异常动作、重复组和通过的自检数。不要只贴一句“已清洗完成”。
5. 最终回复以实际 `result.json`/报告为依据，不宣称官方分数；说明 partial 的限制与已保留的产物。

## 6. 明确边界与不适用

- 仅做数据清洗、核对与证据链；不做统计建模、假设检验、总体推断、图表美化/出版排版、数据库运维、实验设计、论文写作。
- 不解析旧 `.xls`/二进制 Office/PDF 表格重排/加密损坏文件；这些材料记录为未支持并保留快照。若表格以未知结构出现，按 §4 适配为纯文本表。
- 斜杠日期无明确格式或列内消歧不猜；无时区的时间戳不擅自加时区；未知/不兼容单位不转换；没有规则声明的分布异常只可提示，不改值；不能从汇总表反推个体观测。
- 所有示例数据均为合成示意，不是正式隐藏案例答案，也不代表平台评分。

## 7. 资源与版本

- `scripts/clean_case.py`：唯一入口（`probe` / `run`，含早期 partial 结果、合同映射、快照、代码副本、manifest）。
- `scripts/cleaning_core.py`：解码/乱码修复、表格与规格发现、字典/工单解析、单位知识、数值/范围/日期解析。
- `scripts/cleaning_pipeline.py`：缺失/数值/单位/QC/日期处理、主键去重与冲突账本。
- `scripts/contract_adapter.py`（v2）：合同类型/枚举投影、语义别名、嵌套产物与真实文件别名、可执行 `replay.py` 生成。
- `scripts/validate_output.py`：独立重算验证器（只读，不修结果）。
- `scripts/selftest.py`、`scripts/contract_selftest.py`（v2）：基础/端到端及 5 组异构合同离线回归。`scripts/gain_benchmark.py` + `scripts/naive_baseline.py` + 根 `gain_report.json`：只对随包合成示例做透明增益对照，可在包根运行 `python3 -B scripts/gain_benchmark.py`；本机小例运行时间较基线慢会如实记录，官方效率以平台对照为准。
- `resources/default_policy.json`、`resources/unit_rules.json`：外置保守策略与离线单位表。
- 运行依赖：Python ≥3.9 标准库；无第三方强依赖、不联网、无随机步骤、不需要用户个人文件。PyYAML 若存在仅用于加速解析 YAML，否则用内置安全子集解析器。
- 版本 `2.0.0`；维护：规则/字典变化时以 `profile.json` 或更新版本化资源，保留旧输出与 manifest，先跑 `selftest.py`、`contract_selftest.py`、`gain_benchmark.py` 与独立 `validate_output.py` 回归。
