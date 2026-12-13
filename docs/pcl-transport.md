# PCL 产物传输结构

PCL 不再仅以扇出数量决定是否创建主干。对每个生产者产物，布局器根据真实消费引脚在阶段和横坐标上的分布生成五类候选，再用预计布线成本选择。

| 结构 | 适用几何 |
| --- | --- |
| Direct | 单消费者，或比任何共享结构都更短的一对一连接 |
| Local Trunk | 消费者集中在一个局部消费区域 |
| Global Trunk | 消费者广泛分布，但共享主干仍比多级分发更便宜 |
| Hierarchical Tree | 消费者形成两个或更多密集消费簇，局部分发优于贯穿全板的长主干 |
| Feedback Loop | 存在跨阶段时序回传，单独反馈主干能减少公共路径和反向绕行 |

## 预估成本

候选成本由以下部分组成：

- 主干纵向覆盖长度。
- 生产者到主干的接入距离。
- 各消费者到主干阶段的横向分支距离。
- 每个消费簇内部的局部树长。
- 跨阶段反馈回传距离。
- 跨过布局阶段的累计连接需求，作为拥塞近似。
- 不同结构的小型固定开销，用于避免近似成本并列时无意义地增加结构复杂度。

消费簇按真实消费者引脚排序；横坐标间隔超过局部阈值，或阶段跨度较大时，分成不同消费簇。

## 虚拟线段交叉与增量优化

每个传输候选还会生成一组轻量虚拟正交线段：

- Direct 使用生产者到消费者的 L 形线段。
- Local/Global/Feedback Trunk 使用生产者接入、纵向主干和各消费者分支。
- Hierarchical Tree 使用生产者到消费簇中心的连线及各簇内分支。

进入交叉计算前，每个产物的虚拟线段会先删除零长度段、合并连续或重叠的共线段，并对同一产物对的预计交点去重。两个产物 `a,b` 的去重交点数记为 `k_ab`，边际交叉成本使用平方根，而不是线性交点或简单的产物对布尔值：

```text
C_cross = w_x * sum(sqrt(k_ab))
J = sum(C_self(a)) + C_cross
```

这里 `k_ab` 保留同一产物对的重复几何交点，但每次额外交点只获得递减的边际惩罚，避免 Hierarchical Tree 因虚拟线段更多而被不公平淘汰。

选择过程使用离散坐标下降：

1. 按消费者数量、消费分布跨度和 Net ID 排序，增量加入产物并计入已选线段的交叉。
2. 每一轮逐个移除产物原有虚拟线段，评估所有候选的 `Delta J = Delta C_self + Delta C_cross`。
3. 只有 `Delta J < 0` 时才接受新结构。
4. 一整轮没有修改时提前终止，防止不同产物之间来回振荡。

增量更新用于消除“先选择的产物占用了更好的结构，后选择的产物只能接受差结构”造成的局部最优。虚拟预测只参与布局决策，最终有效性仍以真实布线、DRC、LVS 和 v16 回读为准。

## V0 与 V1 两级虚拟布线

| 阶段 | 时机 | 使用的数据 | 作用 |
| --- | --- | --- | --- |
| V0 拓扑虚拟布线 | 元件布置前 | 生产消费阶段、计划消费顺序 | 选择五类传输结构并规划主干阶段 |
| V1 物理虚拟布线 | 初步布置后 | 真实 footprint 引脚、主干轨道、元件本体和当前间距 | 优化实际引脚顺序、主干连接和局部元件顺序 |
| Detailed Routing | V1 后 | 最终坐标和合法轨道 | 用 MazeRouter 完成真实可验证布线 |

V1 会为当前每个产物建立真实坐标下的虚拟正交线段，并统计交叉和穿过元件本体的预计冲突。元件顺序优化只尝试同一阶段内、高度相同且不属于寄存器 bank 的相邻元件交换；只有 V1 局部成本严格下降时才接受。寄存器 bank 的连续位序和等距约束保持不变。

V1 仍发生在 Detailed Routing 之前，因此没有退回“先把坐标完全固定、再尝试补救布线”的传统顺序。V0 负责关系优先的宏观规划，V1 才负责物理坐标下的预测修正。

V1 逐对统计所有不同交点，同一坐标出现多次只计一次。每次试交换都重新统计全板虚拟线段与元件本体的冲突，包含不直接连接这两个元件的信号。增量总成本保留完整精度，最后与独立重算结果校验，输出时才取六位小数。

## 路由落点

- Direct 和 Hierarchical Tree 不预留单条全局主干。
- 分层树按最终引脚位置重新分簇，旋转布局先还原坐标轴。每簇先接最靠近中位点的引脚，再从该簇的接入线附近和已完成的局部分支接出其余引脚。物理分簇不足两簇或布线失败时使用普通分支树。失败时先撤回该网络上已试接的线段。
- 工坊使用 `--pins` 时，V0 排序直接读取端口指定行，V1 不交换端口。布局器保持从左向右的数据流，按主干通道和内部元件的实际边界确定端口列，再进行详细布线。
- Local Trunk、Global Trunk 和 Feedback Loop 可以预留一条主干轨道。
- Local Trunk 可在生产者阶段和最早上需要消费者之间选择主干阶段。
- Global Trunk 在可行消费阶段中选择预计成本最低者。
- 无前向消费者的反馈网络使用消费阶段之前的独立反馈主干。
- 所有结构最终仍经过共享树布线、DRC、LVS 和 v16 回读。

## 候选保留

标准档运行 6 个 PCL 候选：

```text
4 × 原有主干规划（两种方向、两种间距）
2 × 五结构成本选择（两种方向）
```

快速档只运行 1 个原有基线候选。精细档运行 4 个原有候选和 4 个成本选择候选。原有候选不会被删除，最终从所有合法结果中按实际布局评分选优。

## 轨迹

`layout_debug/pcl.json` 中：

- `transport_policy`：`legacy` 或 `cost`。
- `transport_counts`：本候选实际应用的结构数量。
- `products[*].transport`：五类结构中的预估最低成本选择。
- `products[*].planned_transport` 为候选提交给详细布线器的计划。
- `products[*].transport_applied` 为实际采用的结构。预留主干或分层树未能采用时标记为 `branch_fallback`。
- `routed_clusters` 记录实际按分层树布通的网络及各自的簇数。`routed_trunks` 记录实际布通的主干。
- `trunk_guides` 按网络记录预留类型、是否纵向、固定坐标、起点和终点，使用导出电路坐标。使用引脚定义时，`pin_lock.phase` 为 `before_routing`，`pin_lock.reserved` 记录规划的轨道，实际采用的主干见 `routed_trunks`。
- `products[*].transport_cost`：估计成本。
- `products[*].transport_crossings`：增量选择时与已选产物虚拟线段的预测交叉数。
- `products[*].transport_clusters`：消费簇数量。
- `products[*].transport_candidates`：五类候选的成本，不适用的结构为 `null`。
- `transport_prediction.initial_global_cost` / `global_cost`：优化前后全局预测成本。
- `transport_prediction.virtual_crossings`：所有去重后的产品对交点数。
- `transport_prediction.virtual_crossing_pairs`：存在预计交叉的产物对数。
- `transport_prediction.rounds`：每轮修改数和全局成本变化。
- `transport_prediction.tree_selected` / `tree_applied`：Tree 预估选择数和实际应用数。
- `transport_prediction.virtual_seconds` / `routing_seconds`：虚拟规划与后续 MazeRouter 耗时。
- `transport_prediction.v1.initial_cost` / `global_cost`：初步布置前后的物理虚拟成本。
- `transport_prediction.v1.modifications`：实际接受的元件顺序交换数。
- `transport_prediction.v1.virtual_crossings` / `obstacles`：物理虚拟交叉和穿过元件实体的预计冲突。
- `transport_prediction.v1.seconds`：V1 物理虚拟布线耗时。
- `transport_prediction.routing_diagnostics.astar_expansions`：A* 搜索节点扩展总数。
- `transport_prediction.routing_diagnostics.max_net_astar_expansions`：单网络最大扩展数。
- `transport_prediction.routing_diagnostics.ripup_attempts`：Rip-up & Reroute 拆线数量。
- `transport_prediction.routing_diagnostics.trunk_access_failures`：主干接入失败次数。
- `transport_prediction.routing_diagnostics.pin_escape_failures`：引脚逃逸失败次数。
- `transport_prediction.routing_diagnostics.top10_astar_nets`：A* 扩展最多的 10 个网络。

## RV32I 修复后复测

使用 `examples/rv32i.v`、扁平架构板和标准档，两次选中的都是 `pcl-4`。修复后面积从 164,107 降至 162,212，导线总长从 53,475 降至 53,149，交叉从 5,348 降至 5,206，转弯从 2,627 降至 2,588。导出电路已通过 500 周期回读验证。

修复后 V1 接受 55 次交换，增量成本和全量重算同为 252,493.381812。交点计数方式已修正，虚拟成本不能直接与历史数据比较。12 个分层树计划中有 7 个按簇布通，其余 5 个回退为普通分支。104 个主干计划中有 91 个按预留轨道布通。另一个旋转候选 `pcl-5` 有 18 个网络未布通，已被淘汰。

## 修复前的 RV32I 观察（历史数据）

旧版 Tree 应用数按计划统计，不能用于判断详细布线是否真正按簇接线。

normal 档在 RV32I 上同时保留旧候选和成本选择候选。当前成本选择候选 `pcl-4` 的结果为：

```text
面积       212,170 -> 164,107
导线长度    60,703 -> 53,475
交叉         4,727 -> 5,348
```

它降低了面积和线长，但交叉增加，因此不能视为全面优于旧路线。当前实现保留两种候选池，由项目现有的综合布局评分决定最终方案；后续可继续细化交叉预估，而不是假定成本选择必然改善所有指标。

V0 记录：首轮修改 12 个产物，第二轮修改 0 个并提前收敛；全局预测成本从 554,035.58 降到 545,185.23；虚拟交叉 19,203 个，涉及 16,490 个产物对；Tree 预估和实际应用均为 12 个；V0 约 2.90 秒。

V1 记录：接受 58 次相邻元件顺序交换，物理虚拟成本从 116,133 降到 110,349；物理虚拟交叉 737 个，预计元件本体冲突 792 个。

同版本 V1 开/关对照：

| 指标 | V1 关闭 | V1 开启 | 变化 |
| --- | ---: | ---: | ---: |
| 实际交叉 | 5,580 | 5,348 | -4.2% |
| A* 扩展总数 | 1,558,822 | 1,373,069 | -11.9% |
| 单网络最大扩展 | 96,072 | 72,565 | -24.5% |
| Rip-up 次数 | 46 | 25 | -45.7% |
| 主干接入失败 | 14 | 10 | -28.6% |
| Detailed Routing 耗时 | 31.84 秒 | 15.58 秒 | -51.1% |
| V1 额外耗时 | 0 | 9.92 秒 | — |

交叉只减少约 4%，但 Detailed Routing 减少约 51%。V1 额外耗时 9.92 秒后，虚拟规划加真实布线的总耗时约 25.50 秒，仍低于未启用 V1 的 31.84 秒。原因不是单一交叉总数，而是关键搜索压力下降：最大单网络 A*、Reroute 和主干接入失败都显著减少。
