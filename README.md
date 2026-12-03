# Antigravity Workbench

简体中文 | [English](./README_EN.md)

> 一站式 Antigravity 本地可视化工作台：集多账号无感切换、模型配额实时监控与条件自动唤醒、项目与历史会话深度管理（含上下文编辑/无损克隆），以及 Skills 与 MCP 服务器可视化配置于一体的本地 Web 控制台。

## 功能特性

- **多账号管理与一键热切换**
  - 支持通过 Google OAuth 授权登录、手动填入 `refresh_token`，或一键扫描导入本机 `cockpit-tools` 账号库（兼容 AES-256-GCM 加密存储自动解密）。
  - 一键切换当前活跃 Antigravity 账号：自动刷新 OAuth Token、优雅关闭并重启 Antigravity 进程，同步写入 Windows 凭据管理器（`gemini:antigravity`）、桌面回退凭据、CLI 凭据与旧版 `state.vscdb`。
- **模型配额实时监控与条件触发器**
  - 实时查询并聚合 `gemini:5h`、`gemini:weekly`、`claude:5h`、`claude:weekly` 配额剩余百分比及重置时间，支持 10 小时 / 3 天 / 7 天 / 30 天历史趋势曲线回溯。
  - 支持按配额变化条件（回升增加 `increased`、满额重置 `reset_to_100`、`>=`、`<=`）绑定多条自动化命令，内置任务优先级调度、全局/单账号冷却时间（Cooldown）及二次复核防接口抖动（Anti-glitch Recheck）机制。
- **项目与历史会话深度管理**
  - 自动解析本地 Antigravity 数据库，按项目聚合展示会话列表（活跃/归档/运行中状态、步骤数、Checkpoint 数量），支持项目置顶拖拽排序、重命名、隐藏/恢复及项目目录迁移（可选连同磁盘文件夹一起移动并自动同步 SQLite 与 Protobuf 路径引用）。
  - 支持单条会话归档/恢复、跨项目移动、**会话无损克隆**（重写内部 UUID 与轨迹引用），内置单会话上下文 Token 曲线、缓存命中率与生成速率（TPS）分析面板。
  - 支持在线查看并直接修改空闲会话中的 `USER_INPUT`、`PLANNER_RESPONSE` 与 `CHECKPOINT` 压缩摘要（写入前自动生成 SQLite 备份）。
- **Skills 与 MCP 服务器管理中心**
  - 统一浏览和管理全局（`~/.gemini/config`）与各项目级（`.agents/skills`）Skills，支持在线新建、编辑 `SKILL.md`、启用/禁用切换、本地目录导入与跨项目分配。
  - 可视化增删改查 `mcp_config.json` 中的 `stdio` 与 `http` MCP 服务器，支持 JSON 片段批量导入、启停切换、配置自动备份，以及一键执行 JSON-RPC `initialize` 握手延迟与 `tools/list` 探测。
- **中英双语界面（简体中文 / English）一键无刷新切换**
  - 顶栏内置 `中文 | EN` 语言切换开关，偏好自动持久化至本地浏览器，并联动后端接口 `X-Lang` 多语言提示与历史日志双语渲染。

## 环境要求

- **操作系统**：Windows 10 / 11（凭据管理器注入与进程自动重启针对 Windows 深度适配）
- **Python 版本**：Python 3.8 及以上

## 快速开始

1. **克隆仓库**
   ```bash
   git clone https://github.com/czr27/antigravity-workbench.git
   cd antigravity-workbench
   ```

2. **安装依赖**
   ```bash
   pip install -r requirements.txt
   ```

3. **配置 OAuth 凭据（使用账号刷新 / OAuth 登录功能时必配）**
   将仓库中的 [`oauth_config.example.json`](./oauth_config.example.json) 复制为 `oauth_config.json`，并填入 OAuth 客户端参数（也可通过环境变量配置）：
   | 配置字段 / 环境变量 | 说明 | 示例占位符 |
   | :--- | :--- | :--- |
   | `client_id` / `ANTIGRAVITY_OAUTH_CLIENT_ID` | Google OAuth 客户端 ID | `YOUR_GOOGLE_OAUTH_CLIENT_ID.apps.googleusercontent.com` |
   | `client_secret` / `ANTIGRAVITY_OAUTH_CLIENT_SECRET` | Google OAuth 客户端密钥 | `YOUR_GOOGLE_OAUTH_CLIENT_SECRET` |

   > 运行时产生的账号、任务与日志数据会自动保存在本地 `data.json`（参考结构见 [`data.example.json`](./data.example.json)），所有数据库修改操作均会在本地 `backups/` 目录自动保留滚动备份，这些个人数据均已被 `.gitignore` 严格忽略。

4. **启动工作台**
   直接双击运行 `run.bat`，或在终端执行：
   ```bash
   python app.py
   ```
   启动后在浏览器访问：`http://127.0.0.1:63721`

## 运行单元测试

```bash
python -m unittest discover -s . -p "test_*.py"
```

## 目录结构

```text
antigravity-workbench/
├── app.py                        # FastAPI 主服务与 REST API 路由入口 (默认端口 63721)
├── antigravity_switcher.py       # Windows 凭据管理器读写、state.vscdb 注入与进程重启切换
├── oauth_client.py               # Google OAuth 授权链接构建、Code 换取与 Token 刷新
├── host_importer.py              # 本机 cockpit-tools 账号自动扫描与 AES-256-GCM 解密导入
├── quota_fetcher.py              # Cloud Code 配额拉取与 5h/weekly 桶聚合逻辑
├── scheduler.py                  # 定时配额轮询、防抖二次复核、冷却控制与自动触发任务执行器
├── conversation_service.py       # 项目与会话管理、无损克隆、Protobuf 上下文解析编辑及指标统计
├── skill_mcp_service.py          # 全局/项目级 Skills 管理与 MCP 配置读写及握手连通性探测
├── i18n.py                       # 后端请求级中英双语上下文（X-Lang / Accept-Language）辅助模块
├── static/
│   ├── index.html                # 单页可视化 Web 前端控制台
│   └── i18n.js                   # 前端完整中英双语词典与实时无刷新语言切换引擎
├── oauth_config.example.json     # OAuth 客户端凭据配置模板
├── data.example.json             # 本地状态存储结构示例模板
├── requirements.txt              # Python 依赖清单
├── run.bat                       # Windows 一键启动脚本
└── test_*.py                     # 核心模块单元测试套件
```

## 更新日志

### v1.1.0 (2026-11-27)
- **新增**：全站中英双语（`中文 / EN`）国际化支持，顶栏一键无刷新切换语言并自动记忆偏好，同步支持后端接口错误提示与运行日志的双语展示。
- **新增**：项目列表与会话表格新增累计总 Token 用量、平均缓存命中率（Cache Hit Rate）聚合统计，支持按 Token 用量升降序排序及 `transcript.jsonl` 增量缓存加速。

### v1.0.0 (2026-11-27)
- 初始公开发布：实现 Antigravity 多账号热切换、本机账号导入、5h/Weekly 配额监控与历史趋势图、防抖条件自动唤醒任务、项目与会话管理（置顶/改名/隐藏/迁移/克隆/上下文编辑/Token 与 TPS 统计），以及 Skills 与 MCP 服务器可视化配置与连通性测试。

## 支持与赞赏

如果这个项目对你有帮助，欢迎点亮右上角的 **⭐ Star** 支持一下！你的鼓励是持续维护与更新的最大动力。也欢迎通过微信扫码赞赏，请作者喝杯咖啡 ☕：

<p align="center">
  <img src="https://raw.githubusercontent.com/czr27/.github/main/assets/wechat-sponsor.jpg" width="200" alt="微信赞赏码" />
</p>
