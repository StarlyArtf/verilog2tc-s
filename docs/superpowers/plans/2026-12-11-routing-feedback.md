# Stage 4.5 实施计划

**Spec** docs/superpowers/specs/2026-12-11-routing-feedback-design.md

- [x] 复核冻结 Stage 2.5 E 与 Stage 4 H 数据、Wide 主干失败证据及旧处理检查路径。
- [x] 在 tc_skeleton_lifecycle.py 建立候选/物理主干和真实回读生命周期。测试悬空主干、同网替代和点对点豁免。
- [x] 在 tc_channel_feedback.py 做局部体积/轨道读回测量，将实际通道注册到 tc_spacing.SpacingPlan。测试扩张、收缩、无关坐标、共享参数及负例。
- [x] 在 tc_layout_feedback.py 复用既有路由器、真实形态、递归展开、增量保留及质量选择。测试预算、回滚、重复状态、失败分类。
- [x] tc_topology_compaction 与 tc_layout_observatory 提供统一接入的显式测试路径，复跑实际后处理。
- [x] 在 route_and_emit 和 CLI 集成 opt-in 自适应生产候选。正常 topology 默认保持 Stage 2.5 E。验收名称无关、简单链路跳过、旧板回退。
- [x] 保存 A–H、合成正反例、两套冻结板和真实晋升比较。执行全部回归、DRC/LVS 及适用仿真，输出游戏可加载产物和明确晋升阻塞项。

## 验收

[阶段结果与晋升决定](../../stage45-routing-feedback-validation.md) 记录了实际局部反馈、未获选主干、生产 opt-in 和明确的晋升阻塞项。
