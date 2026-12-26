# 离线复算

合成面板 sample-a 含两个输入，维度分别为 [2, 8] 和 [3, 5]。两行维度列表长度均为 2，未提供 dtype。没有线上读取。运行包根的 `python -B scripts/handoff.py references/example` 检查引用，得到一个待预演的 JSON 对象，输出不发送网络请求。
