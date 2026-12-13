# 产品阶段 5：递归 Macro 与层次化布局

这里的“产品阶段 5”沿用产品路线编号，与较早的布局质量实验 `Stage 5` 无关；项目
旧文档没有实验 Stage 5。

## 已实现

- `tc_hierarchy_regions.py` 从 `instance_paths` 构造确定性的模块作用域树，并生成
  `hierarchy_scopes.json`。报告记录每级作用域、深度、成员和成员数。
- `hierarchy_floorplan` 在每个模块内部独立物化完整结构单元，再递归组合子作用域。
  空余模块节点使用局部稠密布局，不再从全板结构基底截取模块形状。
- 相同模块使用去除名称后的真实拓扑签名识别。代表实例完成布局后，其余实例直接
  复用其归一化内部坐标；实例名称、标签和外部连接不进入模板签名。
- channels 搜索同时尝试 `hierarchical-regions`（二维宽高平衡）和
  `hierarchical-connectivity`（父级真实连接驱动）两种父级组合，normal/thorough
  启用，fast 档跳过。
- 刚性结构拥有更高的归属优先级：综合后只有部分叶节点保留实例路径时，
  Register Bank、Carry Chain 和 Repeat 仍会整体归入主要模块，禁止被层次分组拆开。
- 模块内部和最终父级 Floorplan 都会传播 rigid structure 的等距约束；最终坐标
  强制归一化为非负稠密行列，防止局部负行号破坏统一节距或逻辑顺序。
- 层次规划或模板失败只记录 `stage=hierarchy` 并拒绝对应候选，普通 channels
  候选继续完成，不会拖垮整个布局。
- `PhysicalMacro` 在 `depth > 1` 时增加 `hierarchy_region` 节点。模块 Macro 可以
  嵌套子模块和已有结构 Macro，现有 `Transform`、内部导线锁定、联合重布线和
  `flatten_variant` 可递归处理。
- `--hierarchy preserve` 的原模块封装导出保持不变；新能力主要改善平面布局和
  Macro 反馈可使用的模块信息。

## 选择规则

层次候选不是强制覆盖：

1. 先使用原有结构布局构造模块内部几何。
2. 按实例路径自底向上组合子作用域。
3. 父级使用二维宽高平衡排列，不将模块依赖直接变成单一长行。
4. 候选仍须通过结构不变量、端口边界、DRC、LVS、v16 回读和画布检查。
5. 只有总质量评分更优时才替换区域/列布局。

## rv32i_hierarchical 实测

网表包含 562 个 TC-IR 元件，一级模块作用域为：

| 作用域 | 成员数 |
|---|---:|
| `alu` | 10 |
| `decoder` | 2 |
| `register_file` | 94 |

其余在综合后未保留模块路径的节点作为自由区域参与父级组合。递归候选覆盖全部
562 个元件，并通过 DRC、LVS 和 v16 回读。当前 normal/readable 配置下，两个层次
候选均合法：`hierarchical-regions` 约为 995×569，
`hierarchical-connectivity` 约为 718×905。基础列布局仍以约 703×526 的品质胜出，
因此最终仍选择普通列布局。这条结果证明独立模块布局和递归父级组合已进入正式
候选搜索，但可读性质量仍需阶段 6 的预算与反馈优化，不把“候选合法”冒充为
“已默认获胜”。

正式产物：

- [rv32i_hierarchical circuit.data](../out/stage5-hierarchy/rv32i_hierarchical/circuit.data)
- [层级作用域报告](../out/stage5-hierarchy/rv32i_hierarchical/layout_debug/hierarchy_scopes.json)
- [候选搜索与最终选择](../out/stage5-hierarchy/rv32i_hierarchical/layout_debug/layout.json)

调试文件：

- `layout_debug/hierarchy_scopes.json`
- `layout_debug/layout.json` 中的 `hierarchical-regions` 与
  `hierarchical-connectivity` 候选
- 层次候选 Floorplan 中的 `hierarchy_macro`、`hierarchy_parent` 和
  `hierarchy_root` guides

## 当前边界

- 综合可能跨模块共享、复制或消除元件；不能把所有设计器模块边界当作硬约束。
- 没有保留实例路径的节点不会被猜测到某个模块。
- 当前模块内部布局使用扁平 TC-IR 中保留的结构单元独立构造；跨模块共享或综合
  消除的节点仍由主要作用域和非模块自由区域承担。
- 递归 Macro 已可被 Stage 4.5 物理反馈使用，但默认自动选择仍由质量评价决定。

## 回归

新增测试覆盖：

- 多级 `instance_paths` 形成确定作用域；
- 层次 Floorplan 覆盖所有节点并保持模块归属；
- 模块 Macro 递归组合且根 Macro 叶子集合与网表一致；
- 相同模块独立布局并复用拓扑模板；
- 平衡与连接驱动父级策略都能完成真实通道路由；
- 模块内 Register Bank 经父级路由仍保持统一节距；
- 层次规划异常时普通 channels 候选仍可成功；
- 现有层次封装、Macro 变换和语义布局无退化。

全量回归：362 项通过，退出码 0。
