# 属性复核

从包根用 Python 3.10+ 执行，脚本只读取本地文件。退出码 0 表示该项格式或计算检查通过，1 表示需复核，2 表示无效输入。每条命令可用 --format json 输出结构化结果。

```sh
python -B scripts/attribute_review.py coverage rows.json --allow rank
python -B scripts/attribute_review.py cross-tab cases.csv --id case --by rank dtype
python -B scripts/attribute_review.py constraints margins.json
```

rows.json 示例

```json
[{"attribute":"rank","scope":"v1","grade":"C","kind":"local","source":"panel-1","conclusion":"2","unknown":"线上分布","decision":"仅本地"}]
```

cases.csv 需要同范围、唯一的 case 和列名。按需要用 --where 筛选版本和批次。仅在交叉关系获准时才列多列。--slice-steps 是可选的五掩码格式扩展，不能当通用属性。margins.json 可用 {"rows":[0.4,0.6],"columns":[0.5,0.5]} 检查边际约束，秩不足时不构造唯一联合表。

其余命令和字段样例见 [独立合成测试](../tests/test_attribute_review.py)。cost 区分预计、最坏和实耗。audit 优先使用 --reference 归一化证据，--archive 为可选的旧归档适配。compare 要求同版本范围、同窗口与同参考，按公开点 ID 配对，可附同版复测。只比较已知输入。脚本不授予读取材料、交叉分析和外发权限。

compare 中 id 为行标识，source 为独立回执标识。同一归档内多份回执请使用可核对的不同记录标识。重复来源即使改名也不能当独立对照。
