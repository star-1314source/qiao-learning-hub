# 学习中枢后台（hubd）

一个后台进程，统一管好整套本地学习中枢的 7 个服务。默认无窗口后台运行，不占终端窗口，不需要手动一个个开。

## 管的是什么

| # | 组件 | 端口 | 浏览器 / 接口地址 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | PostgreSQL 数据库 | 5432 | — | OpenMAIC 的课堂数据库，用 `pg_ctl` 启停（退出时优雅关闭） |
| 2 | OpenMAIC 课堂 | 3000 | http://localhost:3000 | Next.js 开发服务 |
| 3 | 本地嵌入服务 | 8011 | http://127.0.0.1:8011/health | FastEmbed `bge-small-zh-v1.5`，给 DeepTutor 知识库做 RAG |
| 4 | DeepTutor 后端（学习中枢） | 8001 | http://127.0.0.1:8001/api/hub/health | `/api/hub/*` 学习中枢接口 |
| 5 | DeepTutor 前端 | 3782 | http://127.0.0.1:3782 | DeepTutor 原生页面 |
| 6 | 讲回去 TalkBack | 8788 | http://127.0.0.1:8788 | 日常入口 |
| 7 | OpenMAIC 自动同步 | — | — | `scripts/hub-watch.mjs`，每 15 秒扫描课堂（`updated_at` + 场景修订号 `rev`，只改一幕也能发现）并推送变化到 DeepTutor，无端口 |

## 怎么用（双击即可）

| 文件 | 作用 |
| --- | --- |
| `启动学习中枢.bat` | 后台按顺序启动全部服务，等全部就绪后在浏览器打开讲回去（日常入口，上课/写题/讲回去都在里面；DeepTutor 与 OpenMAIC 在后台自动运行）；控制台显示每个服务的启动结果，几秒后自动关闭（服务继续在后台运行） |
| `停止学习中枢.bat` | 按依赖倒序停止全部服务并退出守护（PostgreSQL 会优雅关闭） |
| `重启学习中枢.bat` | 先全部停止，再重新启动并打开讲回去 |
| `查看学习中枢状态.bat` | 显示守护进程是否在跑、每个服务的 PID / 重启次数 / 实时健康检查结果 |
| `开启开机自启.bat` | 登录 Windows 后自动在后台拉起整套服务（写入当前用户注册表 `Run` 项 `LearnHubDaemon`，不弹窗口） |
| `关闭开机自启.bat` | 取消开机自启（**默认没有开启**） |

> 关掉启动 / 状态用的控制台窗口不会停服务——服务由守护进程托管；要停请用 `停止学习中枢.bat`。

> 桌面入口：`桌面\启动学习中枢.bat` 直接转调本目录的 `启动学习中枢.bat`，双击效果相同。批处理会先验证 `python` 真能运行（避开 Windows 应用商店占位程序），不可用时自动回退到本机 `C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe`。

> **依赖提醒**：PostgreSQL 用的是 `C:\Users\ASUS\Desktop\qiao\_installers\pgembedded\package\native\bin` 里的 `pg_ctl.exe` / `postgres.exe`，属于后台必需组件，**不要删除或移动 `qiao/_installers`**。

## 命令行（等价操作）

在本目录下运行（需要 Python 3.11+，只用标准库）：

```
python hubd.py start [--open] [--no-wait] [--quiet]   # 后台启动全部并等待就绪（--open 就绪后打开讲回去）
python hubd.py stop                                    # 停止守护和全部服务
python hubd.py status                                  # 查看状态（全部健康时退出码 0，否则 1）
python hubd.py restart [--open]                        # 重启全部
python hubd.py logs [服务名] [-n 30]                    # 看某个服务日志，默认 hubd 日志
python hubd.py autostart on|off|status                 # 开机自启开关 / 查看
```

`logs` 可用服务名：`hubd`、`postgres`、`openmaic`、`embed`、`deeptutor`、`deeptutor_web`、`talkback`、`hub_watch`（另有 `pg_ctl.log` 记录 PostgreSQL 启停命令的输出）。

## 守护逻辑

- **顺序启动**：按 1→7 依次拉起，每一步用真实健康检查等到就绪再启动下一个；单个服务超时不会卡死其他服务，交给守护循环稍后重试。
- **巡检**：进入运行后每 3 秒一轮。子进程退出记录退出码并自动重启（运行超过 60 秒的稳定进程 2 秒后重启，刚起步就崩的 5 秒后重启）；重启次数一直累计在状态里。
- **健康检查**：HTTP / TCP 探活（端口是否监听、`/api/hub/health` 的 `ok`、`/api/health` 等），宽限期（服务启动后的前 12–30 秒）内不判失败；宽限期后每 2.5 秒一次，连续 5 次失败才重启（避免 RAG 计算繁忙时误判）。
- **自动接管**：`start` 之前如果这些端口被手动启动的服务占着，会先优雅停掉旧进程再统一托管，不会端口冲突。
- **单实例**：`run/hubd.pid` 存活时重复 `start` 只汇报状态，不会再起第二个守护。
- **日志轮转**：单个服务日志超过 8 MB 时，下次启动前改名为 `.log.old`。
- **退出清理**：收到 `stop` 后按依赖倒序结束所有子进程树（Python / Node 的子进程一起清），PostgreSQL 用 `pg_ctl stop -m fast` 优雅关闭。

## 文件与数据

```
学习中枢后台/
├── hubd.py                # 守护程序本体（纯标准库）
├── README.md
├── 启动学习中枢.bat 等 6 个 bat
├── run/
│   ├── hubd.pid           # 守护进程 PID
│   ├── state.json         # 实时状态快照（守护写，status 读）
│   └── stop.flag          # 停止请求标志（stop 写，守护读后退出）
└── logs/
    ├── hubd.log           # 守护事件（启停、退出、健康检查异常、重启）
    └── <服务名>.log        # 各服务自身的 stdout / stderr
```

所有学习数据仍在 `C:\Users\ASUS\Desktop\qiao\DeepTutor\data\`（知识库、三层记忆、笔记本、学习中枢索引），本目录只放控制程序和日志，不存学习数据。

## 常见问题

- **某个服务一直显示「等待自动重启」**：先 `python hubd.py logs <服务名>` 看它的日志；修复原因后守护会自动重试，无需重启守护。也可以 `停止学习中枢.bat` 再 `启动学习中枢.bat` 全套重来。
- **知识库状态是 `raw_only`**：本地嵌入服务（8011）没就绪或 DeepTutor 没配嵌入。`查看学习中枢状态.bat` 确认嵌入服务是否「正常」，再在讲回去档案页点一次同步即可建索引。
- **启动时提示「已接管并停止先前手动启动的进程」**：正常现象，说明之前有手动开的同端口服务，守护已把它们收编重开。
- **不想让它开机自启**：默认就没开；开过的话双击 `关闭开机自启.bat`。
- **在别的终端里已经手动开过某个服务**：直接双击 `启动学习中枢.bat`，守护会自动接管。

## 已实测（2026-12-18）

- 双击路径（由 Windows 资源管理器启动）：7/7 服务就绪，PostgreSQL 稳定运行（之前用直连方式在沙箱命令结束时被清理，改用 `pg_ctl` 托管后解决）；就绪后约 15–25 秒。
- 自动恢复：强制结束讲回去进程，守护约 4 秒后重新拉起并就绪，状态里重启次数 +1。
- 停止：`停止学习中枢.bat` / `hubd.py stop` 后 6 个端口全部关闭、所有 postgres / node 子进程退出、守护退出，无残留。
- 启动后实测 `GET /api/hub/context`：返回 `engine: "deep-tutor-rag"` 命中，30 个 OpenMAIC 课堂数据完好。
- 实测修复的一个坑：讲回去 `server.py` 启动横幅里有 `✓` 字符（不在 GBK 字符集内），输出被重定向到日志时会 `UnicodeEncodeError` 直接退出；已改成 `OK` 并给守护子进程统一加 `PYTHONUTF8=1`。

## 2026-12-21 稳定性修复

- **清洗子进程环境**：新增 `child_env()`，拉起任何子进程（含 `pg_ctl`）前剔除 `NODE_OPTIONS`、`PYTHONPATH`、`PYTHONSTARTUP`、`BASH_ENV`、`NODE_EXTRA_CA_CERTS`、`GENIE_TRASH_DIR` 以及 `CODEBUDDY_` / `SANDBOX_` / `LSBOX_` / `WORKBUDDY_` / `BASH_FUNC_` 前缀的变量，避免外部注入的 Node / Python 钩子让 Next 崩溃或子进程启动几秒就 `exit=5`。
- **放宽启动等待与宽限**：OpenMAIC 480s / 420s，DeepTutor 后端 300s / 150s（探测超时 25s），本地嵌入 180s / 120s，DeepTutor 前端 240s / 120s。避免清缓存后首次全量编译被健康检查误判死亡而反复杀重启。
- **脱离命令行进程组启动子进程**：子进程用 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`（非 Windows 为 0）启动，避免启动它的宿主机命令行会话结束时按进程树清场，把全套服务带走。
- 背景：2026-12-20 23:05–23:21 OpenMAIC 的 Turbopack 连续 panic，叠加 C 盘只剩 2.3MB，8001 长时间处于重启循环（表现为 `WinError 10061`）。以上修复后 7 项全部 `[OK]`、重启次数 0，稳定运行。

## 2026-12-21 01:10 补充修复：DeepTutor 后端事件循环卡死（8001 timed out）

- **现象**：8001 仍监听，但 `/api/hub/health` 25 秒不返回；`py-spy dump` 显示主线程卡在 `WebSourceSyncScheduler._loop → _synchronize_sources → get_all_web_sources → list_knowledge_bases`，GIL 长期被占（CPU 跑满 1 核，日志停止输出）。
- **根因**：知识库已累积 261 个，`KnowledgeBaseManager.get_all_web_sources()` 对每个库都调用一次 `get_web_sources()`，而后者每次都会重跑 `list_knowledge_bases()` → 全量重载并 deepcopy 755KB 的 `kb_config.json`；实测单次枚举 **11.59 秒**。WebSource 调度器每 15 秒在事件循环里同步跑一次，把 8001 拖死，hubd 健康检查因此超时。
- **修复**（`DeepTutor`，补丁 `patches/2026-12-21-deeptutor-web-source-scan.patch`）：
  - `manager.py` 的 `get_all_web_sources()` 改为：`list_knowledge_bases()` 只调一次，再直接为每个库读一次 `metadata.json` 里的 `web_sources`。实测枚举耗时 **11.59s → 0.14s（首次）/ 0.04s**。
  - `scheduler.py` 枚举调用改为 `await asyncio.to_thread(owner_manager.get_all_web_sources)`，即使以后变慢也不阻塞事件循环。
  - 应用方法：在 `C:/Users/ASUS/Desktop/qiao/DeepTutor` 下 `git apply patches/2026-12-21-deeptutor-web-source-scan.patch`（备份文件 `*.bak-20261221` 已留）。
- **验证**：结束卡死进程后由守护自动重启（PID 5316，重启计数 2）；`/api/hub/health` 200 约 12–15ms、`/api/hub/context` 200 约 18–33ms，跨过同步周期仍稳定，进程 CPU 4 秒仅 0.05s。
