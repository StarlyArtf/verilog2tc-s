# Stage 3 递归物理 Macro 设计

## 只读审计

| 现有实现 | 可复用能力与缺口 |
|---|---|
| tc_structure 与 tc_affinity | Recognition.root 表达已选结构树。LocalFunctionalGroup 表达成员、移动所有权、真实网络与边界。缺少可路由子实例、形态选择与递归所有权。 |
| tc_floorplan 与 tc_macro_plan | Box 和 place_macros 已按真实网络摆放粗粒度子箱。结果是 slot、粗边界与 guide，无引脚契约或局部导线。继续复用现有这些几何种子。 |
| tc_pattern_layout 与 tc_affinity_placement | Chain、Fork、MUX、规则作用域和 pin-driven 贴附已有候选。生成器只返回坐标与旋转。只有整板试布线接受或读回的板包含可继承导线。 |
| tc_constructive 与 tc_structured_routing | PlacementTransaction 克隆叶状态与占用缓存。StructuredRouter 维护已读回网络、历史和局部重排事务。复用共同的 TC 几何与 MazeRouter 在隔离快照上验证父级候选。 |
| tc_signal_geometry 与 tc_spacing | PlannedSkeleton 与 SignalSkeleton 保留真实 net_id。SpacingPlan 在单一 floorplan 中按 scope_id 原子更新。递归首版使用经过验证的子坐标与规律，父级通道独立平移。 |
| tc_route、tc_geometry 与 tc_validation | 复用实际 footprint、合法交叉、路由、序列化和 LVS。MazeRouter 的软种子可能被释放，内部路线需要明确锁定与检查。导出段移除 Net ID，内部必须保留逻辑标识。 |
| Foundry 与 Observatory | tc_hierarchical_layout 布置实际游戏自定义元件，保持原导出。Observatory 提供真实回读 SVG、冻结配置和 Icarus 验证。 |

读回确认 Chain 在 (6,1)、Counter/FSM 在 (21,19)、Full Adder 在 (21,4) 触发旧后处理逃逸限制。Wide ALU 通过后处理入口，主布局走通道路由回退。由真实 lowering 识别的 NEG 6 到 ADD 7 在冻结 E 板面长 18 格、2 次转弯。E 的亲和候选记录为空。原候选门槛要求已有成功试布线的局部候选，Wide 的记录出现未解析网络、占位和引脚冲突，未给专项 4 格形态整板试验机会。搜索失败与物理不可行分开记录。

## 契约与所有权

复用原生 footprint 与 TC 几何。契约保存真实引脚、允许方向、稀疏物理占用、既有导线、预留接入、容量及结构约束。实际导线到达所有要求的接入点时作为共同证明。对新候选分配首轨并执行分组联合布线。失败记录候选、作用域、真实引脚、网络、冲突对象、阶段、预算与回滚结果。无法确认的属性留空。

Macro 是布局内的递归对象，按刚性结构、重复实例、Attach、同 lowering、共享运算与汇聚、flexible、单元件的顺序选物理父级。兄弟集合互斥，允许多语义标签。依据真实超图和最低公共祖先管理网络；内部网络完成后固化，边界网络通过真实引脚或已连接的合法同网接点协调。记录 fully_routed、partially_routed_with_contract、unrouted、invalid。最终写出必须连接所有端点且原物理元件属性不变。

## 构造和验证

从 Stage 2.5 E 初始实物与现有结构生成器得到几何种子，使用真实生产和消费方向构造局部备选。父级选择子形态、平移与合法四分之一旋转。坐标、引脚、已有导线、方向与预留同步变换；父级不修改子级内部间距。外接矩形用于粗筛，真实碰撞取决于 footprint 与线路。内部共享间距沿用原规则。首版限制为两个有效物理组层次，保留少数确定性候选，避免笛卡尔搜索。去重采用真实叶坐标与旋转；只在完整验证 ID 映射后复用模板缓存。

用独立快照构造、选形、锁定已完成内部网络并联合连接边界。所有变化通过结构、真实引脚、DRC 与实际 v16 读回 LVS 后提交。比较整板指标，拒绝明显退化的候选，保留旧板并可见报告回退。实验入口独立，默认 topology 保持 Stage 2.5 E。

## 验收

运行八个电路的 A–F，覆盖几何契约、单层、两层、选形、联合布线及压实。Wide 专项记录实际 NEG→ADD、共享输入、汇聚端与整板取舍。交付物包含真实数据、回读图、层次、候选、边界、失败、展开验证及实际搜索成本。重跑 239 项原回归、行为测试、DRC、v16 回读 LVS 与适用的 200 周期 Icarus 有限仿真。
