# 实验模块 · `experiment rank`

`fom/experiment.py` 提供可选的离线 Lab 小型排序算法比较，对应设计文档第 5 节
“小型算法独立赛道”的一个可重复子集。它只使用 Python 标准库，不访问网络，不调用
任何模型宿主，也不依赖其他 FoM 模块。模块只在 `args.root/.fom` 下写报告。

> 本实验全部使用**合成数据**，用于检查比较流程、指标口径、训练/推理成本和学习曲线
> 是否真实可跑，不能作为真实用户任务上任何方法优劣的证据。

## 1. 命令行

```bash
python -m fom experiment rank [--seed N] [--report | --no-report]
```

- `experiment rank`：唯一提供的子命令。
- `--seed N`：合成数据随机种子，默认 `20261224`。同一 seed 的数据、训练和排序结果
  可复现；计时字段除外。
- `--report`：写出报告到 `args.root/.fom/experiment-report.json`（默认行为）。
- `--no-report`：不写报告，只返回结果。
- 回调接收宿主提供的 `args.root`（`pathlib.Path`），返回可 JSON 序列化的 dict；模块
  自身不向 stdout 打印内容。

示例（由统一 CLI 宿主入口解析并打印返回的 JSON）：

```bash
python -m fom --root D:\work\demo experiment rank
python -m fom --root D:\work\demo experiment rank --seed 7 --no-report
```

## 2. 合成数据

固定候选工具为 10 个，顺序固定作为原始候选顺序：

`file_search`、`read_file`、`write_file`、`run_command`、`web_search`、
`calculator`、`calendar`、`email`、`database_query`、`memory_note`。

每个工具有一个工具名（中英）、中英描述、参数提示和别名。任务族共 20 个，每个工具
对应 2 个任务族，其中一个整族划入 `dev`，另一个整族划入 `holdout`：

- 每个任务族有 3 条中文模板和 3 条英文模板，配以槽位词和可选的礼貌前后缀；
- 默认每个任务族生成 6 条查询，共 120 条（dev 60 条、holdout 60 条），中英各半；
- **同一任务族的所有改写、所有语言都留在同一组**；开发与保留样本按任务族完全分开；
- seed 只改变槽位、前后缀等表面生成，不改变任务族划分和候选集；
- 所有候选工具在 dev 与 holdout 中都出现，标签是查询对应的目标工具；本实验不考虑
  多工具都算正确的情况（见限制）。

`generate_queries(seed)` 可单独调用查看生成的查询列表。

## 3. 比较的方法

模型特征（7 维，对“查询 × 候选工具”计算）：

| 特征 | 含义 |
|---|---|
| `name_token_overlap` | 查询词元与工具名/中文名词元的覆盖率 |
| `desc_token_overlap` | 查询词元与工具描述的覆盖率 |
| `desc_idf_coverage` | 描述匹配词元的 IDF 占查询总 IDF 的比例 |
| `name_char_cosine` | 查询与工具名的字符 n-gram 余弦 |
| `desc_char_cosine` | 查询与工具描述的字符 n-gram 余弦 |
| `hint_token_overlap` | 查询词元与工具参数提示的覆盖率 |
| `alias_phrase_match` | 查询是否包含工具名/别名短语（0/1） |

比较组：

1. `fixed_order`：始终按固定候选原顺序返回，作为最低参照。
2. `lexical_tfidf`：简单词袋 TF-IDF 余弦基线，查询与固定工具描述（名称+描述）比较。
3. `handwritten_scoring`：手写多语言线索表，按子串/词元覆盖率给每个工具的线索打分，
   最多取前三条命中累加；线索表是人工编写的，不经过训练。
4. `direct_params`：直接指定的小参数线性模型。共享 7 个特征权重
   `PRIOR_WEIGHTS=(1.0, 0.6, 1.0, 0.6, 0.8, 0.5, 1.5)`，每个工具一个偏置（初始为 0），
   共 17 个参数，**不在 dev 上拟合**，相当于“直接给出权重”的模型和平滑先验起点。
5. `fit_zero`：同架构线性 softmax 模型，参数和偏置全零初始化，在 CPU 上用全批量梯度
   下降从零拟合 dev 样本。
6. `fit_prior`：同架构同超参数，但从 `direct_params` 的先验权重和偏置出发，在 CPU 上
   用 dev 样本继续训练（微调先验）。

两个学习模型都是 17 个参数（7 个共享权重 + 10 个工具偏置），训练过程确定、无数值
随机性。

## 4. 指标、成本与学习曲线

每个方法分别在 dev 和 holdout 上报告：

- `top1_accuracy`：正确工具排第一的比例（首选可用率）；
- `top3_hit_rate`：正确工具进入前 3 项的比例；
- `mrr`：正确工具排名倒数的均值；
- `by_language`：按中文/英文拆分的 `n` 与 `top1_accuracy`。

成本字段：

- `training_samples`：训练样本数（未训练方法为 0）；
- `training_ms`：CPU 训练墙钟耗时（未训练方法为 0）；
- `inference_ms_per_query`：在 holdout 查询上重复推理测得的每查询平均延迟；
- `parameter_count` / `parameter_bytes`：参数个数与按 float64 估算的参数字节数；
- `epochs`、`learning_rate`、`l2`：学习模型训练配置；手写方法另有 `cue_count`。

`learning_curve`：

- 学习模型 `fit_zero`、`fit_prior` 分别在 dev 的 10%、25%、50%、75%、100% 嵌套子集上
  重新训练；
- 子集按语言交替、任务族轮转排序后取前缀，保证小样本时也尽量覆盖多任务族与中英文；
- 每个样本量记录 `samples`、`fraction`、`train_top1`、`holdout_top1`、
  `holdout_top3`、`holdout_mrr`、`holdout_by_language` 及训练/推理成本；
- 100% 那一行与完整方法 `fit_zero`/`fit_prior` 的指标一致；
- `non_learned_holdout_top1` 列出非学习基线在 holdout 上的 top1，便于对照。

`summary` 中的最优方法与分数完全由本次运行结果计算，**代码不预设也不硬编码任何
方法获胜**；同分时列出全部并列者。由于样本很少，某次结果中手写、词法或学习模型谁高
谁低都属于实测输出，不是结论。

## 5. 报告

默认写 `args.root/.fom/experiment-report.json`（UTF-8 JSON，`schema` 为
`fom.experiment.report.v1`），内容是返回结果加上 schema 字段，包含数据划分、方法
指标与成本、学习曲线和动态汇总；返回结果中的 `report` 字段给出 `written` 和 `path`。
报告先写临时文件再替换，模块不会写 `.fom` 之外的路径。

## 6. Python API

- `register(subparsers)`：向 argparse 的 subparsers 注册 `experiment` 及其 `rank`
  子命令，绑定回调。
- `rank_command(args)`：CLI 回调，使用 `args.root`、`args.seed`、`args.no_report`。
- `run_experiment(seed=DEFAULT_SEED)`：运行完整实验，返回不包含 `report` 字段的
  JSON 可序列化 dict，不写磁盘。
- `generate_queries(seed=DEFAULT_SEED)`：返回确定性合成查询列表。
- 常量：`TOOLS`、`CANDIDATE_IDS`、`FAMILIES`、`FEATURE_NAMES`、`PRIOR_WEIGHTS`、
  `DEFAULT_SEED`、`REPORT_SCHEMA` 等。

## 7. 测试

```bash
python -m unittest tests.test_experiment -v
```

测试使用 `TemporaryDirectory`，通过 argparse 实际调用 `experiment rank`，检查：
命令行注册与 JSON 序列化、默认报告和 `--no-report`、多语言查询与按任务族划分、
各方法与成本字段合法性、学习曲线一致性、同 seed 确定性、不同 seed 可运行，以及
summary 确实由实测结果计算而非写死。

## 8. 合成范围与局限

- **只有合成样本**：查询模板、槽位和关键词由开发者编写，不是真实用户任务分布；真实
  口音、缩写、错误、多轮上下文和长尾表达没有覆盖。
- **存在设计与评估同源风险**：工具描述、手写线索表、任务族模板和先验权重由同一实现
  编写，词法/手写基线可能因共享措辞而占优或受挫，不能据此推断真实环境中的排序器
  高低。
- **划分规模小**：dev 与 holdout 各只有 10 个任务族、60 条查询，单 seed 的准确率
  波动一格就相差约 1.7 个百分点；没有置信区间、多 seed 汇总或显著性检验。
- **标签单一**：每条查询只给一个正确工具，未实现“多个工具都能完成工作”的多标签
  正确性，也未覆盖召回阶段（正确工具是否进入候选集）和端到端任务完成率。
- **方法范围窄**：只有固定顺序、词法 TF-IDF、手写线索、直接权重小线性模型、CPU
  从零拟合和先验微调；没有通用向量、混合检索、辅助模型重排或真实工具执行结果。
- **模型与超参数固定**：小线性模型的特征、学习率、轮数和 L2 是预先选定的，没有在
  独立验证集上调参；`fit_prior` 与 `fit_zero` 使用相同训练配置，比较只代表这一组设置。
- **成本只测 CPU 算法开销**：`training_ms`/`inference_ms_per_query` 是单机墙钟时间，
  受负载影响、重复次数有限；`parameter_bytes` 只是 float64 参数体积估算，不代表进程
  总内存、宿主延迟或人工维护成本。
- **动态排名不构成结论**：summary 只描述当前合成运行；即使某方法领先，也不证明它在
  真实任务、其他语言、其他模型或长期使用中更优。后续需要用真实任务样本、按任务族与
  时间分开的保留集和多次重复运行再验证。
