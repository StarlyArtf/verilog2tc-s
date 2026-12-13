# Physical Geometry Contract 与物理 Macro

正常 topology 使用 Stage 2.5 E。Stage 3 实验通过 Observatory 运行。

```powershell
py -3.14 tools/layout_quality_observatory.py --macro-matrix --verify -o out/layout-quality/stage3-final
py -3.14 tools/layout_quality_observatory.py --macro-matrix --case wide --verify -o out/layout-quality/stage3-wide
py -3.14 -m unittest discover -s tests
```

## 几何契约

`capture_geometry` 使用实际 TC footprint 和现有 DRC 建立稀疏占位。物理引脚按原 Net ID、元件编号、引脚编号、旋转后坐标、首选方向与合法候选点记录。真实线路的轴向轨道和端点共同约束接入。实际布线与读回 LVS 证明被采用候选的全部电气端点可同时连通。首选逃逸被挡时，诊断分别显示实际导线接入、其他候选点和失败坐标。旧后处理要求首选逃逸，其诊断可以和真实联合布线结果不同。

## 所有权与变换

语义节点 `PhysicalMacro` 保存唯一叶集合、子组、约束和来源。兄弟必须划分父级物理成员。Variant 持有局部坐标、子形态及变换、当前层导线、边界引脚、作用域及未完成连接。根层接管跨组网络，组内网络交给包含全部端点的最小后代作用域。共享网络和每级边界访问点保持原 Net ID。访问点指向真实引脚，并记录已连接的相邻导线点。

父级生成有限的刚体摆放候选。平移和支持的四分之一转共同变换叶坐标、旋转、轮廓和内部导线。Register Bank、Carry 和 Repeat 保留已验证的内部几何。当前形态生成器允许对有条件的功能组整体旋转，使用原有结构门禁保护方向；现有 scope_id 记录保持其原有对象范围。

`flatten_variant` 递归合成坐标系并拒绝循环、重复叶和重复同网线段。新采用的主板使用递归展开的坐标和线路实际序列化。验证对写出的 v16 解码结果执行。TC 游戏自定义元件和 Foundry 导出保持原有路径。

## 路由和预算

每次组合将完成的内部路线锁定，给跨子组网络试布线。基线没有受位置移动影响的旧线按网络原子播种，避免部分旧线的断开树被当成已连接。所有尝试共用每个实验板的上限，C/D 最多两次整板试验，E/F 最多四次；每次最多一轮 rip-up。F 可从已接受的布局中再尝试不扩大元件区域的父级调整，使用原预算中的最后一次机会。候选质量检查比较真实读回结果。失败尝试的所有可变路由状态只在自身快照中存活。

当前缓存仅在单次实验中复用已通过验证且物理签名相同的整板试验。签名包含实际网表、Net ID、旋转、锁定路线、基线路线、路由选项与物理版本。跨实例的模板 ID 重映射和 decoder pad 的 Macro 打包没有启用。搜索成本报告总调用和实际时长，顶层对象数只是组合规模指标。

## 板面产物

每个电路含 A–F 实物、回读预览、层次和稀疏占位、内部线、父级线、边界、共享骨架、冲突、候选及预算。Wide ALU 的专项 B 仅展示实际计算的局部内部路线及接入需求，完整板面从后续阶段开始比较。详见 [Stage 3 实物报告](../out/layout-quality/stage3-final/index.html)。
