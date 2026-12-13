# Stage 4 运行与几何语义

```powershell
py -3.14 tools/layout_quality_observatory.py --skeleton-matrix --verify
py -3.14 tools/layout_quality_observatory.py --skeleton-matrix --case wide --verify -o out/layout-quality/stage4-wide
py -3.14 -m unittest discover -s tests
```

默认产物位于 `out/layout-quality/stage4-final`。实验读入对应 Stage 3 F 的实际 `circuit.data` 并核对网表签名。A、B、C 分别保留冻结实物、重放接入证据、构建真实跨 Macro 超图。D 通过共享骨架锚定真实边界输入，E 加入真实汇聚端和双向折中。F 比较序关系与局部实际轨道。G 分配共同首轨并尝试按联合方案走线。H 可以一起平移多个对象、重试接近质量门槛的旧几何，以及调用原 StructuredRouter 有界修复交叉热点。阶段未获选时保留前一合法输出。

引脚重放使用实际导线邻格和 v16 连通证明。历史首选方向保持严格后处理策略，同一入口可在 Stage 4 接收已证明真实连通的完整契约。接入匹配只证明一个可协同的首轨分配。后续详细布线可以选择合法替代，并在回读轨迹区分保留的首轨。

Hypergraph 的单条记录对应同一个真实网，只保存原驱动、全部端点及其直接所属组。跨组网络由最低共同作用域规划，驱动端从未复制。逻辑 Bundle 按独立真实 bit 网络分配。原生多位网只申请一条轨道。闭区间允许不重叠区段复用，同向的已占区间跨作用域检查。容量不足时经过候选换向、轨道换位或局部几何候选竞争；当前实现不会自动修改原 SpacingPlan 的通道边界。刚性组原 pitch、位片与锁定内部线路在实验中保持。

报告区分规划骨架和真实主干。真实主干指标要求回读存在匹配 Net ID 的连续段，以及已经完成的真实端点连通。阶段使用同一每板上限，最多四次整板试验，累计 A* 展开限制为 12 倍已有单路径预算。H 每次候选最多修复三个热点网络，路由及展开计入同一试验。峰值 RSS 是报告进程截至该阶段的峰值。冻结 A 的编译成本与阶段的增量搜索成本分别解释。

每阶段导出回读 SVG、`circuit.data`、超图、规划和真实轨道、共享及跨组路线、布局候选、失败和回退、接入证据、预算及递归展开检查。骨架规划图标注规划线，实测主干图只高亮验证过的线段。正常 topology 与 Foundry 保持原入口。
