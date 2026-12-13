# Stage 4 信号骨架驱动的 Macro 布局

## 只读审计

| 能力 | 现状与复用 |
|---|---|
| 初始骨架 | tc_topology_layout 的 PlannedSkeleton 已用于原生单元 pin-growth。tc_routing_skeleton 也可从已定布局生成 SchematicTrack，后者主要约束路由。Stage 3 的 Macro candidate 尚未从跨 Macro 骨架产生。 |
| 接入 | validate_schematic 默认检查旋转后的首选逃逸邻格。PhysicalGeometryContract 可观察实际导线邻格，MazeRouter 使用共同轴向占用和角点规则。Stage 4 的有证据入口应复用共用 DRC 与实物连通，旧生产入口继续默认首选约束。 |
| Hypergraph | analyze_nets 和 MacroBoundaryPort 保留真实端点与 Net ID。net_partition 以叶集合划分网络；还缺跨子 Macro 的 LCA 记录、每端口所有权及骨架联动。 |
| 轨道与线树 | assign_ordered_tracks 支持闭区间、连续位序与物理网络单位。MazeRouter 的 _route_track 建立带实接入的主干，普通 _route_net 也能生长共享树。Stage 3 仅保留内部路径与无影响外部 seed，不向父级提供有序共享主干规划。 |
| 物理组合 | Stage 3 的 Transform、snapshot_variant、flatten_variant、MacroRouter 和可回滚快照可直接复用。刚性结构按 scope_id 持有内部几何，本阶段只调整顶层可移动区域或有限的子作用域。 |
| 质量与预算 | 冻结 Wide ALU 的父级候选线长 1491、转弯 108，超出原保护。41→22 的对象数只是结构减少，局部搜索仍有成本。保持原质量阈值，记录实际路由尝试与 A* 展开。 |

从九个冻结板读取真实网表。五处历史首选逃逸失败均有连接驱动端的替代路线证据。Chain 为元件 2 引脚 0、网 1；Counter/FSM 为元件 5 引脚 0、网 12；Full Adder 为元件 5 输出、网 5；Ripple4 为元件 31 输出、网 31；Bitops 为元件 23 引脚 0、网 21。区分首选策略限制、占用冲突和真实搜索失败。

## 最小增量

- 从 Stage 3 物理树和真实引脚生成每网一条超边，记录端点所属子组和 LCA。利用扇出归一化、功能边界及真实汇聚；全局控制不推出假消费者对。
- 复用 PhysicalGeometryContract 和 MazeRouter 单元规则。读回路径证明已接通的访问方向。规划时以有界回溯匹配共同首轨；同网允许共享，异网角点与同轴争用受约束。保留无解、物理非法与预算用尽的区别。
- 从实际端点生成水平或垂直主干候选及点到点/局部分支策略。候选主干先给源侧真实引脚提供位置，汇聚端给反向锚点，两侧合成有限刚体组合。阶段 D–H 写出实际移动坐标。顶层 IO 阵列只允许合法边界变体。
- 复用 RoutingChannel、TrackRequest 和 SchematicTrack。槽来自实际占位和端点区间。按物理网络分配，原生宽网占一条。按真实 bit ID 保留逻辑总线顺序，空间排序保持 Net ID。
- 每次试验使用独立 MacroRouter。只整体搬动原 Macro；同步变换完全内部的线路，并在外网修复期间锁定。按需提交已实际连通的共享主干，其余由既有路由搜索完成。无效轨道、通道超额及回滚单独报告。H 尝试双 Macro 联动或采用板面的局部骨架和通道重选。
- 各试验最多四次整板路由，限制累计 A* 展开和轨道重试。坚持 Stage 3 面积、线长、转弯及交叉保护。候选须经硬结构、端口、DRC、递归展开和 v16 LVS 才能获选。D–H 可保留前一阶段合法板；同时用冻结 Stage 3 保护全局质量。Stage 2.5 保留为历史稳定基线。

## 验收

A–H 内部实验覆盖九个电路。A 用实际冻结 Stage 3 F 的字节；B/C 可只产生新证据。记录实际候选坐标、合法接入、轨道容量、主干全段保留、父级采用、真实回读指标和预算。重跑 257 项既有回归及新增行为测试，所有主快照 DRC 和 v16 LVS，适用样例 200 周期 Icarus 有限仿真。默认生产行为保持 Stage 2.5 E。
