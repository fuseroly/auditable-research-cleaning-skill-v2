# Changelog

## 2.0.0 — 2026-12-18

第二版独立优化（旧仓库 v1 / attempt 168993 保持不动；本版尝试不保证官方分数必升）。

### 针对官方维度的改动

- **实际效果（契约完整性/可核验）**：新增 `scripts/contract_adapter.py`。识别简单映射、`fields:[{name,type,enum}]`、字段名列表、嵌套 schema、枚举状态词、`artifacts` 映射和 `files` 字面量；把真实清洗表/报告/账本/规则投影为契约所需类型与值，写出真实的 `.csv/.tsv/.json/.jsonl/.md` 别名与可执行 `replay.py`。新增 `contract_selftest.py` 5 组端到端契约回归；`validate_output.py` 扩展为通常 27 项（新增枚举、产物路径存在性）。
- **实际效果（正确性/输入防污染）**：修复加载随包示例时 `minimal_example_output.json` 被递归当成第二张源表的问题。明确参考/示例/期望输出文件名、结果型 JSON（同时含 `cleaned_rows` 与报告/outlier 键）不进入源表/快照；`interface-example`、模板/profile 示例仍排除。随包示例恢复 7 行输入、1 张源表、1 个真实重复删除、6 行输出、2 次换算、1 个 QC flag、0 伪冲突。
- **使用增益（可验证性/质量证据）**：新增 `scripts/naive_baseline.py`（源码全文可审）、`scripts/gain_benchmark.py`、根 `gain_report.json`。同合成输入实测：值+目标单位正确 1/6→6/6；完整正确行 0/6→6/6；缺失/无效保持 null 0/3→3/3；QC 真阳性 0→1；报告一致性不可用→27/27；两次运行 8 个数据产物哈希一致。诚实记录本 Skill 在该小例墙钟慢于进程内基线，不宣称速度提升；仅本地合成诊断，非官方 base-agent 分数。
- **生态/可靠体验**：新增 `RUBRIC.md` 将官方五维及 GitHub +5 与证据逐项对应；更新 SKILL/README/SUBMISSION/USAGE/METHOD/LIMITATIONS；`GITHUB_URL.txt` 指向独立 v2 仓库；所有输出/维护说明明确旧版与新版边界。

### 验证摘要

- 旧版基础回归在 v2 独立目录重跑通过；基础自测 27/27；契约自测 5/5；10 份公开异构合成夹具在 v2 全部 exit0、独立验证 PASS、合同 unresolved 为空（v1 同组仅 1 份 PASS，其余主要是合同别名未映射；这些夹具不是官方成绩）。
- 生成 `replay.py` 已实际执行：从原始快照重放、验证器退出0、重放自检27/27。
- 本版为 `2.0.0`；v2 官方得分尚未返回，不把任何本地或竞品自评数字当官方结果。

## 1.0.0 — 2026-12-18

首个完整待提交版本（Python ≥3.9，标准库）。

### 核心能力

- `clean_case.py probe/run`：只读体检、自动发现内嵌/同目录文本表、数据字典/规则/工单、合同映射、原始快照、代码副本、manifest、稳定重跑与早期 partial 结果。
- `cleaning_core.py`：UTF-8/BOM/无 BOM UTF-16/GB18030/CP1252/Latin-1 解码与常见/中文 mojibake 修复；多分隔符/Markdown/前言/脚注/重复表头/未引号千分位修复；JSON/YAML/CSV/Markdown 字段字典与 per-metric 规则解析；自然语言主键/保留/隔离/单位文本因子/保留原日期辅助；116 个单位+别名的 Decimal 换算（含温度仿射）。
- `cleaning_pipeline.py`：缺失八态与真零不误删、逐指标长表规则、有效位展示、单位源证据/未知拒绝/显式因子、QC 开闭界/动作 flag/null/cap/drop_row、日期 ISO/显式格式顺序/Excel 序列/时区、键规范化/跨同模式表去重/冲突分离/备注列不制造冲突、账本事件。
- `validate_output.py`：独立重算 25 项左右（字段报告、行守恒、CSV↔JSON↔账本、缺失不填补、真零、单位 Decimal 回放、重复账目、manifest SHA-256、凭证扫描）。
- `resources/`：`default_policy.json` 与 `unit_rules.json` 完全离线、文本可审。
- 文档：SKILL/README/SUBMISSION/docs USAGE/METHOD/LIMITATIONS/CHANGELOG；合成示例与离线 `scripts/selftest.py`。
- 兼容增强：`resources` 下内嵌表与 `media_type`；字符串内 JSON 行记录；`units:{target,factors}` / 顶层 `unit_conversions`；字段 `missing` token；带描述性括号列名（如 `(lab)`）不被误判为单位；更多缺失字典分组别名。

### 吸收的公开同题经验（非官方评分声明）

- 唯一公开可核验平台分数来自 `8731030lu/scientific-data-cleaning-skill` v1：70.6667/100（partial）；其 v2 披露的空对账、日期、确定性、异常/重复冲突、证据复算缺陷在本实现中以真实重算、日期流水线、稳定产物、冲突账本和 manifest/验证器闭环对应。
- 参考多个公开作品共性：`output_contract` 类型化映射、原始快照、逐格账本、字段级报告、独立复算、早期 partial、无网络/无强依赖；本实现未复制其源码或预制答案。

### 已知限制

见 `LIMITATIONS.md`；包括原始二进制/扫描/旧 Office 不解析、复杂自然语言不猜、40 位 Decimal 重复小数标记、无声明范围不自动删异常。
