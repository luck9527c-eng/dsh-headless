# dsh-headless

将新版 DeepSeek Harness（`dsh --profile headless`）封装为标准化 Agent Skill 与跨平台/Windows 友好的执行脚本，用于替代已移除的 `dsh run`，以非交互方式委派单次任务、代码审查、独立排障或多轮会话续传。

> 仓库地址：https://github.com/luck9527c-eng/dsh-headless  
> 如果你想让 AI 助手自动完成本 Skill 的安装、适配与自检，请直接把 [README_AI.md](./README_AI.md) 交给你的 AI。

---

## 本 Skill 可以做什么？

让你在 **Codex**、**Claude Code**、**Antigravity**、**Zcode** 等支持 Agent Skills 的主流 AI 开发代理中，**直接调用本机原生的 `dsh`**（DeepSeek Harness）协同工作，**彻底告别手动“Prompt 搬运工”**：

- **无需人工复制粘贴**：不再需要切到桌面端或另一个终端手动贴代码、等结果、再人工搬回主 Agent；主 Agent 可自动把子任务发给 `dsh --profile headless`，直接拿回结论继续推进。
- **跨 Agent 组合与第二意见（Second Opinion）**：主 Agent 写完方案或改完代码后，可直接拉起原生 `dsh` 做独立 Code Review、Bug 交叉诊断或方案对比。
- **上下文卸载（Context Offloading）**：把耗费上下文的独立探索、日志排查、文件审计等子任务外包给 `dsh` 单独跑完再回传摘要，保持主会话窗口轻量。
- **多轮续跑**：复杂任务可通过 `--summary-json` 拿到 `sessionId`，由主 Agent 自动接力追问或追加修复指令。

---

## 核心特性

- **适配新版 `dsh` 无头入口**：基于 `dsh --profile headless`（`dsh 0.3.0-rc.1` 实测可用），默认开启 `--permission-mode danger-full-access` 与 `--approval-policy never`，也可按需切换 `read-only` / `workspace-write`。
- **智能适配本机配置（防模型配置报错）**：
  - 支持 `$DSH_HOME`（默认 `~/.dsh`）：若用户已在 `profiles/headless/cordis.patch.yml` 自行配置模型，则直接尊重 `headless` 配置；否则自动读取 `desktop/cordis.patch.yml` 的 `agent-default-model`（同时兼容自定义 `llm-pi-ai` 与官方 `deepseek-official`；未设默认模型时优先匹配 DeepSeek 模型）。
  - **纯 CLI 用户免报错**：若本机无桌面端配置，自动平滑回退到原生 `headless` + 本地凭据；且仅在模型实际声明了 `reasoningEfforts` 时才注入推理挡位，避免不支持推理挡位的模型触发 `UNSUPPORTED_REASONING_EFFORT`。
- **零密钥落地**：运行前只抽取目标 Provider 配置写入临时 `--patch` 文件，退出后自动销毁，不在 Skill 目录中留存任何 API Key 或本地凭据；同时临时启用 `@deepseek-ai/dsh-credentials-local` 读取 `~/.dsh/.credentials.yaml`。
- **Windows UTF-8 与长文本防转义**：通过 `scripts/run_dsh.py` 将 Prompt 以 UTF-8 通过 `stdin`（`-`）管道传入，规避 Windows 下 `dsh.cmd` 在中文、多行文本、引号和 `$变量` 上的命令行转义与乱码问题。
- **自动注入 `low` 推理挡位**：运行时为所选 Provider 的模型补充 `low: low` 映射，支持 `off` / `low` / `high` / `max` 四挡切换。
- **防递归保护 & 静默看门狗（0 上下文污染）**：通过 `DSH_HEADLESS_ACTIVE=1` 阻止 `dsh` 嵌套调用自身（退出码 `3`）；脚本内部以 `--json` 静默监控每一轮事件与 `~/.dsh/sessions/` 写盘活动，正常执行期间不向调用方吐出任何心跳或过程噪音；只有连续 `--idle-timeout` 秒（默认 `600s`）彻底无任何活动时才判定失联，清理进程树并带出 `sessionId` 与 `lastEvent` 告警退出（退出码 `124`）。人工终端排障时可显式加 `--progress` 查看实时步骤。
- **单次直出 & 多轮续传**：默认纯文本直接打印到 `stdout`；需要多轮追问时可用 `--summary-json` 提取 `sessionId`，再配合 `--session-id` 续跑同一会话。

---

## 目录结构

```text
dsh-headless/
├── SKILL.md                # Agent Skill 主指令文件
├── scripts/
│   └── run_dsh.py          # 跨平台 / Windows 安全的 dsh headless 包装脚本
├── tests/
│   └── test_run_dsh.py     # 离线单元测试（无模型调用）
├── README.md               # 面向人类用户的说明文档
├── README_AI.md            # 面向 AI 助手的安装、配置与排障指南
├── LICENSE                 # MIT License
└── .gitignore
```

---

## 环境依赖

- **DeepSeek Harness CLI (`dsh`)**：已安装且 `dsh`（或 `dsh.cmd`）在系统 `PATH` 中。
- **Python**：Python 3.10+，并安装 `PyYAML`：
  ```bash
  pip install pyyaml
  ```
- **模型配置与凭据**：
  - 桌面端用户：默认自动读取 `~/.dsh/profiles/desktop/cordis.patch.yml` 中的 `agent-default-model` 与 `llm-pi-ai`，并通过 `~/.dsh/.credentials.yaml`（或对应环境变量）鉴权。
  - 纯 CLI 用户：传 `--no-desktop-patch`，由原生 `headless` 配置与环境变量（如 `DEEPSEEK_API_KEY`）鉴权。

---

## 安装方式

### 1. 克隆到全局 Skills 目录（推荐）

以 Antigravity（`~/.agents/skills/`）为例：

```bash
git clone https://github.com/luck9527c-eng/dsh-headless.git ~/.agents/skills/dsh-headless
```

> 若你的全局配置未注册 `~/.agents/skills`，请确认 `~/.gemini/config/skills.json` 中已包含该目录；或直接克隆到指定项目的 `.agents/skills/dsh-headless` / `.agent/skills/dsh-headless`。

### 2. 验证配置与离线测试

```bash
# 运行离线单元测试
python -m unittest discover -s ~/.agents/skills/dsh-headless/tests -v

# 验证配置合成（不发起模型请求）
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --dump-config
```

---

## 使用示例

### 单次任务（纯文本 `stdout`）

PowerShell 多行输入示例：

```powershell
@'
请审查 src/auth.ts 中的 Token 刷新逻辑，列出潜在竞态问题并给出修复建议。
'@ | python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd "D:/path/to/repo"
```

或使用 `--prompt` / `--prompt-file`：

```bash
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd /path/to/repo --prompt "Reply with exactly OK"
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd /path/to/repo --prompt-file ./task.txt
```

### 只读审计 & 切换推理挡位

```bash
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd /path/to/repo --permission-mode read-only --effort low --prompt "总结 src/ 目录结构"
```

### 多轮会话续传

```bash
# 第一轮：提取 sessionId 与最终结果
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd /path/to/repo --summary-json --prompt "分析模块 A 的性能瓶颈"

# 第二轮：传入上一轮返回的 sessionId 继续对话
python ~/.agents/skills/dsh-headless/scripts/run_dsh.py --cwd /path/to/repo --session-id "<sessionId>" --prompt "按方案 1 修改并运行测试"
```

### 常用参数与环境变量

| 参数 | 对应环境变量 | 说明 | 默认值 |
| :--- | :--- | :--- | :--- |
| `--prompt <text>` | - | 任务文本（通过 UTF-8 `stdin` 传给 `dsh`） | - |
| `--prompt-file <path>` | - | 从 UTF-8 文件读取任务文本 | - |
| `--cwd <path>` | - | `dsh` 执行时的工作目录 | 当前目录 |
| `--permission-mode <preset>` | - | `read-only` / `workspace-write` / `danger-full-access` | `danger-full-access` |
| `--approval-policy <policy>` | - | `ask` / `never` | `never` |
| `--add-dir <path>` | - | 透传给 `dsh --add-dir`（可重复指定） | `[]` |
| `--session-id <id>` | - | 恢复指定的历史会话 | - |
| `--json` | - | 原样透传 `dsh --json` 的 NDJSON 事件流 | `false` |
| `--summary-json` | - | 输出精简 JSON（`sessionId`、`finalText`、`reason`；失败时附带 `exitCode`/`lastEvent`/`stderr`） | `false` |
| `--idle-timeout <seconds>` | - | 静默看门狗失联判定阈值：连续无事件、无 stderr 且无 session 写盘的秒数（`0` 关闭） | `600` |
| `--progress` | - | 调试开关：向 `stderr` 实时打印语义化步骤/工具进度（默认关闭以保持 0 污染） | `false` |
| `--provider <id>` | `DSH_HEADLESS_PROVIDER` | 指定桌面端 `llm-pi-ai` 下的 Provider | 自动读取桌面端 `agent-default-model` |
| `--model <id>` | `DSH_HEADLESS_MODEL` | 指定模型 ID | 自动读取桌面端 `agent-default-model` |
| `--effort <tier>` | `DSH_HEADLESS_EFFORT` | 推理挡位：`off` / `low` / `high` / `max` | 桌面端默认或 `max` |
| `--desktop-patch <path>` | `DSH_HEADLESS_DESKTOP_PATCH` | 指定用于抽取 Provider 的 `cordis.patch.yml`（默认跟随 `$DSH_HOME`） | `$DSH_HOME/profiles/desktop/cordis.patch.yml` |
| `--no-desktop-patch` | - | 跳过桌面端配置抽取，直接跑原生 `headless` | `false` |
| `--dump-config` | - | 仅合成配置并输出 `dsh --dump-config` 结果 | `false` |

---

## 注意事项

- **`--profile desktop` 不可直接用于 CLI**：`dsh --profile desktop` 会直接报错退出（仅 Electron 桌面端可用），因此本 Skill 统一走 `--profile headless` + 动态 `--patch`。
- **防递归保护**：脚本会注入 `DSH_HEADLESS_ACTIVE=1`，若嵌套进程再次调用 `run_dsh.py` 将直接返回退出码 `3` 阻止死循环。
- **失败行为**：任何非 0 退出或网络不可达都会原样向上返回退出码与 `stderr`，脚本不会静默切换到其他备用 Provider。
