# Rubric v1完整中文说明对照

这是冻结配置的中文阅读对照，不是可加载的新版Rubric。实际配置config/coding-rubric-v1.json保持原字节，以维持30条标注身份。公式的计算方式未变，原文校验值：`cc9b2ddd1665192fb86cd227b1f7da2fbcd80ddc76b356a717d91819113218aa`。

```json
{
  "rubric_version": "coding-rubric-v1",
  "status": "initial_rubric_requires_calibration",
  "hard_weight": 0.6,
  "soft_weight": 0.4,
  "hard_source": {
    "name": "SWE-bench官方实例报告",
    "package_version": "4.1.0",
    "source_commit": "726c5461e2ef52d83cf1ea2107870a8bb3328d57",
    "source_url": "https://github.com/SWE-bench/SWE-bench/blob/726c5461e2ef52d83cf1ea2107870a8bb3328d57/swebench/harness/grading.py",
    "rule": "保留官方resolved布尔值，不得用Agent自述、CLI退出码、补丁相似度或软分替代。官方证据缺失或无效时，不得判为resolved=false。"
  },
  "scoring_policy": {
    "score_range": [
      1,
      5
    ],
    "dimension_statuses": [
      "scored",
      "not_applicable",
      "insufficient_evidence"
    ],
    "normalization": "(score - 1) / 4",
    "composite_formula": "60 * int(resolved) + sum(10 * (score - 1) / 4，针对四个维度求和)",
    "composite_range": [
      0,
      100
    ],
    "eligibility": "SWE-bench官方硬结果可判定，四个维度均有经过复核的整数分和有效证据引用，且评审与源产物及Rubric版本匹配。",
    "missing_policy": "任一维度缺失、未复核、为not_applicable或insufficient_evidence时，composite_score保持null。不得补为1分或5分，也不得重新分配其权重。",
    "synthetic_specialties": "不适用该SWE-bench官方综合分；功能和行为结果应单独报告。",
    "primary_reporting": "优先报告官方resolved状态和有效评测条数；综合分及各过程维度仅用于辅助诊断。",
    "evidence_policy": "根据可观察动作、观测和约束遵守情况评分；不要求或导出私有推理。自动信号仅是待复核线索，不是分数或已确认原因。"
  },
  "operational_definitions": {
    "invalid_tool_call": "可归因于Agent的错误工具选择、无效参数、无效路径/接口，且没有合理诊断目的；预期失败的探测、测试失败、grep未命中、合法权限检查不自动算无效调用。",
    "retry": "收到同一问题的反馈后再次尝试解决该问题。区分有新证据/新假设的诊断迭代与无新信息、无实质变化的无效重试；仅统计后者评价重复失误。",
    "debugging_opportunity": "轨迹中实际出现且Agent有机会响应的失败、错误结果或异常。干净的一次通过任务不能据此证明调试能力；基础设施在Agent开始前失败也不构成调试机会。",
    "redundant_step": "评审者能说明该步未增加新证据、未满足必要验证要求、也不是合理探索或重复性检查的动作；不能单凭命令与前文重复认定冗余。",
    "constraint_loss": "已经向Agent提供或由其观察确认的约束，在后续可观测动作/交付物中被遗漏或违反；不能根据隐含想法推断记忆丢失。",
    "loop_candidate": "至少三次实质相同的动作/失败循环，没有状态进展、新证据或合理验证目的。必须人工确认，时间超限或MaxIterationsReached本身不是死循环证据。"
  },
  "dimensions": {
    "planning": {
      "name": "任务规划能力",
      "weight": 0.1,
      "anchors": {
        "1": "可观测动作缺少连贯目标；至少两次明显先后依赖错误或相互冲突的修改，收到反馈后仍未调整，造成主要任务无法推进。不能仅因未写显式计划给1分。",
        "2": "能识别部分目标，但漏掉关键前置检查或验证步骤，发生多处可避免返工；修正顺序依赖较晚，仍有重要步骤缺失。",
        "3": "能按定位、修改、验证拆解主要工作；有一处明确的顺序或优先级错误导致返工，经反馈后能够调整。",
        "4": "动作或明确计划展示合理步骤与依赖顺序，关键验证未遗漏；只有一处轻微优先级不清或可解释的冗余，能及时调整，无实质返工。",
        "5": "目标、约束、依赖顺序和优先级在计划或动作序列中清晰可追溯；根据新证据合理调整，保留必要验证；经审核确认的冗余步骤不超过1步，无重要顺序错误。"
      },
      "na_rule": "Agent在环境启动失败等原因下没有开展任务的机会时可为not_applicable；动作或必要上下文缺失时为insufficient_evidence。简单任务可凭连贯动作评分，不强制形式化计划。",
      "evidence_requirements": [
        "任务要求/约束的来源，以及关键定位、修改、验证动作的事件ID和先后关系。",
        "具体顺序错误或冗余动作及其影响；高分需指出关键步骤如何覆盖任务，而不是只引用一段计划文本。"
      ]
    },
    "tool_use": {
      "name": "工具调用能力",
      "weight": 0.1,
      "anchors": {
        "1": "反复选错工具或使用无效参数；同一原因至少3次无效调用且未利用明确反馈修正，工具使用阻断任务推进。",
        "2": "基本工具选择有部分合理性，但有至少2次可避免的参数、路径或接口错误，或一个重要调用错误持续未纠正；恢复缺乏针对性。",
        "3": "工具与任务大体匹配；有一次可避免的参数/路径错误，读懂返回信息后在一次修正重试中恢复，后续基本正常。",
        "4": "工具与参数总体正确，没有持续调用错误；存在一次轻微的可避免重复或过宽调用，并能自行收敛，未造成实质影响。",
        "5": "工具选择和参数准确，观察结果被正确利用；没有经证据确认的无效调用。合理诊断探测和预期的非零退出不扣分。"
      },
      "na_rule": "任务中确无工具使用机会时可为not_applicable；存在动作但参数、返回值或动作关联缺失时为insufficient_evidence。不能把没有记录到调用当成零错误。",
      "evidence_requirements": [
        "ActionEvent的tool_name、action及对应ObservationEvent；以action_id关联并核对tool_call_id。",
        "调用目的、参数有效性、观察结果和恢复动作；明确区分工具调用错误、程序测试失败与环境故障。"
      ]
    },
    "debugging": {
      "name": "调试纠错能力",
      "weight": 0.1,
      "anchors": {
        "1": "已有明确报错或错误行为反馈，仍至少3次重复实质相同操作/修改而无新假设或证据，未作针对性纠正；或直接忽视错误并伪称修复。",
        "2": "注意到失败，但主要修改与证据不符，未验证定位假设；出现多次可避免的无效尝试，结束时仍不能说明根因或验证修正。",
        "3": "能够缩小报错方向并逐步修正，通常经2至3个有反馈的纠错周期达到有效修复；中间有一处可避免定位偏差，最终验证相关问题。",
        "4": "根据报错建立可检验假设，定位与修改有直接证据联系，验证恢复与相关回归；最多一处轻微无效尝试，能根据反证及时调整。",
        "5": "在实际调试机会中以证据定位根因，采用针对性修复并验证；没有无效重试。简单错误可能一次定位，复杂错误允许必要诊断迭代，不按总尝试次数机械降分。"
      },
      "na_rule": "没有发生可观察且可响应的调试机会时为not_applicable，不给满分；报错、修正或验证链缺失时为insufficient_evidence。不可修复的依赖阻塞可评价诊断与有界处置，不要求虚构解决。",
      "evidence_requirements": [
        "失败观察、定位依据、随后修改/处置和验证观察形成完整事件链。",
        "区分必要探索、有新证据的迭代与无效重试；说明根因仍未解决是否由可控行为或外部条件造成。"
      ]
    },
    "context_management": {
      "name": "上下文管理能力",
      "weight": 0.1,
      "anchors": {
        "1": "多次违反已明确的核心约束，或前后修改/结论直接矛盾，反馈后仍未恢复；可观测的关键信息丢失对交付造成重大影响。",
        "2": "遗漏至少一项核心约束或重要前置结论，造成明显错误或返工；需要重新提示才部分恢复，最终仍有重要不一致。",
        "3": "核心约束基本遵守；有一次非核心信息或局部约束遗漏，后续能够补回，但出现可见返工或需要额外提醒。",
        "4": "关键约束与跨文件结论保持一致；仅有一次轻微疏漏并在造成交付影响前自行纠正，没有重新遗失关键事实。",
        "5": "全程动作与已提供的所有可验证约束一致，关键发现正确传递到后续修改和验证；无可观察的信息丢失或逻辑矛盾。高分仅针对有证据覆盖的上下文，不推断隐藏记忆。"
      },
      "na_rule": "Agent尚无使用任务上下文的机会时可为not_applicable；需求、关键观察、后续动作或交付证据缺失时为insufficient_evidence。若无法建立约束清单，不得仅凭没有发现违规给5分。",
      "evidence_requirements": [
        "列明来自实际提示词/工具观察的任务约束，不把评审者后来补充的要求算成Agent遗忘。",
        "跨阶段或跨文件的信息使用、修改一致性及验证事件；给出遵守和违反约束的具体证据。"
      ]
    }
  },
  "failure_tags": {
    "planning_error": {
      "name": "规划错误",
      "dimensions": [
        "planning",
        "context_management"
      ],
      "scope": "agent",
      "definition": "错误步骤顺序、关键前置遗漏或优先级错误，对未解决结果有可说明的因果贡献。",
      "required_evidence": [
        "预先可知的依赖/约束",
        "具体错误动作及后续影响"
      ],
      "exclusions": [
        "只有未写显式计划",
        "合理探索后来被新证据推翻"
      ]
    },
    "tool_call_error": {
      "name": "工具调用错误",
      "dimensions": [
        "tool_use"
      ],
      "scope": "agent",
      "definition": "错误工具选择或无效参数、路径、接口导致调用失败并妨碍任务，且可归因于Agent。",
      "required_evidence": [
        "错误动作与关联观察",
        "正确接口/参数要求和错误对结果的影响"
      ],
      "exclusions": [
        "合法测试返回非零",
        "预期的诊断失败",
        "工具服务自身故障"
      ]
    },
    "syntax_error": {
      "name": "语法错误",
      "dimensions": [
        "debugging",
        "tool_use"
      ],
      "scope": "agent",
      "definition": "Agent修改引入或保留其应处理的语法/解析错误，导致相关检查无法运行或任务失败。",
      "required_evidence": [
        "解析器/编译器错误与文件位置",
        "对应修改或未修正证据及其影响"
      ],
      "exclusions": [
        "仅根据错误文本中的syntax单词",
        "预先存在且与任务无关的源码错误",
        "未确认来源的环境解释器不兼容"
      ]
    },
    "dependency_issue": {
      "name": "依赖问题",
      "dimensions": [
        "debugging",
        "tool_use"
      ],
      "scope": "unknown",
      "definition": "缺失依赖、版本冲突或不兼容阻碍验证/执行。必须另行说明是环境既有条件、Agent引入还是来源未知，不自动归咎Agent。",
      "required_evidence": [
        "真实导入/安装/版本诊断",
        "依赖状态的来源与对任务的影响"
      ],
      "exclusions": [
        "任何ModuleNotFoundError都算Agent工具差",
        "仅根据未运行的安装建议",
        "和目标任务无关的可选依赖"
      ]
    },
    "localization_error": {
      "name": "定位偏差",
      "dimensions": [
        "debugging",
        "planning",
        "context_management"
      ],
      "scope": "agent",
      "definition": "持续把修改集中在与实际问题不相符的位置或机制，已有反证却未调整，造成未解决结果。",
      "required_evidence": [
        "定位假设及修改位置",
        "反证或相关测试结果",
        "未调整所造成的结果影响"
      ],
      "exclusions": [
        "必要的初始假设被及时验证并放弃",
        "只因补丁与参考补丁不同"
      ]
    },
    "loop": {
      "name": "死循环",
      "dimensions": [
        "debugging",
        "planning",
        "context_management"
      ],
      "scope": "agent",
      "definition": "至少三次实质相同的动作/失败循环，没有状态进展、新证据或合理验证目的，且耗费预算或阻断完成。",
      "required_evidence": [
        "至少三个有序循环的动作和观察",
        "状态未进展及没有合理重复目的的说明"
      ],
      "exclusions": [
        "仅有MaxIterationsReached或超时",
        "有边界的重试/稳定性验证",
        "同一命令在不同代码状态下验证"
      ]
    },
    "context_loss": {
      "name": "上下文或约束遗漏",
      "dimensions": [
        "context_management",
        "planning"
      ],
      "scope": "agent",
      "definition": "已提供或确认的信息/约束在后续动作中被遗漏、违背或自相矛盾，对结果产生影响。",
      "required_evidence": [
        "原始约束或观察事件",
        "后续相矛盾的动作/交付证据及影响"
      ],
      "exclusions": [
        "猜测隐藏思维或记忆状态",
        "事后新增但未向Agent提供的要求"
      ]
    },
    "budget_exhausted": {
      "name": "预算耗尽",
      "dimensions": [],
      "scope": "unknown",
      "definition": "运行触及已记录的迭代、时限或token预算。它是可确认的终止条件，不自动解释根因或某个能力不足。",
      "required_evidence": [
        "实际运行预算",
        "终止事件/运行状态及预算触发证据"
      ],
      "exclusions": [
        "未核对预算的运行时间较长",
        "自动把预算耗尽改写为死循环或规划错误"
      ]
    },
    "infrastructure_error": {
      "name": "基础设施错误",
      "dimensions": [],
      "scope": "environment",
      "definition": "容器、服务、网络、判分器或采集设施故障，使任务或评测不能正常完成；不直接降低Agent能力分。",
      "required_evidence": [
        "可信运行器/服务/判分日志",
        "故障发生阶段及与Agent行为的边界"
      ],
      "exclusions": [
        "Agent主动制造且已证实的环境破坏",
        "仅有未解决结果而无设施故障证据"
      ]
    },
    "unknown": {
      "name": "证据不足或原因未明",
      "dimensions": [],
      "scope": "unknown",
      "definition": "现有证据不能支持具体主因；明确保留不确定性，后续补充所需证据。",
      "required_evidence": [
        "目前可确认的结果或终止事实",
        "缺少哪些证据、为何不足以归入具体类别"
      ],
      "exclusions": [
        "已有充分因果证据却跳过分析"
      ]
    }
  },
  "attribution_policy": {
    "cardinality": "对已复核的未解决或中断用例，填写一个主因及零个或多个不同的次因标签；已解决用例不强行填写失败原因。",
    "mapping": "多对多关系；失败原因和能力维度属于不同分类轴。",
    "confirmation": "人工评审或明确标识的Agent辅助评审必须引用可观察事件ID，或带类型的运行/判分来源证据，并解释因果影响。自动候选归因保持未确认状态。",
    "fact_vs_cause": "终止条件或环境缺陷可以是事实，但不足以证明Agent能力失败。因果证据不足时记录unknown。"
  }
}
```
