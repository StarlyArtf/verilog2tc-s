# Stage 4.5 布线反馈闭环设计

## 只读审计

- Stage 4 的 MacroSkeleton 从真实跨 Macro 端点生成坐标，位移直接来自其轨道位置和真实源汇引脚。assign_channels 从当前占位选轨；MazeRouter._route_track 先提交实际主干，再接真实驱动及所有接收端。线路可以回退为普通共享树。
- 冻结 Wide H 的获选事务重试 Attach 17/18。网 15、18 有合法轨道分配，联合首轨检查记录 ACCESS_CONFLICT，两条主干都未提交。记录没有指出失败发生在直主干占用还是某个端点接入。另有被拒父级候选成功提交网 4 的主干，但整板到达搜索上限。不能从这些记录推断通道容量不足。Stage 4.5 重放时分别记录主干占位校验、分支失败和最后读回。
- SpacingPlan 已提供独立和 shared_pitch、replicated_geometry 的原子更新。目前只在全局 row/column 上 seed，并无能描述实际 Macro 边界间隙的注册接口。增加局部测量边界并复用 expand/contract、scope_id 与快照；仅通过拥有该变量的刚体施加增量。
- tc_topology_compaction._checked 在完整读回之后仍调用首选方向策略；_moved_regions 在旧线与新 footprint 尚未重新连接时调用同一检查。统一模式在预检查完成不变量、端口和 footprint 后延迟最终共同引脚验证，详细路由完成后以既有 PhysicalGeometryContract 验证。旧入口保留原默认。
- Stage 3/4 的真实组合和路由算法在 verilog2tc 模块，Observatory 可调用。保持现有 MazeRouter、AccessRouter、_seed_complete、物理树、_render_board、质量门槛和序列化。为生产 route_and_emit 增加明确的实验 opt-in，并共享反馈选择器。默认晋升需要用户游戏内验收及明确确认。
- 冻结实物来源为 Stage 2.5 final E 和 Stage 4 final H。复制原始字节与既有报告，添加源板与物理网表签名核对，避免逐实验重编布局。

## 几何与安全门禁

生命周期按 Net ID、作用域、导轨几何和父版本记录 PROPOSED、PLACEMENT_USED、TRACK_ASSIGNED、ACCESS_ASSIGNED、ROUTE_COMMITTED、READBACK_VERIFIED 与终止状态。实际共享主干要求 v16 的真实网连通，完整计划区间存在，且有真实路径边被至少两个实际接收端共同使用。原计划长度与替代共享树分别计算。

反馈从物理轨道可用区间、原生独立网及必要 pin 逃逸推导。仅对确定局部缺少有效平行轨道的冲突建议扩张。收缩需要已使用峰值、通道端点与首轨安全边界证据。所有候选在单次事务中更新局部 spacing、刚体和轨道，并只重布移动端点、穿过几何变化或占用失效的网。固定内部路线与不受影响的完整线路在路由前锁定。保留最佳合法候选，签名去重，限制每个作用域和整板尝试次数。Expansion/contraction 必须经过真实候选和写出证明。必要共享余量、非法物理几何或无证据的搜索失败导致保留。

A–H 基于冻结 H 逐步比较生命周期、主干实现、扩张、收缩、统一后处理及联合选择。九标准电路和独立合成样例生成真实 circuit.data、SVG、预算、约束和失败证据。生产获选与实验获选单独记录；视觉验收和显式确认前默认保持 Stage 2.5 E。
