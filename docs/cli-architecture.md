# ShipSmith 轻量 CLI 架构

## 目标与边界

提供独立安装的 `shipsmith` 命令，与 Web Panel 并列，复用 Core `/api/v1`，不访问数据库、不读取服务端密钥、不操作 Docker/SSH、不自行实现迁移、回滚或调度。开发本 CLI 不触发真实部署。

首版：登录/退出、项目列表与状态、固定 commit 部署、部署历史与详情、增量部署日志及等待结果。暂不做项目编辑、服务启停、回滚、Feature Flag、多配置 profile 或长效 API token；后续通过同一个 API 客户端扩展。

## 目录与依赖

在 `packages/cli` 建立独立 Python >=3.10 包 `shipsmith-cli`，命令入口 `shipsmith`。沿用后端 Python 生态，但不依赖 API、Agent、数据库包。

- `main.py`：标准库 argparse，参数校验、确认、输出、退出码。
- `config.py`：URL 校验、环境变量解析、原子配置写入和凭据权限。
- `client.py`：唯一 HTTP 边界，httpx 同步客户端、Bearer 认证、超时与错误归一化。
- `tracking.py`：根据 Core 能力选择事件游标或旧版 seq 分页，轮询部署状态，终态后补拉日志。
- `tests/`：使用 httpx MockTransport 与临时目录，不连接真实服务。

运行依赖只使用 `httpx>=0.27,<1`；不用 Typer/Rich，不增加常驻进程。

## 命令契约

```sh
shipsmith login --url http://127.0.0.1:18180 --username admin
shipsmith projects
shipsmith status 7
shipsmith deploy 7 --commit d811401            # 交互确认，默认等待并显示日志
shipsmith deploy 7 --commit d811401 --yes --no-wait
shipsmith deployments 7 --limit 20
shipsmith show 123
shipsmith logs 123 --follow
shipsmith logs 123 --after-cursor 17          # 新版 Core，继续读入库变更
shipsmith logs 123 --download > deployment-123.log
shipsmith --json show 123
shipsmith logout
```

`logs` 使用部署 ID，不是项目 ID，也不是应用运行日志。`deploy --commit` 必填，接受 7–40 位十六进制 Git SHA（Agent 负责解析短 SHA；需要严格可复现时使用完整 SHA），不隐式部署分支 HEAD，不自动提交/push 本地代码。普通 deploy 不传 services，遵循服务器项目配置。指定 `--services api,web` 时，仅本次请求携带 services，不修改项目配置；app 范围内必须是 app_services 的子集。部分部署沿用 Agent 现有行为，跳过迁移。确认摘要显示 requested_services 和跳过迁移提示。部署前读取项目详情，显示服务器、项目、环境、commit、配置服务范围并确认；非交互须 `--yes`。POST 不自动重试，防止响应丢失后重复部署。

全局参数 `--url`、`--config`、`--json` 放在子命令之前。URL 接受站点根或 `/api/v1`。等待参数 `--timeout`、`--poll-interval` 为正数，默认分别 3600 秒、2 秒。`--no-wait` 只确认排队，不代表发布成功。

## 认证与安全

- 密码通过 getpass 输入；CI 可用 `login --password-stdin`，不提供密码命令行参数，不保存密码。
- 登录只保存 API URL 和服务端签发的用户 access_token（不是 Agent token）。默认 `$XDG_CONFIG_HOME/shipsmith/cli.json`，否则 `~/.config/shipsmith/cli.json`；独立文件避免覆盖 Agent 配置。新配置目录 0700、配置文件 0600，使用同目录临时文件原子替换；拒绝符号链接配置文件及权限过宽的凭据文件。
- URL 优先级：`--url` > `SHIPSMITH_URL` > 配置。token 优先 `SHIPSMITH_TOKEN`，否则仅使用与目标规范化 URL 一致的配置 token，禁止把旧站点 token 发往新站点。环境 token 不落盘。显式 URL 的新登录不依赖旧 token，可替换权限正确但内容损坏的配置；显式 URL + 环境 token 可绕过无关的本地配置。符号链接与权限检查仍适用于配置的保存和删除。
- 默认验证 TLS，不支持 insecure；HTTP 仅允许 localhost/loopback，远程要求 HTTPS；拒绝 URL userinfo、query、fragment 和非 API 路径。不跟随重定向，避免凭据外泄。
- 401 提示重新登录；当前服务端无 refresh API，不伪造 JWT、不读服务器密钥、不自动重置账号。
- CLI 不把整个项目详情输出出来（详情可能包含敏感字段），只打印必要字段。API 错误不回显任意原始响应体。JSON 仅输出安全挑选字段；日志仍依赖服务端脱敏，不应主动打印凭据。

## 跟踪与退出码

新版 Core 在 detail 返回 `log_cursor_version: 1`。CLI 使用 `GET /deployments/{id}/logs/feed?after_cursor=N&limit=1000`，根据 `has_more` 拉完当前分页后检查状态，支持多 target、晚到低 seq 和同日志内容修订。JSON 结果中的 `log_cursor` 可用于 `logs --after-cursor N` 继续读取；事件日志显示 target、seq、cursor。Core 为每个部署分配事务串行的持久游标，详见 [日志游标协议与迁移](deployment-log-cursor.md)。

旧 Core 回退到 `GET /deployments/{id}/logs?after_seq=N&limit=1000`：首批省略 after_seq（包含 seq=0），此时增量日志仍是 best-effort。target 数不为 1 时 deploy 只轮询状态，logs 增量读取拒绝。旧 Core 不支持 `--after-cursor`，不能把新版游标当作 seq。所有版本均可用 `logs --download` 获取当前入库快照；新版下载包含 target/seq 标识。

成功态 `success`、`rolled_back`；失败态 `failed`、`rollback_failed`、`cancelled`，`blocked` 也作为不可继续的非成功状态处理。未知状态立即报错，不能误报成功。终态后二次补拉当前可见日志。无论哪个协议，Agent 都可能先发送终态再补日志，所以 follow 结束不等于未来再无日志。新版可从上次 cursor 续读，或用 `logs --download` 读取当前入库快照；过保留期被清理的数据不承诺恢复。

- 0：查询成功、任务排队成功（no-wait）或部署成功。
- 1：API/网络/配置错误或部署失败。
- 2：参数错误。
- 3：等待超时；服务端任务继续运行，不取消。
- 130：用户中断；服务端任务不取消。

人类模式 stdout 输出摘要及日志；JSON 模式 stdout 只输出一个结果 JSON，进度/日志写 stderr。超时、中断、网络断开均不触发回滚或取消，已提交任务的 ID 在等待之前立即写 stderr，可用 show/logs 恢复查看。

每次跟踪 HTTP 请求使用剩余等待预算（最多 30 秒），请求返回后再次检查期限，不把超期返回的终态报为按时成功。HTTPX 的超时按网络阶段执行，不是强制杀线程的墙钟期限；慢速持续响应仍可能延迟命令退出。

## 验收

覆盖 URL 和凭据隔离、文件权限、错误与 401、无重定向、POST 不重试、commit 必填、交互保护、正确请求体、事件游标分页、旧版回退、终态补拉、失败退出、超时和 JSON 输出。使用本地模拟 HTTP 和包安装 smoke test 验证端到端，不对现有项目发 POST。CLI 本身仍独立安装；启用新版可靠游标需要先完成 Core 的 `0027` 数据库迁移和版本升级，不是仅更新 CLI 就能修复旧接口。
