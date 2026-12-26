# 答复与验收

1. 一屏摘要给出问题、范围、结论、影响、主要反例与未验证项。
2. 原始观测绑定批次、请求、对象、来源、版本、实际时窗、单位、时间与命中。计划、执行、收到回执与命中分列。
3. 每条主张独立编号，列已测、未测、已测未知、确认值、条件、误差和相反解释。未测 UNTESTED、未知 UNKNOWN、否定 FALSE、不适用 NA、冲突 CONFLICT 分开。
4. execution、validity、verdict、acceptance 各自记录。成功不能代替有效，通过验收的未知也不能算已确认。允许部分通过。维护者决定验收。
5. A 为直接原件，B 为有条件推导，C 为本地观测，D 为假设，UNKNOWN 为证据不足。归档声明不能自动升级为平台原件。覆盖率、输入比例、当前贡献、增分与剩余空间分别写分母。
6. 报告复用和新增、实耗和未决尝试。明确停止理由、允许继续的范围、待核证据和交接对象。纠错追加新 ID、supersedes 和原因，保留原始引用。
7. 必交 report.md、summary.json、conclusions.csv。有观测、关系、费用或复算时分别附 observations.csv、relations.csv、costs.csv、reproduce.md。使用 [合成包](example/report.md) 字段。无观测时说明缺项。关联 ID 以分号分隔，非公开材料只给获准的脱敏引用。
8. 核对题目、身份、条件一致性、命中、可识别性和证据充分性。复算后再对照报告和摘要。每条结果都可退回或撤回。批次完成不触发后续任务。

运行 `python -B scripts/handoff.py references/example`，输出 Hub 研究导入的预演体。脚本只检查结构、引用及基本条件，不代表平台核验。
