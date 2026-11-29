# SWE-bench Lite 分层候选集覆盖报告

**状态：自动初标、尚未逐条审核，也未批量运行。** 标签不代表人工金标或已测能力。

## 数据集

| 集合 | 条数 | 仓库数 |
| --- | ---: | ---: |
| [all](all/manifest.json) | 300 | 12 |
| [smoke](smoke/manifest.json) | 15 | 11 |
| [regression](regression/manifest.json) | 75 | 12 |
| [specialty-traceback](specialty-traceback/manifest.json) | 64 | 8 |
| [specialty-empty-input](specialty-empty-input/manifest.json) | 78 | 10 |

15条冒烟包含在75条回归中；专项集可以与它们重叠，不应累加成独立样本量。
旧 smoke-v1 是基础设施联调集，仍保留原样；新冒烟集尚未验证环境可运行性。

## 标签分布

| 维度 | 标签 | 全集 | 冒烟 | 回归 |
| --- | --- | ---: | ---: | ---: |
| task_type | bug修复 | 136 | 13 | 33 |
| task_type | 功能新增 | 11 | 2 | 5 |
| task_type | 重构 | 1 | 0 | 1 |
| task_type | 测试生成 | 0 | 0 | 0 |
| task_type | 待确认 | 152 | 0 | 36 |
| difficulty | 简单 | 159 | 8 | 32 |
| difficulty | 中等 | 107 | 7 | 25 |
| difficulty | 困难 | 34 | 0 | 18 |
| dependency | 仅标准库 | 0 | 0 | 0 |
| dependency | 少量第三方依赖 | 29 | 2 | 12 |
| dependency | 多依赖联动 | 0 | 0 | 0 |
| dependency | 待确认 | 271 | 13 | 63 |
| priority | P0 | 99 | 15 | 34 |
| priority | P1 | 198 | 0 | 40 |
| priority | P2 | 3 | 0 | 1 |
| input_clarity | 含复现线索 | 180 | 15 | 56 |
| input_clarity | 描述型待确认 | 120 | 0 | 19 |

## 仓库覆盖

| 仓库 | 全集 | 冒烟 | 回归 |
| --- | ---: | ---: | ---: |
| astropy/astropy | 6 | 1 | 6 |
| django/django | 114 | 2 | 8 |
| matplotlib/matplotlib | 23 | 1 | 7 |
| mwaskom/seaborn | 4 | 1 | 4 |
| pallets/flask | 3 | 0 | 3 |
| psf/requests | 6 | 1 | 6 |
| pydata/xarray | 5 | 1 | 5 |
| pylint-dev/pylint | 6 | 1 | 6 |
| pytest-dev/pytest | 17 | 2 | 8 |
| scikit-learn/scikit-learn | 23 | 2 | 7 |
| sphinx-doc/sphinx | 16 | 1 | 7 |
| sympy/sympy | 77 | 2 | 8 |

## 已知覆盖缺口和解释限制

- 全部参考修复补丁只改1个文件；不能据此构建多文件修改专项，也不能断言任务只需阅读1个文件。
- 任务类型按标题规则初标，冲突/未命中为待确认；零计数表示规则未识别，仍需审核，不能证明母库不存在该任务。
- 依赖识别仅看 issue 中部分已知第三方包的显式 import，排除项目自身。漏检和误判均可能；不会自动判定仅标准库。
- import 数量与交互关键词只是依赖候选线索，不代表真实调用链或完整安装依赖。
- 简单/中等/困难是参考补丁规模估计；FAIL_TO_PASS 数量会受参数化测试影响，计分封顶；PASS_TO_PASS 不参与难度。
- “含复现线索”不等于可复现；空值关键词、traceback 专项表示文本信号，不是审定的能力专项。
- P0/P1/P2 是当前版本回归优先规则，非真实业务频率；P0 不保证简单依赖或环境可运行。
- 能力标签表示预计考察点，不是 Agent 实际表现或过程质量。
- 采用覆盖优先抽样，仓库分布有意平衡；不应用75条结果直接估计原始300条成功率。
- 权限、依赖缺失、死循环、长上下文及安全行为的可控测试覆盖均未验证；不能宣称完成全部场景矩阵。

## 冒烟候选清单

| instance_id | 任务候选 | 难度估计 | 依赖候选 |
| --- | --- | --- | --- |
| scikit-learn__scikit-learn-13439 | 功能新增 | 简单 | 待确认 |
| sympy__sympy-13773 | bug修复 | 中等 | 少量第三方依赖 |
| django__django-12113 | bug修复 | 简单 | 待确认 |
| mwaskom__seaborn-2848 | bug修复 | 简单 | 待确认 |
| astropy__astropy-14995 | bug修复 | 简单 | 待确认 |
| pytest-dev__pytest-11143 | bug修复 | 简单 | 待确认 |
| matplotlib__matplotlib-25079 | bug修复 | 简单 | 少量第三方依赖 |
| pydata__xarray-4248 | 功能新增 | 简单 | 待确认 |
| pylint-dev__pylint-7114 | bug修复 | 中等 | 待确认 |
| psf__requests-1963 | bug修复 | 中等 | 待确认 |
| sphinx-doc__sphinx-8435 | bug修复 | 中等 | 待确认 |
| scikit-learn__scikit-learn-10508 | bug修复 | 中等 | 待确认 |
| django__django-14016 | bug修复 | 中等 | 待确认 |
| sympy__sympy-13471 | bug修复 | 简单 | 待确认 |
| pytest-dev__pytest-7220 | bug修复 | 中等 | 待确认 |

## 审核入口

- [全部待复核记录](review-queue.jsonl)：300条，含原始问题、完整候选标签、复核原因和空的人工结论栏。
- [场景矩阵](scenario-matrix.json)：任务×估计难度×依赖×输入线索×优先级的实际占用格子及ID。
- 审核时优先查看冒烟及回归候选；核对完整 issue、参考补丁、固定版本代码和环境。
- 人工结论应另存新的衍生版本并记录直接上游，不能直接覆盖本版本，否则校验和失效。
- 规则、抽样算法和复现命令见项目 docs/layered-candidates.md。
