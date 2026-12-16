# 认知智能前沿技术与实践 期末项目

预测 Anthropic 是否在 **2026年12月15日美东23:59前挂牌并开放交易**。

主预测仍按**美东2026-10-14日终**补录，实际补录日期为2026-10-27：
最终意见池为 **75.6%（Yes）**，市场历史价格 **71.5%**，未校准证据模型 **82.0%**。
指定假设下的敏感性范围为 **68.1%–82.8%**，没有80%覆盖率保证。
算法和数据都已更新，不能把旧版79.4%到75.6%的变化全部归因于新闻。

结果已于2026-11-19揭晓：Anthropic于11月18日定价、11月19日挂牌并开放交易，本题结算 **Yes**。
为汇报“新增证据如何改变预测”，另补充了**美东2026-11-10日终的挂牌前离线回放**
（`data/replay/2026-11-10/`）：证据模型V4为 **95.04%**，与同日市场按0.35权重意见池后为
**96.88%（Yes）**；P(≤11/19)=**32.73%**，P(11/19或11/20挂牌)=**62.59%**，条件中位日11/20。
该回放只使用11月10日及之前的证据，**是事后进行的判前信息快照分析，不是实时预测**，
也不修改10月14日主预测。

## 从这里阅读

- [当前项目报告](docs/项目报告.md)：随流水线从forecast.json生成。
- [结果记录与主预测事后评分](data/updates/2026-11-19.json)：2026-11-19挂牌结果、Brier与LogLoss。
- [11月10日回放预测](data/replay/2026-11-10/forecast.json)与[逐版贡献](data/replay/2026-11-10/contribution.csv)。
- [代码审查与优化记录](docs/代码审查与优化记录.md)：问题、修复与剩余局限。
- [10月14日补录记录](docs/2026-10-14补录.md)：来源、价格变化与时间口径。
- [当前算法原理](docs/项目原理说明.md)：公式与概率口径。
- [最终预测数据](data/processed/forecast.json)：schema_version=2。

10月7日原始产物、图表与文档完整保存在 `data/archive/2026-10-07/`。
`docs/第XX小组-项目期末报告.docx` 与 `docs/项目原理说明.docx` 可由当前Markdown重新生成。
正式提交前仍需核对排版与页数（正文不超过8页，参考文献与附件另算），并填入真实组号与成员姓名。

## 复现

Python 3.10+；本次验证环境为Python 3.13.5、NumPy 2.2.6、Matplotlib 3.10.5。

    python -m pip install -r requirements.txt
    python -X utf8 scripts/run_pipeline.py --as-of 2026-10-14
    python -X utf8 scripts/build_replay_2026_11_10.py
    python -X utf8 scripts/make_figures.py
    python -X utf8 scripts/build_report_markdown.py
    python -X utf8 scripts/build_report_docx.py
    python -X utf8 -m unittest discover -s tests -v

数据已保存，分析、出图、报告生成不需联网。可从任意目录用入口脚本的绝对路径运行。
固定种子20261007。回放脚本为纯离线分析，只读11月10日快照与来源清单，不读取结果记录，
只写入 `data/replay/2026-11-10/`。主流程入口会覆盖当前分析、图表与Markdown报告；历史留档请单独保存。

重新补采指定信息日：

    python -X utf8 scripts/backfill_market.py --as-of 2026-10-14
    python -X utf8 scripts/run_pipeline.py --as-of 2026-10-14

默认使用系统网络环境；需要本地代理时可设置：

    $env:PJ_PROXY = "http://127.0.0.1:7897"

`collect_polymarket.py --as-of ...`是补采入口的兼容别名。新版采集使用官方Data API v2、
显式时间范围、分页、有限重试和TLS证书验证。全部活跃节点采齐后才发布快照。
不覆盖原始Gamma快照，也不将当前盘口、成交量或流动性混入历史数据。

单个分析脚本支持环境变量 `PJ_AS_OF` 和 `PJ_PROCESSED`（输出目录）。
新信息日必须先补采，并核对事件是否已挂牌、当前流程与假设，不能只改日期就当成在线更新完成。

## 方法

![流程图](figures/fig0_pipeline.png)

1. 以合约标注日期构建期限CDF，保留原始价格与UTC元数据。
2. 证据模型模拟说明会、路演、定价与挂牌，处理节假日、延期和失败吸收态。
3. 市场拟合模型仅作诊断，12/15目标节点留出。
4. 最终将**未校准证据模型**与目标市场价格做log-odds意见池，模型权重0.35。
5. 11月10日回放按V0→V4固定顺序加入判前证据，分解其对截止日概率与挂牌时点的增量。
6. 输出概率分桶、条件情景、敏感性、9张图（fig0–fig8）与当前报告。

两个来源可能共享新闻，意见池不声称独立。权重未做样本外验证，拟合损失不是预测准确率。
市场也能从期限CDF推算同类条件概率，中间日期需要插值或流程假设。
V0–V4是固定顺序的累计消融，不是Shapley值或因果效应；V4无新增独立事件，只把同日证据
进一步反映为完成信心，没有为命中11月19日反向调参。

## 目录与职责

| 路径 | 内容 |
|---|---|
| `scripts/run_pipeline.py` | 一键离线复现 |
| `scripts/project_config.py` | 根目录、信息截止、合约日期 |
| `scripts/backfill_market.py` | 历史补采与原始响应留存 |
| `scripts/build_evidence_index.py` | 合并已保存新闻及核实补录 |
| `scripts/analyze_term_structure.py` | CDF、危险率、历史面板与跳变 |
| `scripts/model_core.py`、`exchange_calendar.py` | 模拟引擎与交易日历 |
| `scripts/milestone_model.py` | 不拟合市场的证据模型 |
| `scripts/calibrate_model.py` | 市场诊断、留出、意见池与情景 |
| `scripts/build_replay_2026_11_10.py` | 11月10日挂牌前离线回放、V0–V4顺序消融与完整性校验 |
| `scripts/make_figures.py`、`make_pipeline_figure.py` | 生成9张图（fig0–fig8） |
| `scripts/build_report_markdown.py` | 当前报告模板及结果渲染 |
| `scripts/build_report_docx.py` | Word构建器，导出后需检查排版 |
| `data/raw/backfill/2026-10-14/` | 原始响应、规范化价格、快照和采集清单 |
| `data/raw/backfill/2026-11-10/` | 11月10日回放使用的历史市场快照（排他截止11/11 05:00 UTC） |
| `data/updates/2026-10-14.json` | 核实证据、发布时间和排除项 |
| `data/updates/2026-11-19.json` | 挂牌结果与10月14日主预测事后评分（不参与预测生成） |
| `data/replay/2026-11-10/` | 回放预测、来源清单、V0–V4结果、贡献表、CDF与完整性检查 |
| `data/processed/` | 当前分析与forecast.json |
| `data/archive/2026-10-07/` | 优化前完整产物与文档 |
| `tests/test_prediction.py` | 18项关键回归测试 |
| `tests/test_replay.py` | 回放信息隔离、PAVA、版本参数、贡献数值与主预测哈希测试 |

旧的 `model_summary.json`、`model_vs_market.csv`、拼写错误的 `anthopic_term_structure.csv`
已归档，避免与当前输出混淆。当前使用baseline_*、final_model_vs_market.csv及forecast.json。

## 交付前仍需完成

- 填入组号、姓名、实际分工和AI使用说明。
- 核对当前报告Word/PDF正文页数与图表排版，必要时压缩篇幅。
- 汇报时说明11月10日回放为事后分析，区分“10月14日主预测评分”与“回放新增证据贡献”。
- 单一事件不能验证概率校准，不把回放命中11月19日解释为事先精确预测。
