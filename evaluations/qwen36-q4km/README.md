# Qwen3.6-35B-A3B 量化前后评测

同一批 26 道自编题分别交给本机 BF16 和 Q4_K_M，每版使用相同的 llama.cpp 版本、CPU 配置、提示词、输出预算和贪心解码。题目覆盖三项待评测能力。

## 实测结果

Q4_K_M 在严格提取中少对 1 题，标准问答与 BF16 同分，开放问答各胜 1 题、平 2 题，代码修复多通过 2 题。代码修复差异出现在 BF16 触及输出上限的两题。结果对应这批自编题、关闭思考和固定输出预算。

| 指标 | BF16 | Q4_K_M |
| --- | ---: | ---: |
| 结构化提取整题全对 | 8/8 | 7/8 |
| 结构化提取 JSON 解析 | 8/8 | 7/8 |
| 字段精确率 / 召回率 / F1 | 100% / 100% / 100% | 100% / 84.85% / 91.80% |
| 中文标准问答 | 4/8 | 4/8 |
| 中文开放问答平均正确性 / 完整性（各满分 2） | 1.000 / 1.625 | 1.250 / 1.375 |
| 代码修复整题解决 | 3/6 | 5/6 |
| 补丁应用成功 / 尝试 | 4/4 | 6/6 |
| 修复测试通过 / 应运行 | 9/17 | 15/17 |
| 回归测试通过 / 应运行 | 9/15 | 15/15 |
| 代码生成达到长度上限 | 2 | 0 |
| 输入 / 输出 token | 3,215 / 2,406 | 3,215 / 2,137 |
| 推理批次实测墙钟 | 62 分 58.659 秒 | 1 分 27.483 秒 |

- **提取。** Q4_K_M 的 `EXT-08` 给 JSON 加上了 Markdown 围栏。去掉围栏后，5 个字段和值全部正确。其余 7 题两版全部通过。
- **标准问答。** 两版都答对 `QA-04`、`QA-05`、`QA-07`、`QA-08`，同时答错的 4 题涉及区间去重、候补排序、跨时区截止与组合成本。逐题答案见 [规则判分](results/rules.json)。
- **开放问答。** 由两个独立 Codex GPT-6 上下文按 v1 标准换序盲评，覆盖 4/4，两个顺序的胜负和平局结论均一致。Q4_K_M 在通知重试题胜出，BF16 在项目进展题胜出。发布建议题首句省略版本主语，预设评分口径将 48/50 归给拟发布版，两份回答均将 49/50 作为支持发布的依据。该题两轮均判平，完整性分数不同。胜负待人工复核 0 题。见 [盲评汇总](results/judge-summary.json)、[顺序一理由](results/judge-order-1.json) 和 [顺序二理由](results/judge-order-2.json)。
- **代码修复。** 两版均修好 `fix-gaps`、`fix-revisions`、`fix-aliases`，在 `fix-compact` 上生成相同补丁，并同时失败于两条数量归零后重新出现的用例。Q4_K_M 额外通过了 `fix-allocation` 和 `fix-average`。这两题的 BF16 回复均在 320 token 截断，对应的 6 项修复测试和 6 项回归测试未运行。两版均无补丁应用失败、测试执行超时或环境失败，未观测到 BF16 通过而 Q4_K_M 失败的用例。Q4_K_M 滚动平均补丁经静态阅读使用单趟滑动累计，自动测试覆盖的是功能行为。逐补丁和逐测试结果见 [BF16 验收](results/repair-bf16/scores.json) 和 [Q4_K_M 验收](results/repair-q4_k_m/scores.json)。
- **运行开销。** 两版使用 CPU 版 llama.cpp build 13528，提交 `03d923fdb`。BF16 的时长为首轮与补跑之和，含首轮 3 个 HTTP 等待超时，分开统计的 token 只计入已保存回答。Q4_K_M 一轮完成。时长均不含模型启动和判分阶段。本机可用物理内存小于 BF16 文件体积，此处耗时只反映本机运行。模型回答没有调用工具。

已有 PPL 记录使用同一份中文样本的 2 个区块。BF16 到 Q4_K_M 的 PPL 为 23.5471 → 24.0619（+2.19%），文件从 64.61 GiB 缩至 19.71 GiB（-69.49%）。记录及本次运行参数见 [运行回执](results/run-config.json)。

[BF16 原始回答](results/bf16.jsonl) · [Q4_K_M 原始回答](results/q4_k_m.jsonl)

## 题集与验收口径

| 评测 | 题目 | 验收 |
| --- | --- | --- |
| 结构化提取 | [8 道](datasets/extraction.jsonl)，含空值、修订记录、跨日时区和嵌套字段 | 严格解析 JSON 对象，按顶层字段和值计算整题准确率、精确率、召回率及 F1 |
| 中文问答 | [8 道标准答案题，4 道开放题](datasets/qa.jsonl) | 标准题按全角归一、去首尾空白和大小写归一后匹配。开放题用同一标准独立盲评两个顺序 |
| 代码修复 | [6 道](code_repair/cases.jsonl)，每题有独立冻结的 Git 基线 | 审查候选差异，将补丁应用到该题基线，分别运行预先冻结的修复和回归测试 |

提取判分把数组顺序纳入字段值比较，布尔值和数字分开处理，等值 JSON 数字视为相同。绕在 JSON 外的 Markdown、解释文字和重复键均判格式错误。无法解析时计零个正确字段和零个可解析输出字段，预期字段仍计入召回率。字段指标按所有题的字段总数计算。

代码题为单文件 Python 仓库级小题，模型收到需求和原文件，提交替代源码。脚本将其转成可检查的 Git 补丁。测试只验证冻结用例覆盖到的行为，未测大项目推断能力或运行复杂度。工作台的[模型评测页](http://127.0.0.1:8765/#standalone-comparison-panel)展示这三项已保存的指标。重新运行使用下方的本机命令。

## 复现

从仓库根目录操作。模型文件路径、二进制版本、题集哈希及参数见 [run-config.json](results/run-config.json)。分别启动一个 CPU 版 `llama-server.exe`，将 `-m` 指向对应 GGUF，`--alias` 依次使用 `bf16` 和 `q4_k_m`，并应用配置中的 `setting`。本次监听地址是 `127.0.0.1`，端口为 `18767`。每次只启动本次评测的一个模型。

```powershell
$evalPath = "evaluations/qwen36-q4km"
$scratch = ".llamaquant/eval-replay"
python "$evalPath/run.py" --model bf16 --port 18767 --output "$scratch/bf16.jsonl"
# 关闭 BF16 实例，改用相同设置启动 Q4_K_M 实例
python "$evalPath/run.py" --model q4_k_m --port 18767 --output "$scratch/q4_k_m.jsonl"
python "$evalPath/score.py" $scratch --blind-dir "$scratch/blind"
python "$evalPath/code_repair/score.py" baseline --output "$scratch/baseline.json"
python "$evalPath/code_repair/score.py" stage --responses "$scratch/bf16.jsonl" --output "$scratch/repair-bf16"
python "$evalPath/code_repair/score.py" stage --responses "$scratch/q4_k_m.jsonl" --output "$scratch/repair-q4_k_m"
```

分别检查两个 repair 目录里的所有候选补丁。源码通过审查后，使用该目录 `stage` 打印的清单哈希执行 `code_repair/score.py verify --output <目录> --approved-sha256 <哈希>`。临时 Git 仓库用于固定文件和提交。测试进程使用当前用户权限，只执行已审查的补丁。

按 [中文开放题盲评 v1](datasets/judging.md) 独立评阅两份盲包，每个裁判只读取其中一份，判分后再读取映射表合并。
