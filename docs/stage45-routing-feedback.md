# Stage 4.5 布线需求反馈

正式审计、实现边界和验收设计见 [Stage 4.5 spec](superpowers/specs/2026-12-11-routing-feedback-design.md)。

本页沿用较早的布局质量实验编号 `Stage 4.5`，不属于产品路线“阶段 3/4”的编号。
产品阶段 4 会复用这里的反馈能力，但正式验收记录单独列在
[产品阶段 4 验收](roadmap-phase4-congestion-feedback-validation.md)。

## 调用方式

当前 CLI 的 `--layout topology` 固定使用 Stage 4.5。Stage 2.5 E 仅保留为内部验证和 Observatory 基线。

```powershell
py -3.14 -m verilog2tc tests/test_bitops.v --top bitops_unit --layout topology --verify -o out/stage45-preview/circuit.data
py -3.14 tools/layout_quality_observatory.py --feedback-matrix --feedback-promotion --verify
py -3.14 -m unittest discover -s tests
```

A–H 实验使用冻结 Stage 4 H。生产预览重新走 `route_and_emit`，以标准 topology 产生的已验证板面为候选基线。报告中提供两套冻结实物、哈希及各自指标。生产选择按网表结构、共享真实端点及刚性结构触发，每次最多 4 次增量整板试验，共享 A* 上限。简单 pin-growth 样例直接保留稳定布局。

反馈候选也会接收 topology 整体失败后产生的合法 semantic/channels 回退板，并在
`layout_search.json` 中继续保留 `engine_switch` 和整板回退记录。超过
`topology.flat_leaf_component_limit` 的大电路不再直接跳过，而是：

- `fast` 保持稳定板，不支付额外反馈搜索；
- `normal` 只运行一次有界局部反馈；
- `thorough` 最多运行两次，并共享同一 A* 上限。

大电路路径优先使用局部通道、骨架和真实重布线，不启动无界的整板 Macro 搜索。

## 物理实现与局部反馈

`skeleton_lifecycle.json` 记录同一 Net ID 的规划、实际位置贡献、轨道、接入、已提交布线及读回验证。普通共享树可替代原规划主干。已存在的方向相同线段、悬空线、单接收端路线均不会被计为新实现的共享主干。每条明确尝试的轨道记录主体、已占网络或分支接入冲突。候选文件区分候选试验结果与该阶段实际采用的实物。

独立 Macro 间隙实际注册到 SpacingPlan。需求来自闭区间轨道分配、保留布线、主体、引脚和真实同时占用。通道溢出且物理容量确实不足时可扩大对应作用域。收缩候选保留最低间隙及测得余量，后续执行真实试布线。变化只施加给对应刚体，内部线路随整体移动，跌出占位范围或出现真实冲突时完整回滚。共享变量仍按 scope_id 原子更新；当前实验优先移动整个 Bank 和 Carry/Repeat，保留它们既有内部节距。状态签名包含候选坐标、当前导线及目标轨道，抑制同一布局上的反复尝试。

## 拥塞热力图

`tc_congestion.py` 将最终回读板按物理网格分桶，统计每个桶中的真实导线单元、
元件与引脚占用、非连接交叉，以及与该区域相交的通道需求。报告同时保留原始
占用量和用于排序的启发式压力，避免把压力值误当成游戏中的固定最大轨道数。

```powershell
py -3.14 -m verilog2tc .\design.v -t top `
  -l topology --fallback local --debug `
  -o .\out\stage45
```

产物：

- `layout_debug/congestion_heatmap.json`：分桶、四级热度、容量证据和前 16 个热点；
- `layout_debug/congestion_heatmap.svg`：绿/黄/橙/红四级空间热图；
- `layout_debug/adaptive_topology.json`：反馈策略、候选采纳、试验预算及前后拥塞摘要。

拥塞只作为候选比较的次级质量指标。面积、线长、转弯和交叉仍先经过原有质量和
DRC/LVS/回读保护；拥塞改善不能补偿这些主指标退化。

旧后处理的统一模式在移动前验证结构、端口和主体占位，在实际重新布线后验证共同引脚契约及 v16 连通。旧首选方向失败仍作为诊断保留。Stage F 是单独的后处理消融，最多尝试每个现有局部算子的一项候选；生产策略没有无条件串联该消融。

## 板面与晋升

[实验与生产预览](../out/layout-quality/stage45-final/index.html) 提供 v16 实物和读回 SVG。晋升需用户在游戏内检查布局组织和空间，再明确授权默认切换。软件验收记录的是结构、几何、电气连通和适用 RTL 的 200 周期有限仿真。
