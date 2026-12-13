# Physical Macro Implementation Plan

**目标** 从原生 footprint、结构候选及已读回布线构造可验证的物理层次。

**技术路径** 复用 TC-IR、MazeRouter、Stage 2.5 结构与 Observatory。项目为无 Git 元数据的源码副本，冻结 Stage 2.5 实物用于逐项核对。

**Spec** docs/superpowers/specs/2026-12-11-physical-macro-design.md

## 实施和检查

- [x] 批次 0 在冻结实物上复查 Chain、Counter/FSM、Full Adder、Wide 历史失败，并记录真实网络和选用条件。
- [x] 批次 1 在 tc_physical_geometry.py 增加 capture_geometry(graph, positions, rotations, wires, nets) 与 pin_diagnostics(contract, candidate, scope)。验证同网共用、不同网争用、方向与读回。正常 topology 行为保持稳定。
- [x] 批次 2 在 tc_physical_macro.py 建立 Transform、PhysicalMacroVariant、PhysicalMacro 及 flatten_variant。保持真实物理 ID 与 Net ID。引脚与导线一起变换，拒绝非法旋转、重叠兄弟与循环。
- [x] 批次 3 使用 tc_physical_macro.py 的 build_macro_tree 复用已选刚性结构与 Stage 2.5 亲和组。验证 Attach、减法、选择、寄存器、进位与重复的网络归属及不变量。
- [x] 批次 4 在 tc_macro_placement.py 增加实物子变体的候选定位，复用 tc_macro_plan.py 的连线中位数。组合使用真实端点并通过独立快照保留或回滚候选。验证多层变换、LCA 网络与外部真实连接。
- [x] 批次 5 在 tc_macro_experiment.py 实现受限形态、内部锁线、局部联合试布线、预算、质量保护与真实导出。验证不采用较差候选及可复现性。
- [x] 批次 6 通过 Observatory 的内部 A–F 模式重跑 Wide 等八个电路。记录子级导线、边界、实际路由调用及最终指标，区分子级完成、整板采用与合法基线回退。
- [x] 批次 7 完成行为测试、257 项全量回归（包含 239 项既有回归），以及 DRC、v16 读回 LVS、200 周期有限仿真。写清实测取舍、仍存在的失败和代码限制。

## 重点检查

Decoder 逻辑输出是物理 pad，不能产生额外元件。通道路由回退板仍可提供已验证候选种子。锁定网络的占用不能在边界 rip-up 时丢失。不同形态选择需要重算父级端口。宏占位允许外接矩形中的空白。真实搜索时间和实际调用需要与顶层对象数量同时报告。

## 实测记录

[Stage 3 板面验收](../../stage3-physical-macro-validation.md) 保存分阶段的几何、回退和预算取舍。
