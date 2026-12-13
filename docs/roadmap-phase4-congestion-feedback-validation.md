# 产品阶段 4 拥塞反馈扩展验收

这里的“产品阶段 4”指 2026-12-12 阶段 3 完成之后的新布局路线，与项目旧文档中的
布局质量实验 `Stage 4` / `Stage 4.5` 不是同一套编号。旧的 `stage4-*` 和
`stage45-*` 文档早于本路线，描述的是当时的实验矩阵。

本次扩展不新增布局模式，也不把旧 `Stage 4.5` 默认晋升。它补齐统一拥塞热图、
大电路有界局部反馈，以及 topology 整板失败后对 semantic/channels 回退板的反馈。

## 实现

- `tc_congestion.py` 从最终回读板生成物理分桶：导线单元、元件/引脚占用、
  非连接交叉、通道需求、四级热度和前 16 个热点。
- `run_feedback` 记录反馈前后拥塞，并把最大压力与热桶数作为候选比较的次级指标。
  原有面积、线长、转弯、交叉质量门槛和 DRC/LVS/回读仍是主约束。
- `--topology-feedback` 现在也作用于 topology 失败后合法回退到的 semantic/channels 板，
  同时保留 `engine_switch` 与 `whole_circuit_fallback` 诊断。
- 超过 `topology.flat_leaf_component_limit` 的电路不再统一跳过：fast 保持稳定板，
  normal 最多一次局部反馈，thorough 最多两次，共享同一 A* 上限。
- `--debug` 输出 `layout_debug/congestion_heatmap.json` 与
  `layout_debug/congestion_heatmap.svg`。

## 实测

命令统一使用 `--layout topology --topology-feedback --verify -n 200 --debug`。

| 电路 | 反馈结果 | 面积 | 物理线长 | 转弯 | 交叉 | 最大压力 |
|---|---|---:|---:|---:|---:|---:|
| bitops | 稳定 → `physical_macro` | 1976 → 1976 | 446 → 437 | 38 → 40 | 25 → 22 | 0.1588 → 0.1496 |
| rv32i_alu | 保留稳定 | 8374 → 8374 | 2639 → 2639 | 未变化 | 119 → 119 | 0.3389 → 0.3389 |
| rv32i | topology 失败，channels 回退后局部反馈保留稳定 | 382788 → 382788 | 未变化 | 未变化 | 27795 → 27795 | 0.6442 → 0.6442 |

bitops 和 rv32i_alu 通过 200 周期 Icarus 对照。完整 rv32i 的参考 RTL 仍因
第 0 周期 `imem_addr` 为 X/Z 而无法计为仿真等价；本次产物通过 DRC、LVS、
v16 严格回读和画布检查。

完整 CPU 的 topology 候选仍被寄存器组 `uniform_pitch` 硬约束拒绝，随后实际选择
`balanced-columns+refine`，因此该样例保留 `whole_circuit_fallback=true`。新的反馈
路径选择了 `local_routing_feedback`、尝试 1 次并保留稳定板，没有声称 topology
本身已经成功。

全量回归：353 项通过，退出码 0。

## 实物

- [bitops 反馈产物](../out/stage4-feedback/bitops/circuit.data)
- [bitops 拥塞热图](../out/stage4-feedback/bitops/layout_debug/congestion_heatmap.svg)
- [rv32i_alu 反馈产物](../out/stage4-feedback/rv32i-alu/circuit.data)
- [rv32i_alu 拥塞热图](../out/stage4-feedback/rv32i-alu/layout_debug/congestion_heatmap.svg)
- [完整 rv32i 回退后反馈产物](../out/stage4-feedback/rv32i/circuit.data)
- [完整 rv32i 拥塞热图](../out/stage4-feedback/rv32i/layout_debug/congestion_heatmap.svg)

## 边界

阶段 4.5 的 A–H 观测器需要仓库中未保留的冻结 Stage 2.5/Stage 4 报告，当前工作区
无法直接重建旧矩阵。本次使用真实 CLI 重新编译、回读和验证，不把缺失的冻结对照
补写成成功数据。
