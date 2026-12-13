# 产品阶段 6：搜索性能与自适应预算

阶段 6 在现有 fast/normal/thorough 三档基础上，让布局器根据层次结构、模板复用
和候选重复性调整实际搜索工作量，不新增布局入口。

## 自适应父级策略

`hierarchy_parent_strategies` 按规模和 effort 决定父级候选：

| 条件 | 实际策略 |
|---|---|
| fast | 跳过层次父级候选 |
| 只有一个一级模块作用域 | 只尝试 balanced |
| normal，且节点数超过扁平阈值 × 4 | 只尝试 balanced |
| normal 小电路或 thorough | 尝试 balanced + connectivity |

因此 normal 大型层次电路不会同时执行两个高成本父级搜索；thorough 仍保留完整比较。

## 模块模板缓存

`HierarchyLayoutCache` 在一次布局搜索内保存：

- 模板签名
- 模板归一化位置
- 代表实例
- 命中与未命中次数

balanced 与 connectivity 父级策略共享同一个缓存。相同模块在第二个策略中直接复用，
不再重新执行内部结构布局。缓存统计写入 `layout_search.json` 的
`hierarchy_trials`。

缓存键包含元件类型、物理宽度、settings、custom string 和局部连接索引。实例名、
标签和外部连接名称不参与签名；常量值或元件配置不同则不会错误复用。

## 重复候选与预算诊断

- 两种父级策略即使生成相同 slots，也只执行一次实际路由与回读。
- 被跳过策略仍写入 `hierarchy_trials`，记录
  `duplicate=true` 和 `duplicate_of`。
- 搜索成功时报告 `completion=accepted`；预算耗尽但已有合法候选时报告
  `accepted_with_budget_exhausted`。
- 搜索失败区分 `budget_exhausted`、`quality_protected` 和
  `no_legal_candidate`。

## rv32i_hierarchical 实测

562 元件层次网表：

| effort | 层次策略 | 模板缓存 | 实际候选 |
|---|---|---|---|
| normal | balanced | 3 templates / 0 hits / 3 misses | balanced-columns+refine |
| thorough | balanced + connectivity | 第二个策略复用全部 3 个模板 | balanced-wide+refine |

thorough 的 connectivity 试放没有新增模板布局，缓存报告为
`templates=3, hits=3, misses=3`。

## 验证

- 相同模块模板在父级策略间复用。
- normal 大电路只生成 balanced 策略。
- thorough 生成两个策略但共享内部布局。
- 相同策略结果不重复路由。
- 模板签名区分不同 settings/常量。
- 层次失败不阻止普通 channels 候选。
- 预算、质量保护和普通无合法候选使用不同失败类型。

阶段 6 当前实现覆盖单次搜索内的自适应策略、模板缓存、候选去重和预算诊断。
跨进程持久缓存和按实际拥塞历史学习预算留给后续性能迭代。

全量回归：367 项通过，退出码 0。
