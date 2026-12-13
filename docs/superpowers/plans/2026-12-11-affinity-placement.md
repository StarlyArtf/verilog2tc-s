# Affinity-driven Placement 实施计划

**目标** 在 Stage 2 初始几何中生成并验证亲和候选。

**架构** tc_affinity.py 分析网表并分配所有权。tc_affinity_placement.py 负责局部几何和度量。tc_topology_layout.py 负责候选调度与原有合法性检查。Observatory 负责可重现 A–E 实验。

**环境** Python、现有拓扑路由、现有 Observatory 与 Icarus。

**Spec** docs/superpowers/specs/2026-12-11-affinity-placement-design.md

## 全局约束

物理网表、配置架构、统一间距和扁平搜索预算保持固定。以未修改的 Stage 2 代码及已有 Observatory 产物建立冻结基线。项目目录没有 Git 元数据，使用独立快照记录基线。

## 实施步骤

- [x] 保存冻结源快照，运行原有回归并记录结果。
- [x] 在 tests/test_affinity.py 固定独占常量、共享常量、作用域、全局时钟、真实 lowering、共享输入与共同汇聚的行为。在 tc_affinity.py 实现 build_affinity_plan(graph, recognition, level, rigid_nodes)，返回真实端口证据、超边、组、唯一所有权和冲突记录。
- [x] 在 tc_affinity_placement.py 实现 propose_affinity_geometry(graph, plan, positions, rotations) 和共同逃逸验证。断言旋转、轨道竞争和错误候选均能回滚，刚性成员始终保留相同偏移。
- [x] 在 tc_topology_layout.py 将亲和候选导入压实前的候选构造，沿用原候选验证与配额。加入近接饱和和面积、线长、转弯保护。比较关闭及开启同一证据时的坐标、所有权和调用预算。
- [x] 将实验模式和诊断接入 Observatory worker。导出读回实物、分组 SVG、候选、真实引脚与导线指标。检查同一物理网表签名，运行 A 至 E 矩阵和三项历史逃逸复查。
- [x] 运行全套 unittest 回归与 Observatory DRC、v16 LVS、适用的 200 周期有限仿真。报告基线保留、可用产物、失败原因及取舍。

## 审核重点

- 一个网络上多个接收引脚仍有各自的共同逃逸需求。
- 相同 lowering cell 名称可能来自不同实例。
- 共享常量和高扇出控制没有独占所有权。
- 辅助元件的候选改变坐标和方向时，刚性组形状与端口边界仍有效。
- 物理验证失败时布线、坐标、旋转和选中标记以基线为准。

## 执行记录

目标目录是没有 Git 元数据的源码副本，冻结 Stage 2 源码保存在 out/stage25-frozen。9 个 A 版图均独立核对物理签名。回读结果与采用范围见 [Stage 2.5 实测验收](../../stage25-affinity-validation.md)。
