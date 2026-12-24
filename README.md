# LlamaQuant

通过本地网页对 GGUF 模型执行 llama.cpp 量化。后台复用本机的 `llama-quantize.exe`，模型文件直接在本地磁盘上读写。

## 本地运行

当前版本可设置工作区目录、扫描和选择 GGUF，并从网页预检和运行量化。量化规格根据本机 `llama-quantize.exe` 的帮助信息提供，默认推荐 `Q4_K_M`。

使用 Python 3.12 以上和 Node.js 22.12 以上。从仓库根目录执行以下 PowerShell 命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
npm --prefix frontend ci
npm --prefix frontend run build
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8765
```

打开 [WebUI](http://127.0.0.1:8765/) 或 [后台接口文档](http://127.0.0.1:8765/docs)。开发前端时，可保持后台运行，在另一终端通过 `npm --prefix frontend run dev` 启动 Vite。

在 WebUI 打开「工作区设置」，选择模型库、导出目录和 llama.cpp 所在目录。目录需已存在。选定 llama.cpp 目录后，后台会在该目录下查找 `llama-quantize.exe`。清空该字段可恢复自动查找。设置保存在项目的 `.llamaquant/workspace.json`，重启后继续使用，保存的选项优先于下面的启动配置。

![Qwen3.6-35B-A3B 完成 Q4_K_M 量化后的工作台，显示进度、耗时、产物路径和日志](docs/images/quantization-complete.png)

## 暂停与继续

量化运行时可暂停并从原进度继续。暂停期间保留进程、已用内存和未完成文件，任务仍占用执行名额。关闭或刷新网页后可重新连接后台。后台退出或系统重启会中断进程，需重新启动量化任务。任务状态和日志保存在 `.llamaquant/tasks.sqlite3`。

## 量化困惑度评测

量化成功后，在「模型量化」的任务产物下展开「困惑度（PPL）」。选择 [PPL 评测集](评测集/困惑度-PPL.txt)、其他 UTF-8 文本文件或粘贴文本，再点击「开始评测」。后台通过 `llama-perplexity.exe` 对本次任务的原始 GGUF 和量化产物使用同一份文本，显示量化前后的 PPL、文件大小及变化。

![Qwen3.6-35B-A3B 的一份历史 PPL 评测结果，PPL 从 23.5471 升至 24.0619，GGUF 大小从 64.6 GiB 降至 19.7 GiB](docs/images/model-evaluation-result.png)

## 模型测评

在「模型测评」页选择一个本地 GGUF。三项任务各使用一份已保存的评测集。可直接评测预置题集，也可选择并保存新的 UTF-8 JSONL。每次评测、所用题集和结果都保存在本机，刷新后可继续查看。

| 评测 | 数据集与流程 | 基线主指标 |
| --- | --- | --- |
| 结构化提取 | 题集包含 `id`、`prompt` 和 `expected`。按规则校验输出 JSON。 | 整题正确率 |
| 中文问答 | 标准题按答案规则判分。开放题按评分细则单独打分，裁判 GGUF 在「工作区设置」配置。 | 标准题正确率。全开放题集使用正确性与完整性的平均分。 |
| 代码修复 | 使用随仓库提供的冻结题集或其子集。审阅候选补丁并确认后执行修复与回归测试。 | 整题修复成功率 |

可在「工作区设置」为三项测评配置固定基线 GGUF。某项缺少同题集、同评分条件的基线成绩时，点击「建立基线」测一次该模型。之后复用该模型的首条有效成绩。清空固定基线后，系统自动选择同题集、同评分条件的历史最佳成绩。

结果表左侧显示基线模型，右侧显示待测模型。差值为待测模型减基线，红色表示高于，绿色表示低于，灰色表示持平。每条评测记录保存启动时选定的基线，此前的双模型报告仍可在历史中查看。

三项测评使用同一工具目录下的 `llama-server.exe`。量化和评测共用执行名额。刷新页面可以重新查看正在运行的任务、待审补丁和已保存的结果。

数据集在 [评测集](评测集/)。题集说明见 [26 题评测](evaluations/qwen36-q4km/README.md) 和 [100 题评测](evaluations/gemma4-qwen36/README.md)。

## 启动配置

启动后台前可在同一终端设置以下环境变量作为初始配置。

| 环境变量 | 默认行为 |
| --- | --- |
| `LLAMAQUANT_MODEL_DIR` | 从仓库的 `models/` 目录扫描 GGUF，目录不存在时显示空列表。 |
| `LLAMAQUANT_OUTPUT_DIR` | 用仓库的 `outputs/` 作为草稿产物目录。 |
| `LLAMAQUANT_QUANTIZE_EXE` | 从 `PATH` 查找 `llama-quantize.exe`。设为本机可执行文件路径可覆盖默认查找。 |

## 首版范围

- 从配置的模型目录选择已下载完成的 GGUF。
- 选择量化规格，默认使用 `Q4_K_M`，并设置输出位置。
- 通过 `--dry-run` 预估产物大小，提前检查可用磁盘空间和文件重名。
- 启动、暂停、继续和取消单个量化任务，显示已处理张量数、耗时、日志和输出位置。

## 验收标准

用小型真实模型从网页完成一次量化，确认产物可被 llama.cpp 加载并生成文本。验证重名、输入未下载完成和任务取消时的状态及文件处理。再用完整的 Qwen3.6-35B-A3B 实测峰值内存、耗时和产物大小。
