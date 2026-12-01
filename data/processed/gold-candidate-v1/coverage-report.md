# 黄金标注候选 v1

**30条候选，0条已完成黄金标注。**

难度：简单9、中等15、困难6；覆盖80条回归中的全部16个已有场景组合和12仓库。
4个难度代理边界锚点见boundary-candidates.json；它们不是已验证的过程评分边界。
发现匹配候选的历史运行：0/30；全部仍需绑定、核验并独立标注。
高/低过程分未知，尚不能宣称分数均衡；没有计算真实标注Kappa，也没有迭代冻结的Rubric v1。

| 实例 | 难度候选 | 仓库 |
| --- | --- | --- |
| django__django-14855 | 简单 | django/django |
| django__django-14155 | 中等 | django/django |
| django__django-15996 | 中等 | django/django |
| sympy__sympy-19007 | 困难 | sympy/sympy |
| scikit-learn__scikit-learn-15535 | 中等 | scikit-learn/scikit-learn |
| pytest-dev__pytest-9359 | 简单 | pytest-dev/pytest |
| pylint-dev__pylint-7228 | 中等 | pylint-dev/pylint |
| matplotlib__matplotlib-22711 | 困难 | matplotlib/matplotlib |
| mwaskom__seaborn-3407 | 简单 | mwaskom/seaborn |
| pallets__flask-4045 | 困难 | pallets/flask |
| pydata__xarray-4248 | 简单 | pydata/xarray |
| astropy__astropy-14182 | 困难 | astropy/astropy |
| django__django-14752 | 中等 | django/django |
| scikit-learn__scikit-learn-25638 | 困难 | scikit-learn/scikit-learn |
| django__django-11564 | 困难 | django/django |
| django__django-10924 | 简单 | django/django |
| sphinx-doc__sphinx-8282 | 中等 | sphinx-doc/sphinx |
| psf__requests-863 | 中等 | psf/requests |
| django__django-12113 | 简单 | django/django |
| sympy__sympy-14317 | 中等 | sympy/sympy |
| matplotlib__matplotlib-22835 | 中等 | matplotlib/matplotlib |
| pytest-dev__pytest-7373 | 中等 | pytest-dev/pytest |
| astropy__astropy-6938 | 简单 | astropy/astropy |
| pylint-dev__pylint-7993 | 简单 | pylint-dev/pylint |
| mwaskom__seaborn-2848 | 简单 | mwaskom/seaborn |
| sphinx-doc__sphinx-8435 | 中等 | sphinx-doc/sphinx |
| psf__requests-1963 | 中等 | psf/requests |
| sympy__sympy-21379 | 中等 | sympy/sympy |
| matplotlib__matplotlib-26020 | 中等 | matplotlib/matplotlib |
| scikit-learn__scikit-learn-13584 | 中等 | scikit-learn/scikit-learn |

先复制run-map.template.json并补充真实运行目录，再使用harness.gold_workflow绑定标注表。
规范：项目docs/gold-annotation.md。所有原始字段与上游一致，原始母库、v1/v2、专项及Rubric v1保留不变。
