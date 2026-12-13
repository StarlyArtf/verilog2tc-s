# Stage 4 实施计划

**目标** 让真实跨 Macro 网络直接生成初始位置和可联合布线的布局。

**Spec** docs/superpowers/specs/2026-12-11-skeleton-macro-design.md

- [x] 批次 0 从冻结实物核对五处历史逃逸、信号骨架及父级候选失败。
- [x] 批次 1 用 PhysicalGeometryContract 构造接入回放；在 tc_pin_access.py 实现 bounded_joint_access(router, pins, budget)，测试有限回溯和异网拒绝。
- [x] 批次 2 在 tc_macro_skeleton.py 生成真实 Macro 超图、角色、LCA、方向与主干候选。测试真实 Net ID 与高扇出不复制。
- [x] 批次 3–4 在 tc_macro_skeleton.py 根据实际源/汇引脚和主干生成坐标候选。测试改变骨架会改变初始位置、固定子几何和端口边界。
- [x] 批次 5 复用 tc_routing_skeleton.py 的区间轨道分配，记录容量、溢出和逻辑位序。测试一条原生宽网只对应一条轨道。
- [x] 批次 6–7 在 tc_skeleton_experiment.py 实现联合接入、锁定内部连接、既有 MazeRouter 共享线、刚体联动、递归展开及质量回退。对 Wide ALU 验证冻结 2 格局部连接。
- [x] 批次 8 从 tools/skeleton_observatory.py 导出实际 A–H 板面与诊断，审查全量回归、DRC/LVS/仿真和实际时间/预算。

## 结果

[Stage 4 A–H 验收](../../stage4-skeleton-macro-validation.md) 记录实际采用、自动扩张的实现边界、预算与保留的失败。
