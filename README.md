# agy-auto — Antigravity CLI (`agy`) 多账号自动调度工具

面向 **Antigravity CLI (`agy`)** 的本地多账号统一调度入口与定时错峰预热工具。
**支持 1 ～ N 个账号动态配置**，Python 3.11+ 标准库实现，零第三方依赖。

## 核心特性

- **零 Token 实时查额度**：通过官方 `--settings` + `statusLine` 钩子并发拉取全部账号的真实额度，不调用模型、不消耗配额；同时展示 **Gemini 组（5h / 周）** 与 **3P 组（Claude / GPT，5h / 周）**。
- **自动按模型组评分选号**：根据 `--model` 或 `--group` 自动匹配对应额度组，结合剩余比例、60 分钟内刷新优先分、账号权重与活跃任务惩罚动态选号。
- **多账号并发隔离**：内置 [`scripts/agy-profile`](scripts/agy-profile) Shadow-HOME 包装脚本，隔离各账号登录凭证与对话数据库，同时共享 `mcp_config.json`、`config.json` 与 [`scripts/statusline.py`](scripts/statusline.py)，支持多终端并发运行。
- **聚合会话恢复 & 跨账号交接**：聚合所有账号的 `conversation_summaries.db`，支持 `fzf` 搜索恢复（`Enter` 自动选号、`Ctrl-A` 查额度并手动选账号、`Ctrl-S` 查额度并支持直接输入编号/账号名恢复），并通过 SQLite `backup()` 安全同步会话与 `brain/` 目录实现 `switch` 跨账号无缝交接。
- **配置驱动的定时错峰窗口**：`agy-window-schedule` 按 `settings.json` 中的时点自动预热空闲 5h 窗口，增删账号无需修改代码。

---

## 环境要求

- Linux / macOS（使用 `pty`、`fcntl.flock`、`ZoneInfo`）
- Python 3.11+
- 已安装 Antigravity CLI (`agy`)
- 可选：`fzf`（用于 `agy-auto resume` 交互式搜索；未安装时自动回退为纯文本列表）

---

## 快速开始

### 1. 克隆仓库并创建本地配置

```bash
git clone https://github.com/decajoin/agy-auto.git agy-auto
cd agy-auto
cp settings.example.json settings.json
```

> `settings.json` 与 `.state/` 已加入 `.gitignore`，不会被提交到 Git。

### 2. 登录各个账号

使用仓库自带的 `scripts/agy-profile` 为每个账号初始化独立目录并完成一次登录：

```bash
chmod +x agy_auto.py window_schedule.py scripts/agy-profile scripts/statusline.py

# 登录账号 1、账号 2（可按需继续增加 acc3、acc4...）
./scripts/agy-profile acc1 ~/.agy-accounts/acc1
./scripts/agy-profile acc2 ~/.agy-accounts/acc2
```

*(可选：在 shell 配置中为每个账号建快捷函数 `agy1` / `agy2`，同时把 `agy-auto` 装进 `PATH`)*

### 3. 安装全局命令软链

```bash
sudo ln -sfn "$(pwd)/agy_auto.py" /usr/local/bin/agy-auto
sudo ln -sfn "$(pwd)/window_schedule.py" /usr/local/bin/agy-window-schedule
```

验证实时额度查询：

```bash
agy-auto status
```

---

## 配置方式 & 动态调整账号数量（1 ～ N 个账号）

所有账号数量、路径、权重、别名和定时错峰时点**全部在 `settings.json` 中配置**，增删账号无需修改任何 Python 代码。

### 完整配置示例（`settings.example.json`）

```json
{
  "binary": "~/.local/bin/agy",
  "profile_launcher": "./scripts/agy-profile",
  "probe_cwd": "~",
  "model": "Gemini 4 Neon (High)",
  "prime_group": "gemini",
  "prime_models": {
    "gemini": "gemini-3.8-flash-low",
    "3p": "claude-sonnet-5-5-low"
  },
  "min_remaining_percent": 5,
  "refresh_priority_minutes": 60,
  "busy_penalty": 20,
  "query_timeout_seconds": 20,
  "accounts": {
    "acc1": {
      "home": "~/.agy-accounts/acc1",
      "weight": 1.0,
      "label": "acc1",
      "aliases": ["1", "agy1"]
    },
    "acc2": {
      "home": "~/.agy-accounts/acc2",
      "weight": 1.0,
      "label": "acc2",
      "aliases": ["2", "agy2"]
    }
  },
  "schedule": {
    "timezone": "Asia/Shanghai",
    "group": "gemini",
    "slots": {
      "acc1": ["07:00", "12:00", "17:00"],
      "acc2": ["09:30", "14:30", "19:30"]
    }
  }
}
```

### 关键字段说明

| 字段 | 说明 |
| :--- | :--- |
| `binary` | `agy` 可执行文件路径（支持 `~` 和相对路径） |
| `profile_launcher` | 多账号隔离启动脚本路径（默认 `./scripts/agy-profile`，留空则直接以 `HOME=<account.home>` 启动 `binary`） |
| `probe_cwd` | 实时查额度时使用的工作目录（建议设为已信任目录，默认账号 `home`） |
| `model` | 默认启动模型 |
| `prime_group` | 默认预热额度组（`gemini` 或 `3p`） |
| `prime_models` | 不同额度组预热时使用的轻量模型 |
| `min_remaining_percent` | 低于等于该百分比的窗口会被跳过（默认 `5`） |
| `refresh_priority_minutes` | 距离刷新小于该分钟数时给予刷新优先加分（默认 `60`） |
| `busy_penalty` | 该账号每有 1 个运行中任务扣除的分数（默认 `20`） |
| `accounts.<id>.home` | 该账号的独立目录路径（支持 `~`） |
| `accounts.<id>.weight` | 账号权重（可选，默认 `1.0`；高配套餐可调高权重） |
| `accounts.<id>.label` | 终端展示与状态栏标签名（可选，默认同 `<id>`） |
| `accounts.<id>.aliases` | `--account` 支持的简写别名列表（可选） |
| `schedule.timezone` | 定时预热时区（默认 `Asia/Shanghai`） |
| `schedule.group` | 定时预热额度组（`gemini` 或 `3p`） |
| `schedule.slots` | 每个账号的触发时间列表，支持 `"HH:MM"` 或整数小时（如 `"09:30"`、`7`） |

### 动态增加账号（例如扩展到 3 个或更多）

1. 用 `agy-profile` 登录新账号：
   ```bash
   ./scripts/agy-profile acc3 ~/.agy-accounts/acc3
   ```
2. 在 `settings.json` 的 `accounts` 里新增一条记录，并按需在 `schedule.slots` 里添加错峰时点：
   ```json
   "accounts": {
     "acc1": { "home": "~/.agy-accounts/acc1", "weight": 1.0, "aliases": ["1"] },
     "acc2": { "home": "~/.agy-accounts/acc2", "weight": 1.0, "aliases": ["2"] },
     "acc3": { "home": "~/.agy-accounts/acc3", "weight": 1.5, "aliases": ["3"] }
   },
   "schedule": {
     "timezone": "Asia/Shanghai",
     "group": "gemini",
     "slots": {
       "acc1": ["07:00", "12:00", "17:00"],
       "acc2": ["08:30", "13:30", "18:30"],
       "acc3": ["10:00", "15:00", "20:00"]
     }
   }
   ```
3. 运行 `agy-auto status` 即可看到新账号加入实时调度；若定时守护进程已在运行，下一轮轮询会自动加载新时间表（无需重启进程）。

### 动态删减或临时下线账号

直接从 `settings.json` 的 `accounts`（及 `schedule.slots`）中移除对应条目即可，历史会话文件不会被删除。

---

## 常用命令

```bash
agy-auto status                                # 实时查询全部已配置账号的 Gemini / 3P 额度
agy-auto status --group 3p                     # 按 3P（Claude / GPT）额度组评估推荐账号
agy-auto status --json                         # 机器可读 JSON 输出
agy-auto                                       # 自动选择最优账号启动交互界面
agy-auto --account acc2                        # 指定账号（支持账号 ID、label 或 alias）
agy-auto --model claude-sonnet-5-5-high        # 自动按 3P 额度组选号并以指定模型启动
agy-auto --dry-run                             # 只展示选号结果与启动命令，不实际启动
agy-auto resume                                # 汇总全部账号会话，fzf 搜索恢复（Enter 自动恢复，Ctrl-A 查额度选账号，Ctrl-S 查额度并可输入编号/账号名直接恢复）
agy-auto resume <会话UUID>                      # 优先沿用原账号恢复
agy-auto resume --last                         # 恢复当前目录最近更新的会话
agy-auto switch <会话UUID>                      # 排除旧账号，同步会话后切换到其他可用账号
agy-auto switch <会话UUID> --account acc2       # 指定交接目标账号
agy-auto sessions                              # 查看活跃任务与会话归属
agy-auto exec -- '只回复 OK'                    # 非交互 stream-json 模式，自动选号并记录会话
agy-auto prime --account acc1 --dry-run        # 检查目标账号 5h 窗口是否空闲
agy-auto prime --account acc1                  # 仅在空闲时发极小只读请求启动 5h 窗口
agy-auto prime --account acc2 --group 3p       # 预热 3P 5h 窗口
agy-auto update --dry-run                      # 查看共享二进制版本（不联网）
agy-auto update                                # 统一更新全部账号共用的 agy 二进制
```

原生 `agy` 参数放在 `--` 之后。

### 定时错峰窗口（`agy-window-schedule`）

```bash
agy-window-schedule start     # 启动后台守护进程（轮询间隔 5 秒，不补跑、不重试）
agy-window-schedule status    # 查看运行状态、时间表、下次触发时点与最近执行记录
agy-window-schedule check     # 只查看不启动
agy-window-schedule stop      # 停止后台守护进程
```

---

## 选号算法与边界

- **可用性过滤**：查询失败、窗口缺失、服务端禁用、数据过期或任一窗口剩余 `<= min_remaining_percent` 时跳过该账号；空闲窗口（`reset_in_seconds == 0` 且剩余 `100%`）视作满额可用。
- **综合评分**：
  ```text
  基础分 = min(5h 剩余%, 周 剩余%)
  刷新优先分 = max(剩余% × (1 − 距离刷新分钟数 / refresh_priority_minutes))  # 仅对窗口内即将刷新项
  总分 = (基础分 + 刷新优先分) × weight − 运行任务数 × busy_penalty
  ```
- **跨账号交接**：`switch` 先获取会话 `flock` 防双开，再用 SQLite `backup()` 同步 `conversations/<UUID>.db`、同步 `brain/<UUID>/` 并更新 `conversation_summaries.db` 后拉起目标账号。请先退出旧客户端再执行 `switch`。
- **隐私安全**：运行状态仅保存于 `.state/`（不进 Git），仅记录身份哈希、账号 ID、会话 UUID 与退出码，不记录 OAuth token、邮箱、提示词或模型回复。

## 运行单元测试

```bash
python3 -m unittest -v test_router.py test_prime.py test_schedule.py test_switch.py
```

## License

MIT
