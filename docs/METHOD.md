# 方法、公式与证据链

## 1. 设计目标

以「每个字段的处理有规则与依据；清洗表可直接下游使用；逐记录/逐字段可复算」为验收核心，针对汇总表转录，选择**非破坏、保守、可逆、可对账**的流水线，而不是通用统计插补脚本。

优先级：实际显式清洗工单/字段规则 > 实际数据字典 > 经审阅 profile > 内置保守默认。冲突时绝不静默修改；未知项留账本与 uncertainty。

## 2. 顺序与依据

1. **只读盘点**：原字节 SHA-256、解码证据、case/output_contract、实际表/字典/规则/工单内容。
2. **发现与解析**：解码 → 归一文本 → 分隔符 → 前言行/脚注/重复表头 → 行/列/形状问题账本；修复只在无歧义模式。
3. **规则解析**：字段规格（类型、别名、角色、单位、目标、范围、缺失码、日期格式、动作、精度）＋全局键/去重/冲突/异常/文本辅助。规则每条带 JSON 路径/文档路径来源。
4. **逐格清洗**：缺失分型 → 数字/日期/文本解析 → 源单位/目标单位 → 显式因子转换 → 声明 QC 上下界与动作 → 声明舍入 → 结果与事件。
5. **分组去重**：同核心模式跨表联合（可选注释列补空）→ 显式/推断真实键 → 表示规范化 → 观测签名比较 → 保留/删除/冲突处理 → row_map 与组账目。
6. **报告与输出**：唯一账本汇总字段问题、缺失、异常、重复、转换；写清洗 CSV/JSON、规则、快照、代码、自检、合同。
7. **独立重算**：验证器不相信报告，读账本/最终表/事件逐项重算；不通过则 fail。

## 3. 缺失/删失/真零本体

| `missing_class`/状态 | 例 | 清洗表 | 进入 raw missing count? |
|---|---|---|---|
| `missing_blank` | 空、纯空白 | null | 是 |
| `missing_token` | NA, N/A, NaN, null, none, missing, —, 未报告, 字典 entry_missing | null | 是 |
| `sentinel_missing` | -999,-9999,-99999（默认仅范围外）或声明哨兵 | null | 是 |
| `not_measured` | 未检测、未测、not measured/tested | null | 是 |
| `not_detected` | ND, N.D., not detected, 未检出，字典 not_detected 组 | null | 是 |
| `left_censored` | <LOD,<LOQ,BDL,BLQ,低于检出限,<数值 | null；ledger `limit` 为界/字典 LOD | 是 |
| `right_censored` | >数值、above limit | null；ledger `limit` | 是 |
| `invalid_token` | 字典 invalid_or_unparseable 的 token | null、parse_error、invalid_source_count | 否（invalid 另计） |
| `invalid_numeric_format`/无效日期 | abc、坏日历日期 | 默认 null、parse_error；明确保留原值规则除外 | 否（invalid 另计） |
| `true_zero` | 数值 0/0.0 | 数值 0 | 否 |

- 默认哨兵仅当没有声明数值范围包含该值。显式 `missing_codes/sentinel_values` 优先。`0` 永不作为哨兵。
- `<LOD` 的数值界取字典/字段 `lod`，`<0.05` 取 0.05；只作审计/删失模型界限，不填补、不换算成 0。
- 清洗表 null 表示缺失/删失/无效的规范合并视角，具体原因在 cell_audit 与 quality_report。

## 4. 数值与有效位

- 所有数值计算用 Python `decimal.Decimal`（转换上下文默认 40 位），避免二进制浮点。JSON 数字在安全有限时输出 int/float 等值；CSV 使用 `format(Decimal,"f")` 保留源有效位尾零。
- 支持 Unicode NFKC（全角数字/符号）、Unicode 负号、小数逗号/点、千分位（逗号/空格/点）、科学计数 `e/E`、`×10^`、上标、主值±不确定度（主值入表、uncertainty 在 ledger）。
- 小数逗号列证据：一个明确的 `7,2`/`0,050` 模式即视为该列可能混有注入的小数逗号；`1,250` 在此类列解析为 1.250；无逗号证据时 `1,250` 作为千分位。`0,050` 永不解释为 50；单点保留为点小数，不因同列有逗号证据被误解为 EU 千分位。显示规范与解析在 `numeric_normalize` 事件留原拼写。
- 舍入仅在规则 `decimals` 明确时量化（默认 ROUND_HALF_UP，可声明 half-even）；记录 before/after 与模式。未声明不舍入。

## 5. 单位转换公式与边界

对线性单位：

```text
base = value * factor_source + offset_source
target = (base - offset_target) / factor_target
等价为 target = value * factor_combined + offset_combined
factor_combined = factor_source / factor_target
offset_combined = (offset_source - offset_target) / factor_target
```

- 单位表以 base 和 factor 存精确十进制。质量浓度 base g/L 示例：`mg/L=0.001`, `µg/mL=0.001`（数值相等，标签不同也记转换事件 factor=1）, `µg/L=1e-6`, `mg/dL=0.01`, `ng/mL=1e-6`, `g/L=1`, `g/dL=10`, `mg/mL=1`, `kg/m3=1`, `g/m3=0.001`, `µg/m3=1e-9`。
- 温度用标准仿射：K=C+273.15；F=(K-273.15)*9/5+32，反向；保留精确路径与公式说明。
- 压力/质量/体积/长度/时间/能量/放射性/比例/摩尔浓度等使用同一 base；`%`→`1` factor0.01，`ppm/ppb` 仅在同质量分数维内转换，不自动跨到 mg/L。
- 若工单明确授权 (如稀释水 `ppb→mg/L ×0.001`)，写入 `custom_unit_maps`；事件 `dimension="explicit_case_factor"`，factor/offset/来源路径一应记录。没有规则的跨量纲（质量浓度↔摩尔浓度）拒绝并置 null + uncertainty。
- 转换重复小数在 40 位上下文下产生，事件标 `inexact_division_under_decimal_context`；若未声明 decimals，保留上下文结果并在 flags/uncertainty 可见，绝不假称无限精度。

## 6. QC/异常动作

对声明范围 `[min,max]`（默认闭；可开边界）：

```text
out_low  = min exists and (v < min or (v == min and not min_inclusive))
out_high = max exists and (v > max or (v == max and not max_inclusive))
```

- 数值在目标单位下判界；范围若声明不同 `qc_unit` 则先在 Decimal 下换算界。
- `flag/retain`: 保留数值；ledger `out_of_range=true`、flag `qc_out_of_range_low/high`、quality `valid_flagged`；报告 `outliers.events` decision=flag。
- `null/exclude_value`: clean=null、quality=invalid、`qc_exclude_value_set_null`，不填补；不计入 raw missing（raw 并非缺失，而是 QC 排除；report out_of_range_count 与 invalid_source_count 统计）。
- `cap/clamp/winsorize`: 取对应边界，旧/新值事件 `qc_cap`，ledger changed/converted 等；若范围不完整不能 cap 则保留原值并 flag。
- `drop_row`: 标记 `force_drop_row`，行 outcome=`removed_qc_invalid` 不计入 retained，行守恒计入 removed_qc_invalid_rows；不丢原快照。
- 不基于 IQR/MAD/z-score 自动盖帽/删改（题面明确不许推断总体统计/分布驱动的自动处理；可选诊断也不会改值）。

## 7. 去重与冲突逻辑

### 键

- `primary_key`（profile/工单/字典）> `role=primary_key` > `identifier/time + metric` 推断；过度通用的 `record_id` 等仅在没有具体标识时使用。长表必须包含 `metric`；unit 不进入去重键（单位写法等价在清洗后比较）。
- 规范化：NFKC、casefold、空白折叠/去首尾、分隔符 `_ - /` 统一去除用于 loose key；整数型标识 `001` 与 `1` 松散等价。保留主键原始显示值（除 NFKC/trim 外不改写），匹配用 strict/loose 两种视图。
- 任一分量 null → 不参与分组，outcome `kept_incomplete_key` + uncertainty。

### 签名

- 比较除键列和注释列（note/remark/comment 等）外的所有观测列；数值签名 = `("number", canonical Decimal)`，缺失签名保留 missing_class/删失界；文本/日期按清洗后规范值。笔记差异不把等值观测变冲突。
- 所有观测签名等价 → `exact_normalized_duplicate`（严格键完全一致）/`approximate_duplicate`（仅 loose 键/表示不同）；不等价 → `key_conflict`。
- 观测等价比较忽略单位标签差但清洗后数值等价（如 `1.25 mg/L` 与 `1,250 µg/mL` 都→1.25 mg/L，但 `mg/L` vs `µg/mL` target mg/L）：若同一目标量其 Decimal 等则视为重复。

### 保留与冲突

- 默认 most_complete：非空观测数最多 → invalid 少 → 原顺序早 → changed 少 → 来源优先。`first/earliest`、`last/latest`、`prefer_source` 可覆盖。保留依据写入 duplicate group。
- 一致重复：保留代表，其余 outcome=removed_duplicate、记录 kept_record_id/规则/组；原行仍在账本可恢复。
- 冲突：默认 provisional_best_flagged：保留代表（标 `kept_provisional_conflict`、review_required=true），其余 `removed_duplicate_conflict`；group 里列 conflict_fields 与两侧 raw/clean 值；uncertainty 要求人工复核。quarantine：所有成员 `held_conflict_review`，不进清理表，行守恒 held_conflict_rows；不宣称成功干净。
- 明确 keep_first/last/prefer_source 冲突策略时按该策略选代表但仍标记冲突/待复核，不把冲突当相同观测。

## 8. 跨表

- 默认按「去掉注释列后的核心列模式」分组；同核心模式多表合并为一张清理组（可选 note 列在缺表行标合成空列，不算原始缺失）；不同模式保留为独立清理组，主组按保留行数最多选为 `cleaned.csv`。
- `relation="concat_all"` 强制所有表入一组并补齐列；仅当 profile/工单确认可合并时使用。各表原始行数、各 group row_flow、source_tables、record_id 前缀保留可追溯。
- `primary_key` 同核心多表同一套键与保留策略；不按表名或行号猜测跨表观测。

## 9. 报告—结果对账不变量

验证器 `validate_output.py` 实际检查（以满足的检查数计，v1 通常 25 项，v2 通常 27 项）：

1. `required_files` 全部存在；核心 JSON/JSONL 可解析；所有 JSON 数字有限。
2. `case_id` 在 result/snapshot/cleaned_data/report 一致；status 为内部值或合同允许的诚实状态词（complete/completed/ok/success/passed/partial/needs_review/incomplete/error/failed 等），partial 不得映射成成功词。
3. `output_contract_coverage` 每字段在 result 顶层；声明 JSON 类型匹配（string/array/object/number/boolean）；无 unresolved；枚举值在允许集合；字符串中声称的 `.csv/.tsv/.json/.jsonl/.md/.py/.txt` 相对产物真实存在。
4. `retained_rows == sum(cleaned_data.tables.rows)`；总体/逐组行数守恒；`row_map` 与 cell_audit 行 outcome 计数一致。
5. `cell_audit_real_raw_cells == sum(raw rows × raw cols)`；合成补列单列不混入原始计数；report input_rows 与快照一致。
6. 重算 raw stats：`raw_rows, raw_missing_count, missing_by_reason, invalid_source_count, out_of_range_count, conversion_count, rounded_count, changed_count` 与报告逐字段等；重算 output rows/missing 数/率，误差 0（率六位四舍五入一致）。
7. 实际 `cleaned_data.json` 每个 retained record/column 值等于账本 kept cell 的 clean；root `cleaned.csv` 为主组字节副本；每张清理 CSV 表头/行数/逐格（Decimal 等值）与账本一致，含尾零有效位。
8. 保留行中任何原 missing_class/删失/无效 parse_error 均 clean=null（明确保留原值规则除外）；无任何 impute/fill_mean/fill_median 动作；保留真零数值仍为 0。
9. 每个 `converted=true` 单元格有对应 unit_convert 事件，数量相等；非温度事件的 `raw * factor + offset == result`（60 位 Decimal 重放，容差 1e-30；声明舍入需有配套 round_decimal 记录）；温度结果有限且账本一致。
10. 重复组 `len(dropped)+(kept?1:0)==len(members)`，非冲突组必有 kept，冲突组 review_required；报告 removed 与 row_map `removed_duplicate*` 一致。
11. transform_log seq 从1连续；manifest 存在时列出的每文件 SHA-256/字节数与磁盘一致；生成物无凭证样字面量。
12. 自检失败即 overall=fail；skill 内运行引擎在生成 manifest 之前先自检一次、写 final result 后再自检一次；评测/复核可再跑 validator 验证 manifest。

## 10. 本地合成对照（不是官方分数）

`work/baseline_compare.py` 对自造 `water_long` 28 行、注入存储/单位/缺失/重复/QC 故障的案例对比典型朴素脚本（trim、numeric errors→NaN、列均值填补、仅删整行完全重复、不读字典/不做单位/QC）与本 Skill。实际运行结果见 `SUBMISSION.md` 第3节：目标保留25行，朴素28；目标移除3重复行，朴素0；目标7个 null 单元格，朴素在 value 字段保留0；朴素对3个可解析成 NaN 的数值单元格做均值填补（且把 -999 当数值、<LOD/NA/abc/未知单位处理错误）；目标6次单位换算，朴素0；目标3个显式 QC 事件，朴素0；真零2个均保留；本 Skill 自检25/25，通过；朴素无字段级对账/规则/原始账本。此为合成对照，**不是平台白板或隐藏案例得分**。

**v2 随包可复跑对照**：`scripts/gain_benchmark.py` 在随包 7 行合成示例上同时运行 Skill 与 `scripts/naive_baseline.py`，写根 `gain_report.json`。朴素基线是常规表级处理（casefold ID、修复可见 µ 符号乱码、数值强制、均值填补、规范键去重），无单位换算/QC/账本/复算。v2 实测：值+目标单位正确 1/6→6/6，完整正确行 0/6→6/6，缺失/非法 null 0/3→3/3，QC 真阳性 0→1，需人工修正记录 6→0，报告一致性不可用→27/27，两次 8 个数据产物 SHA-256 一致；最终生成时本机 Skill 子进程约 1.34–1.39 秒、基线进程内中位约 0.00016 秒（时间会波动，以报告为准），**不宣称该小例更快**。基线由本项目透明编写而非官方 base-agent，不能外推官方提升率；正式效果/增益以平台固定案例对照为准。

### 10.1 v2 合同适配与泛化回归

`contract_adapter.py` 仅投影/落盘已有真实结果：支持字段到类型、`fields:[{name,type,enum}]`、字段名列表、JSON Schema 类型/枚举、嵌套 `artifacts`、`files` 字面量和字面产物路径。`status` 依合同词表映射，真实 partial 不伪装成功。未知字段仍可 unresolved→partial。`contract_selftest.py` 5/5 端到端（简单别名+replay、嵌套 artifacts/counts/sources、JSON Schema、fields 列表、字段名数组），每组独立校验 PASS。10 个公开仓库合成异构夹具单独批量诊断：v1 仅 1 个 validator PASS；v2 10/10 exit0、27/27 PASS、unresolved 全空（仅本地泛化测试，并非官方三案例）。

### 10.2 参考输出防污染（v2 正确性修复）

输入发现现在排除明确的示例/期望/参考输出文件名及结果型 JSON；原始快照也跳过参考输出。修复前随包 `examples/minimal_case.json` 与示意输出同目录运行时，`minimal_example_output.json` 的 `cleaned_rows` 与 `outliers.events` 被误当源表，导致 14 行输入/伪冲突；修复后只发现真实 `dirty` 表，7→6、1 重复删除、0 冲突、2 换算、1 QC flag，独立校验 27/27。示意输出不是正式答案，也不应反过来变成输入。

## 11. 公开同题作品调研的量化结论（仅公开证据）

调研了 GitHub 搜索返回的同题公开仓库（`challenge-a0e888fa`/题目名，反复去重后 20+ 个相关仓库，克隆/审阅 11 个较完整作品）：

- 唯一公开披露的官方分数是 `8731030lu/scientific-data-cleaning-skill` 的 v1：**70.6667/100，outcome=partial**，评语 “Solid — refine for a more complete and rigorous solution.”；其 v2 未披露新官方得分。v2 工作再次检索/刷新公开仓库（含 `starbilibili` v2、`liang-92`、`ferrage110034`、`Larry-Fr` 等），仍未发现其他更高官方分披露。其余仓库的合成自评不能当榜单分数。
- 该 v1 的披露缺陷（空断言、日期名义实现、重跑不确定、异常三判据/动作、重复冲突、证据复算不足）及其他较完整仓库的共性（output_contract 类型化、原始快照、逐格账本、独立复算、异常降级）已吸收到本 Skill 的验证器/流水线。
- v1 本作品已获平台正式结果 **71.6667/100 partial**（attempt 168993，harbor_errors=0）；高于上述公开唯一早期基线 1.0000 分，但仍是 partial，且详细分项日志本账号无权读取。v2 不声称必然提分；工程改动集中在可回归的合同完整交付、输入防污染和可验证增益证据，官方最终分以平台返回为准。
