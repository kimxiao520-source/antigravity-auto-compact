# antigravity-auto-compact

Google Antigravity 独立自动上下文压缩工具（支持 **Windows / macOS / Linux**，Python 3.10+ 零第三方依赖）。

基于 [vittoriocompagno/antigravity-kit](https://github.com/vittoriocompagno/antigravity-kit)（MIT License）单独拆出自动压缩模块并补充 Windows 原生适配（`msvcrt` 非阻塞锁、`pythonw.exe` 无窗后台守护、开机自启、`hooks.json` 损坏备份与容错、2 MB 自适应日志读取）。

## 为什么需要它

- **空闲压缩（默认 150k tokens / 空闲 15 分钟）**：在上下文迈过 Gemini 长上下文高计费区间前自动执行 `/compact`。
- **高上下文立即压缩（默认 250k tokens）**：通过 `Stop` Hook 在单轮结束后 3 秒触发压缩（相比 400k 更不易撞上代理/上游 ~60 秒 SSE `EOF` 超时）。
- **失败自动重试冷却（30 分钟）**：偶发断连失败不会死锁在同一步数。

## 前置条件

1. **Python 3.10+**（Windows 注意不要使用 Microsoft Store 的 `WindowsApps\python3.exe` 占位符）。
2. **官方 `agy` CLI**：本工具通过 `agy acp --stdio` 触发原生 `SYSTEM CHECKPOINT` `/compact`。如未安装 `agy` CLI，运行安装后可用 `doctor` 检查状态。

## 一键安装

### Windows（PowerShell）
```powershell
git clone https://github.com/kimxiao520-source/antigravity-auto-compact.git
cd antigravity-auto-compact
.\install.ps1
```

### macOS / Linux
```bash
git clone https://github.com/kimxiao520-source/antigravity-auto-compact.git
cd antigravity-auto-compact
./install.sh
```

> 安装完成后，**重启 Antigravity 或新建一个对话**，`Stop` Hook 即会生效；后台守护进程每 120 秒巡检一次已有对话。

## 常用命令

```bash
# 查看环境健康状态（Python / agy CLI / 数据库 / Hook）
python agy_auto_compact.py doctor --json

# 列出最近顶层会话与跳过/触发原因
python agy_auto_compact.py list

# 仅模拟检查，不实际触发压缩
python agy_auto_compact.py --dry-run --verbose

# 卸载（自动清理脚本、Stop Hook 与开机自启，保留其他 Hook）
python agy_auto_compact.py uninstall
```

## 常用配置（环境变量或命令行参数）

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGY_COMPACT_MIN_TOKENS` | `150000` | 空闲压缩阈值（tokens） |
| `AGY_COMPACT_IMMEDIATE_TOKENS` | `250000` | 回合结束立即压缩阈值（`0` 关闭） |
| `AGY_COMPACT_MIN_IDLE_SEC` | `900` | 空闲触发最短等待秒数（15 分钟） |
| `AGY_COMPACT_MAX_IDLE_SEC` | `3600` | 超过该空闲秒数的旧会话跳过（`0` 关闭） |
| `AGY_APP_DATA_DIR` | 自动识别 | `~/.gemini/` 下数据目录（`antigravity` / `antigravity-cli` / `antigravity-ide`） |

可在 `~/.local/state/agy-idle-compact/ignore.json` 写入 JSON 字符串数组（支持完整会话 ID 或前缀）忽略特定会话。

## 让 AI 直接帮你安装（复制发给 Antigravity）

```text
请帮我下载并安装 https://github.com/kimxiao520-source/antigravity-auto-compact ，先运行 `python scripts/lint_repo.py` 和 `python -W error::ResourceWarning -m unittest discover -s tests -t .`，检查本机 Python 3.10+ 和 agy CLI 是否就绪，然后执行安装脚本并运行 `doctor --json` 向我汇报结果。
```

## License

MIT License（详见 [LICENSE](LICENSE)，原项目归属 `vittoriocompagno/antigravity-kit`）。
