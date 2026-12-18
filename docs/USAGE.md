# 使用与方法说明

## 1. 运行环境

- Python 3.9+；仅使用标准库（`json,csv,decimal,unicodedata,pathlib,zipfile` 等，核心路径不依赖第三方包）。
- 不联网、不调用外部模型、不需要用户个人文件、不需要数据库。若环境装有 PyYAML，会用作 YAML 的可选快速解析器；否则使用 `cleaning_core.parse_yaml_like` 的安全子集。
- 脚本、资源和示例全为 UTF-8 文本；目录可只读。运行只读输入并把产物写向 `--out`、`--work`。
- 不覆盖原始文件：同一 `--out` 只有带 `.auditable_cleaning_output` 标记（由本引擎创建）时才清理其已知产物后重跑。

## 2. 两条调用路径

### 2.1 Agent 在 Harbor 运行时的默认流程

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py probe \
  --input /input/case.json --out /app/work

# 可选：仅在体检发现漏识别/漏规则时写 /app/work/profile.json

PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py run \
  --input /input/case.json --out /app/output --work /app/work \
  [--profile /app/work/profile.json]

PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/validate_output.py \
  --output-dir /app/output
```

`probe` 只读并写 `case_probe.json`；`run` 返回 JSON 摘要并用退出码 0 表示产出已落盘（`status` 可为 `complete` 或诚实 `partial`；参数或输入异常也会尽量写 partial `result.json` 与 `error_report.json`）。`validate_output.py` 退出码 0 仅表示无 FAIL；有 FAIL 返回 1。

### 2.2 本地/其它项目调用

把 `/skills/weekly-skill` 换成你的 Skill 根目录、输入输出换成绝对或相对路径即可。也可在 Python 中：

```python
from scripts.clean_case import run_case
summary = run_case(Path("examples/minimal_case.json"), Path("out"), Path("work"))
```

（若当前目录不是 Skill 根，先把 `scripts/` 加入 `sys.path`。）最小合成示例与标注为示例的输出见 `examples/`；一键自测：

```bash
python3 -B scripts/selftest.py
python3 -B scripts/contract_selftest.py
python3 -B scripts/gain_benchmark.py
```

前两条是基础与异构合同离线回归；最后一条只对随包合成示例重算根 `gain_report.json`（不是官方分数）。

## 3. 输入与识别规则

### case.json 与同目录材料

- `case_id` 从 case 顶层或 metadata 读取，没有才用输入文件名；`output_contract` 递归寻找顶层 `output_contract`。
- 嵌入表：文本/Base64 的 `content/csv/tsv/raw_table/table_text/raw_content/data` 字段；`resources/materials` 下带 `media_type/filename/encoding` 的单项包装；字符串内 JSON 行记录；带 `columns`+`rows` 的包装；行字典列表；列式字典；Markdown pipe 表（内嵌或独立 `.md` 数据文件）。只列工具名称的资源清单不会被当数据表。
- 同目录表：`.csv/.tsv/.txt/.dat/.json/.jsonl/.yaml/.yml/.md`。带 `dictionary/codebook/schema` 的 CSV 作为字段字典；`task/workorder/rules/quality/qc` 等作为 metadata；`interface-example` 在存在真实表时忽略。v2 另排除 example/expected/golden/reference 命名的参考输出文件、结果型 JSON（同时含清洗行与报告/outlier 证据键）及模板/profile 示例；这些内容不会被递归当成源表，也不复制进原始快照。
- 实际能读到什么以 `case_probe.json` 为准；任何 `tables_discovered=0`、空列/错列、JSON 包装不认识都先修适配/profile，不能直接假定数据为空。

### 字典/规则支持

- JSON 对象：`fields/variables/metrics/columns/parameters/analytes/items/field_specs` 下列表或映射、字段名→规格字典、单条规格。
- YAML：相同结构，多行缩进映射、列表、标量、内联列表/字典。CSV 字段字典：`name,type,unit,...` 行字典。Markdown 字段表：表头含 `name/field/字段/metric` 与 `type/unit/range/min/max/missing/key/description/action` 等。
- 角色/类型：`type`（number/numeric/integer/string/text/date/datetime/id/boolean）、`role`（metric/value/unit/identifier/primary_key/time）；`primary_key`/`is_key`、`canonical_col/name`、`aliases/synonyms`。
- 单位/范围：`unit/canonical_unit/target_unit/source_unit/allowed_units`（`units` 可为 `{"target":"mg/L","factors":{...}}`）、逐指标 `unit_factors`、顶层 `unit_conversions` 列表、`min/max/valid_min/valid_max/range/qc`（嵌套/字符串/列表，三元列表可带单位）、开闭标志、`outlier_action/on_outlier/action`、`decimals`。
- 缺失：`missing_codes/missing_values/sentinel_values`；字典 `missing` 分组（true_zero/not_detected/below_lod_or_loq/entry_missing/invalid_or_unparseable 及中文/常见别名）。
- 策略：`primary_key/primary_keys/composite_key_fields/group by`、`keep_policy`、`conflict_policy/on_conflict`、`outlier_policy`、`date_policy/date_formats`、`precision_policy`、`target_timezone`、`excel_serial`。
- 自然语言兜底（只在结构化键缺失时）：明确 `primary key/group by/主键/分组字段`、`keep first/last/保留首/末条`、`quarantine conflict/隔离冲突`、`Use mg/L for...` + `ppb scale by 0.001`、`无法解析的保留原值` 等简单明确模式。**模糊句子不被猜成规则**，应写入 profile。

## 4. profile.json 覆盖规范

profile 是可选 JSON 对象，优先级高于自动解析（但仍不高于显式工单/字典的权威语义，profile 本身就是人工审阅覆盖）：

```json
{
  "primary_key": ["sample_id", "batch_id", "metric"],
  "keep_policy": "most_complete",
  "conflict_policy": "provisional_best_flagged",
  "source_priority": ["table_a", "table_b"],
  "relation": "concat_all",
  "dedupe": true,
  "missing_codes": ["NA", "N/R"],
  "fields": [
    {"name": "sample_id", "type": "string", "role": "primary_key", "aliases": ["sid"]}
  ],
  "metrics": {
    "Pb": {
      "type": "number", "target_unit": "µg/L", "source_unit": "mg/L",
      "min": 0, "max": 5000, "outlier_action": "flag", "decimals": 2,
      "unit_factors": {"ppb": {"target": "µg/L", "factor": "1"}}
    }
  }
}
```

- `fields`/`metrics`/`specs` 可写映射或列表；每个规格属性同 §3。
- `keep_policy`：`most_complete`（默认；最完整→有效→早→少变更）、`first/earliest`、`last/latest`、`prefer_source`（按 `source_priority` 表顺序）。
- `conflict_policy`：`provisional_best_flagged`（默认留代表并标待审）、`quarantine`（同键冲突全部保留在账本、不进干净表）、`keep_first/keep_last/prefer_source`（冲突时按指定保留）。
- `outlier_action`：`flag`、`null`/`exclude_value`、`cap`/`winsorize`/`clamp`、`drop_row`/`exclude_row`。`mean/median/impute` 被明确拒绝并降级 flag，引擎绝不填补。
- `unit_factors` 仅用于明文授权因子；结构可为 `{source: factor}`（目标用 `target_unit`）或 `{source: {"target":..., "factor":..., "offset":...}}`。`factor`/`offset` 字符串 Decimal。
- `date_policy`: `MDY`/`DMY` 明确时用于斜杠日期；未指定且列内不能消歧则 `ambiguous_date_order`，不猜。

## 5. 输出字段与含义

### result.json

- `case_id`、`status`（内部 `complete`/`partial`；若合同声明枚举词，则完整时可为 `ok/success`，partial 只能映射 `partial/needs_review` 等诚实状态）、`summary`（行数/字段数/异常事件/不确定性计数等）。
- `cleaned_tables`：各清理组 CSV 的相对路径列表；`cleaned_table`/`cleaned_csv` 默认 `"cleaned.csv"`；`cleaned_rows` 主组行字典；`cleaned_data` 全部表数据对象。
- `quality_report`（默认 `quality_report.md` 路径）、`quality_report_data`（对象）、`rules`（路径）、`rules_data`（对象）。
- `code_paths`、`evidence_paths`、`row_flow`、`uncertainty`、`limitations`、`sources`、`provenance`、`analysis_results`、`field_issues`。
- 合同字段名会覆盖/补充到顶层：若合同声明 `{"type":"object"}` 则填真实对象；`{"type":"array"}` 列表；`{"type":"string"}` 合适路径或状态；`anyOf/oneOf/$ref/enum/properties` 也解析。v2 的 `contract_adapter.py` 额外识别 `fields:[{name,type,enum}]`、字段名数组、嵌套 `artifacts`、`files` 字面量列表，并将 `main/cleaned_records`、`quality_summary/qc`、`audit_trail`、`change_log/decisions`、`rules_manifest`、`counts/rows`、`limits/findings` 等真实结果投影成声明类型。路径都是相对 `/app/output` 的可打开文件。
- 合同点名字面产物（如 `cells.csv`、`selected.tsv`、`lineage.csv`、`groups.json`、`qc.json`、`report.md`、`change_log.json`、`rules_manifest.json`、`replay.py`）时，引擎生成真实内容副本/投影并返回相对路径；`replay.py` 从原始快照重放随结果复制的代码并独立验证。
- `output_contract_status` 列出 requested/resolved/unresolved；`output_contract_coverage.json` 有每字段方法/类型。未决字段非空时状态自动 `partial` 并在 uncertainty 说明。

### 行数守恒

`input_rows = retained_rows + removed_qc_invalid_rows + removed_duplicate_rows + held_conflict_rows`。`removed_qc_invalid_rows` 只来自显式 `drop_row`；`held_conflict_rows` 是 quarantine。`removed_duplicate_rows` 含同键冲突的暂定删除行，但它们在 `duplicates.groups[].dropped` 单独列出、`row_map` outcome 为 `removed_duplicate_conflict`。

### 单元与字段账本

- `cell_audit.jsonl`：每行一原始 cell：`group/table/record_id/source_row/column/logical_field/metric/raw/clean/type/missing_class/quality/flags/actions/changed/parse_error/out_of_range/converted/rounded/true_zero/source_unit/target_unit/limit/outcome/kept_record_id`。重名/长表动态字段用 `logical_field="value[metric]"`。被去重行也在账本里（outcome 记录去向），可反查。
- `transform_log.jsonl`：不是所有单元格，只记实质动作：`unit_convert`（含 raw_numeric/result/factor/offset/formula/inexact flag）、`qc_out_of_range`（含 decision）、`qc_cap`、`missing→null` 类状态不逐格写但记字段报告；`numeric_normalize`、`date_normalize`、`category_map`、`round_decimal`、`duplicate_drop`、`duplicate_conflict_detected`、`row_drop_qc`、`unit_label_*` 等。
- `quality_report.json.field_issues` 每项 `raw_rows/raw_missing_count/raw_missing_rate/raw_missing_percent/missing_by_reason/invalid_source_count/out_of_range_count/conversion_count/rounded_count/changed_count/output_rows/output_missing_count/output_missing_rate/...`。缺失率分母为适用行数，独立验证器按账本/最终行精确重算（六位小数）。

## 6. 失败与降级

| 情况 | 引擎行为 |
|---|---|
| 无表/表全是标题 | `status=partial`，空合法 CSV/JSON，`empty_table_no_observations`，不造数据 |
| 无 `output_contract` | 仍输出完整规范结果，`contract_present=false`，status 按数据情况 |
| 合同有未见且无可信语义的字段 | 不猜测填假数据：字段保持未解析并在 coverage 标 `unresolved`，status=partial；Agent 按 SKILL §5 读取实际描述，以真实结果补齐。合同类型/枚举错误或返回的字符串路径不存在时独立验证 FAIL |
| 单表解析/清理异常 | 捕获错误，整批不崩；该表错误写入 warnings/uncertainty/run.log，其余表继续，最终常为 partial |
| 坏 JSON 输入 | 外层异常捕获，写 partial `result.json`+`error_report.json`+`run.log`，退出 0（`--debug` 才会抛异常用于开发） |
| 编码不明确 | 依次尝试并记录实际编码；mojibake 修复只在其评分下降时发生；仍损坏保留替代符并标 encoding_replacement |
| 未知/量纲不兼容单位 | 该 cell clean=null、flags=unit_unresolved/unit_mismatch、`uncertainty`、`unit_conversion_refused` 事件；保留 raw；不猜 |
| 无法解析数值/日期 | 默认 clean=null、parse_error、invalid_source_count；若工单明确“保留原值”则日期原 token 保留并标记 `invalid_retained_raw`、`retain_unparseable_raw_by_rule` |
| 主键相同观测冲突 | 默认选最完整/最早代表并 `review_required`+uncertainty；quarantine 时全部不进干净表 |
| 缺少主键分量 | 不合并该行，outcome=`kept_incomplete_key`，增加不确定性，避免把缺失 ID 行全吞 |
| 需要保留显著位 | JSON 数值用于计算/下游，CSV 投影用 Decimal 展示保留尾零；审计记录精确文本 |

## 7. 人工复核要点

1. 先读 `case_probe.json` 与 `result.json.output_contract_status`，确认表、字段规则、合同字段没有漏。
2. 看 `quality_report.md` 第 1–7 节：行数守恒、字段级缺失/无效/越界/转换/变更、缺失原因、异常动作、重复/冲突、不确定性。
3. 看 `rules_applied.json` 的 `unresolved_or_inferred`，对推断键/单位因子/映射保留人工确认。
4. 跑 `validate_output.py`；不要把 `self_check.json` 由 fail 手改为 pass。
5. 最终答复必须基于实际数字列出 partial/未确定性，不能宣称官方评分或白板成绩。
