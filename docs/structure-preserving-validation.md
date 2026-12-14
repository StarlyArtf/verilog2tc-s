# 结构保持编译验收

[改动前的源码基线](structure-preserving-baseline.md)通过了 122 项测试。附件中的 93 项来自更早的记录。

## 编译和版图

- 目标能力查询建立在项目已验证的 TC v16 元件和引脚表上。物理 TC-IR 检查元件宽度、引脚数量、引脚宽度、拼接和切片。逻辑值及端口以 LSB-first 的方式保持原始位序。
- 编译器保留 Yosys cell、逻辑输入输出、物理引用、多来源、优化后的选择节点及有序分块。剪枝、译码器替换和 Foundry 展开会重映射物理引用。结构识别先校验真实引脚，再决定是否使用编译器区域。无法验证的结构继续使用拓扑识别。
- 默认 Semantic 模式消费编译器 MUX 层级、加减法分块顺序、寄存器阵列和并行字级分块。Constructive 可先整体放置已经验证的区域，后续搜索处理剩余元件。逻辑总线用来规划多条独立网络的有序轨道，可被 Semantic、Constructive 和固定位置的重布线阶段消费。
- 宽端口通过显式偏移映射到物理端口。在 Foundry 中由父模块按映射切片，再连接子模块回读得到的物理 pin offset。回读校验检查父板桥接到对应的真实引脚。
- 宽加减法优先使用合法字级元件，并通过无符号比较传递分块进位或借位。回归覆盖 65、96、127、128、129、256 和 512 位。修复了宽比较遇到相同高位分块时的结果选择。
- 宽寄存器共享时钟、使能及同步复位。宽动态移位使用字级选择网络。静态偏移保留切片和虚拟拼接，符号填充保留重复位引用。过宽移位量的高位参与判断。动态窗口的越界位按项目的二值策略填零，有定义的位保留对应输入位。

## 同网表消融

512 位逻辑 ALU 的选择树深度为 4。15 个逻辑选择节点中有 11 个对应实际 MUX。最大物理宽度为 63 位，独立的边界测试也覆盖 64 位物理字。

| 指标 | A 仅拓扑识别 | B 启用编译来源 | C 再启用逻辑总线 |
| --- | ---: | ---: | ---: |
| 构造式搜索对象 | 35 | 24 | 24 |
| Beam 扩展 | 635 | 309 | 309 |
| 线段记录 | 184 | 184 | 177 |
| 交叉 | 77 | 77 | 76 |
| 转弯 | 123 | 123 | 118 |
| 线长（TC 格） | 4313 | 4319 | 4559 |
| 布局尺寸 | 241 × 156 | 241 × 156 | 241 × 169 |
| 实际采用的预留逻辑总线轨道 | 0 | 0 | 2 / 4 |
| Icarus 对照周期 | 200 | 200 | 200 |

B 的坐标与 A 有变化。C 的成品布线采用了四条预留选择轨道中的两条，同时减少了交叉和转弯，增加了总线长和布局高度。A、B、C 使用同一个物理网表及默认搜索预算，全部通过 DRC、v16 回读 LVS 和 Icarus 对照。

- [完整消融指标](../out/structure-preserving-final/ablation/comparison.json)
- A [回读 SVG](../out/structure-preserving-final/ablation/A/layout_debug/preview.svg) · [circuit.data](../out/structure-preserving-final/ablation/A/circuit.data)
- B [回读 SVG](../out/structure-preserving-final/ablation/B/layout_debug/preview.svg) · [circuit.data](../out/structure-preserving-final/ablation/B/circuit.data)
- C [回读 SVG](../out/structure-preserving-final/ablation/C/layout_debug/preview.svg) · [架构 SVG](../out/structure-preserving-final/ablation/C/layout_debug/architecture_preview.svg) · [circuit.data](../out/structure-preserving-final/ablation/C/circuit.data)

## 导出与验证

完整回归运行了 138 项测试，全部通过。

| 验收设计 | 产物 | 软件对照 |
| --- | --- | ---: |
| 128 位加法器 | [circuit.data](../out/structure-preserving-final/wide_adder128/circuit.data) | 200 周期 |
| 256 位算术单元 | [circuit.data](../out/structure-preserving-final/wide_arithmetic256/circuit.data) | 200 周期 |
| 256 位寄存器 | [circuit.data](../out/structure-preserving-final/wide_register256/circuit.data) | 200 周期 |
| 128 位桶形移位器 | [circuit.data](../out/structure-preserving-final/wide_shifter128/circuit.data) | 200 周期 |
| Foundry 宽数据通路 | [层次及引脚映射](../out/structure-preserving-final/wide_datapath/hierarchy.json) | 200 周期 |

全加器、4 位进位链、8 路 MUX、寄存器组、Full ALU 和 Counter/FSM 的回归电路也已重新导出并各通过 200 周期软件对照。

## 支持边界

- 宽乘法使用 64 位 limb 部分积；64×64 高半部由 16 位子积和 64 位加法组合。宽除法和宽取余使用逐位 restoring division，并复用 WideValue 的跨分块移位、比较、加减和进位链。65 位有符号除法若只是 64 位操作数重复符号位，会折叠为原生 64 位除法。通用宽除模的元件规模仍明显高于原生 64 位运算。非零寄存器上电初值、异步复位和下降沿时钟继续返回不受支持的诊断。
- 来源记录保留现存物理引用、被消除的 MUX 节点和每个操作删除的元件计数。逐次等价改写的事件日志仍未实现。不同形状的字级进借位分块使用有序布局，统一几何复用限于已验证同构的结构。
- 布线的相邻和顺序约束采用有序轨道与合法性回退。预留轨道能否在最终布局使用取决于实际引脚、占用和可达性。当前消融可证明决策发生变化，尚无人工标注集可用于量化结构识别准确率。
- 验证覆盖 TC-IR、实际 v16 文件回读、DRC、LVS 和 Icarus。尚未在 Turing Complete 客户端手动加载，尚未执行 SAT/SMT 形式化证明。
