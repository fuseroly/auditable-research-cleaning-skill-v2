# Auditable Research Cleaning Skill

**题目**：Agentic Science Playground「科研数据清洗与处理」（`challenge-a0e888fa`）

**交付物**：可被 Agent 调用的 `SKILL.md`、可执行文本资源、规则/单位表、文档与合成示例

**版本**：`2.0.0`（2026-12-18）

**依赖**：Python ≥3.9 标准库；无网络、无数据库、无强制第三方包；所有资源均为 UTF-8 文本

## 1. 解决什么问题

给定已发表汇总表的脏转录（编码/分隔符/小数写法/日期/单位/缺失码/重复/边界故障）、数据字典、逐指标单位与 QC 规则及清洗工单，交付：

1. 可直接用于下游统计的清洗表；
2. 字段级质量报告与逐行/逐格审计账本；
3. 外置规则、原始快照、版本与 SHA-256；
4. 含 `case_id` 及 `output_contract` 全部字段的 `result.json`；
5. 独立可重算的验证报告和可复跑代码副本。

硬约束是 **不填补、不推断总体、真零保留、未知单位不猜、冲突不静默、报告与表一致**。本 Skill 面向「汇总表转录清洗」，不把数值当作原始实验观测，也不承诺任何官方分数。

## 2. 一分钟上手

评测容器中 Skill 位于 `/skills/weekly-skill`，输入 `/input/case.json`：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py probe \
  --input /input/case.json --out /app/work

PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/clean_case.py run \
  --input /input/case.json --out /app/output --work /app/work

PYTHONDONTWRITEBYTECODE=1 python3 -B /skills/weekly-skill/scripts/validate_output.py \
  --output-dir /app/output
```

本机或其它目录可替换三个路径；不需要把任何文件复制进脚本目录。运行后先读 `/app/work/case_probe.json`（若需核对识别）和 `/app/output/result.json`、`quality_report.md`、`self_check.json`。完整操作协议见 [`SKILL.md`](SKILL.md) 与 [`docs/USAGE.md`](docs/USAGE.md)。

第二版重点：`output_contract` 的嵌套/别名/枚举/字面量产物路径由通用适配器落实为真实文件与类型正确的值；随包提供可重跑的质量增益对照；修复示例旁参考输出被误当输入表的问题。官方评分维度逐项对应见 [`RUBRIC.md`](RUBRIC.md)，实测证据见根目录 [`gain_report.json`](gain_report.json)。

## 3. 输入契约（引擎会实际解析，不依赖文件名硬编码）

- **case.json**：任意 JSON 包装；识别 `case_id`、`output_contract`、文本/Base64 表格、列式表、行记录表、嵌套字典与规则。
- **内嵌表**：`content`, `text`, `csv`, `tsv`, `raw_table`, `table_text`, `raw_content`, `content_base64` 等；包括 `resources`/`materials` 下带 `filename/encoding/media_type` 的单项包装和字符串内 JSON 行记录；`interface-example` 在有真实表时排除。
- **同目录材料**：`.csv/.tsv/.txt/.dat/.json/.jsonl/.yaml/.yml/.md/.rst`；仅把实际数据文件当表，字典/规则/工单作元数据，`interface-example` 在有真实表时排除。
- **字典/规则**：JSON/YAML/CSV 字段表、Markdown 字段表、嵌入 case 的对象；识别 `fields/variables/metrics/columns`、`canonical_col`、`target_unit`（含 `units:{target,factors}` 字典）、`min/max`、`qc` 嵌套、`missing` 分组/字段缺失码、`primary_key/composite_key_fields/group by`、逐指标 `unit_factors` 及顶层 `unit_conversions`、中英文常见键名。
- **profile 覆盖**：`--profile /path/profile.json`，见 [`docs/USAGE.md`](docs/USAGE.md) 和 [`examples/profile.example.json`](examples/profile.example.json)。

## 4. 输出契约

标准文件写入 `--out`，核心包括：

```text
result.json                       # case_id + output_contract 字段 + 状态/摘要/证据/不确定性
cleaned.csv                       # 主清理表（CSV 显示保留有效位与尾零）
cleaned_tables/<group>.csv        # 每个清理组
cleaned_data.json                 # 规范列、JSON 数值、record_ids、row_flow
quality_report.json / .md / .csv  # 同一组数字的三种视图
field_issues.csv                  # 字段级问题扁平表
rules_applied.json                # 生效规则、优先级、来源定位
transform_log.jsonl / change_log.csv
cell_audit.jsonl                  # 每个原始单元格（含被删行）状态账本
row_map.csv / row_map.jsonl       # 每行去向、保留行、重复组、原因
source_snapshot.json / raw_tables.json / raw_snapshot/
self_check.json / validation_report.json
output_contract_coverage.json
artifact_index.json / run_manifest.json / run.log
code/ + resources/                # 本次实际执行脚本副本与离线规则
```

`result.json` 的常规键：`case_id, status, summary, cleaned_tables, cleaned_table/cleaned_csv, cleaned_rows, cleaned_data, quality_report(.md path), quality_report_data, rules(.json path), rules_data, code_paths, evidence_paths, field_issues, issues, missing/outliers/duplicates/unit_conversions` 位于报告/结果中，`row_flow, uncertainty, limitations, sources, provenance, analysis_results, self_check_path, output_contract_status, validation`。当 `output_contract` 声明字段类型时按类型输出（例如 `quality_report: {"type":"string"}` → 报告路径；`{"type":"object"}` → 报告对象）；也支持 JSON Schema `properties/$defs/anyOf/oneOf/$ref/enum` 与 `schema.response_schema` 包装。

## 5. 关键能力清单

| 类别 | 实现要点 |
|---|---|
| 编码/格式 | UTF-8/BOM、无 BOM UTF-16 探测、GB18030/CP1252/Latin-1 回退、常见及中文 mojibake 修复；多分隔符/Markdown 表/标题前言/脚注/重复表头；未引号千分位修复；全角/科学计数/小数逗号、显式日期格式/顺序/Excel 序列/声明时区 |
| 缺失 | 明确本体：blank/token/sentinel/not_measured/not_detected/left_censored/right_censored/true_zero；不填补；`0` 不误删；显式字典优先；默认哨兵仅在范围外 |
| 异常 | 每字段/指标显式物理/QC 上下界（含开闭）；动作 flag / null / cap / drop_row；Decimal 后判界；不混指标分布、不自动盖帽/删值 |
| 重复 | 复合主键/长表含 metric/跨同模式表；键规范化（NFKC/大小写/空白/分隔符/数字标识）；精确/近似重复；冲突分离、默认保留首选并标待审或 quarantine；备注列不制造冲突；逐行去向 |
| 单位/日期 | 116 个离线单位 + 别名，质量浓度/摩尔浓度/压力/质量/体积/长度/时间/温度/能量/放射性/比例/计数浓度/pH/NTU；显式授权因子；Decimal 40 位；未知/量纲不兼容拒绝并 flag；可逆事件 |
| 报告/复算 | 单一账本生成报告；独立验证器从原始账本/最终表重算并核对 CSV/JSON/报告/单位方程/行数/重复/缺失/零/manifest；27 项检查 |
| 契约适配 | 支持简单映射、`fields:[{name,type,...}]`、字段名列表、嵌套 schema、枚举状态词、嵌套产物映射及字面量路径；按契约生成真实 CSV/TSV/JSON/JSONL/MD/replay.py 别名；校验字段、类型、枚举与产物存在性 |
| 增益证据 | 包内 `scripts/naive_baseline.py` 全文、`scripts/gain_benchmark.py` 一键复跑、`gain_report.json` 实测；同一合成输入、显式口径、诚实报告运行耗时（小例上本 Skill 更慢，不把速度当卖点） |
| 输入防污染 | 参考/期望输出命名的文件、明显结果对象、`interface-example`、模板/profile 示例不进入源表；字节快照同样跳过这些文件；避免伪重复与伪冲突 |
| 稳定性 | 任意数据 table 异常隔离、早期 partial `result.json`、详细 error_report、空表/全缺列/坏 token/坏日期/未知单位/契约未决均有诚实状态；引擎标记输出重跑字节一致（仅 manifest/log 时间易变） |

## 6. 目录

```text
submission/
├── SKILL.md                     # Agent 执行手册（入口）
├── SUBMISSION.md                # 好任务/好作品/好效果
├── README.md
├── .gitignore
├── RUBRIC.md                    # 官方五维 + GitHub 加分的产物/证据映射
├── gain_report.json             # 包内可复现的合成增益报告（非官方分）
├── scripts/
│   ├── clean_case.py            # probe/run CLI
│   ├── cleaning_core.py
│   ├── cleaning_pipeline.py
│   ├── contract_adapter.py      # 契约类型/语义/产物别名适配（v2）
│   ├── validate_output.py       # 独立验证器
│   ├── selftest.py              # 离线单元/烟雾自测
│   ├── contract_selftest.py     # 5 种异构契约离线回归（v2）
│   ├── naive_baseline.py        # 透明基线全文（仅合成对照）
│   └── gain_benchmark.py        # 同输入质量/效率/复跑对照
├── resources/
│   ├── default_policy.json
│   └── unit_rules.json
├── docs/
│   ├── USAGE.md
│   ├── METHOD.md
│   ├── LIMITATIONS.md
│   └── CHANGELOG.md
└── examples/
    ├── minimal_case.json        # 合成示例，不是正式数据
    ├── profile.example.json
    └── minimal_example_output.json # 明确标注的示意输出（非正式答案）
```

## 7. 自测与质量记录

- 离线资源自测：`python3 -B scripts/selftest.py`。
- 契约方言回归：`python3 -B scripts/contract_selftest.py`（5 组，合成夹具）。
- 重算包内增益证据：`python3 -B scripts/gain_benchmark.py`（写 `gain_report.json`；仅本地合成诊断，不是官方分数）。
- 示例端到端（在解压/提交根目录运行）：

```bash
python3 -B scripts/clean_case.py run --input examples/minimal_case.json --out /tmp/clean-demo --work /tmp/clean-work
python3 -B scripts/validate_output.py --output-dir /tmp/clean-demo
```

- 项目开发期另做了水化学长表、GB18030 Base64 宽表、冲突隔离、空表及公开仓库合成夹具的回归（开发期脚本不随本仓库分发；公开测试入口为上条自测命令）；结果与边界见 [`SUBMISSION.md`](SUBMISSION.md) 与 [`docs/METHOD.md`](docs/METHOD.md)。所有自测数据均为合成，不代表平台隐藏案例成绩。

## 8. 使用条件与维护

- 适用：矩形/长表/宽表转录与明确规则下的确定性清洗、格式修复、单位换算、去重、QC 标记、质量对账。
- 不适用：原始仪器二进制解析、PDF/Office 表格抽取、统计建模/假设检验、总体参数推断、缺失值统计填补（本引擎不做，含均值/中位数/回归/插值）、出版排版。
- 维护：输入字典/规则变化时优先新增 `profile.json` 版本而不是改脚本；修改脚本后递增版本并重跑自测；旧产出保留原 manifest 与快照即可复算。v1 提交 attempt `168993` 得 `71.6667/100 partial`；v2 在本目录独立开发，旧版工作目录不被修改。
