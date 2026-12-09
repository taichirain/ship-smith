# ShipSmith CLI

轻量的用户端 CLI，调用现有 Core API，不需要 Docker、SSH 或服务端数据库依赖。Python >=3.10，唯一运行依赖为 httpx。它不替代目标服务器上的 shipsmith-agent。

## 安装

在仓库根目录执行：

```sh
pipx install ./packages/cli
# 或使用独立虚拟环境，不污染系统 Python
python3 -m venv ~/.local/share/shipsmith-cli-venv
~/.local/share/shipsmith-cli-venv/bin/pip install ./packages/cli
~/.local/share/shipsmith-cli-venv/bin/shipsmith --help
```

开发安装与测试：

```sh
python3 -m venv /tmp/shipsmith-cli-dev
/tmp/shipsmith-cli-dev/bin/pip install -e './packages/cli[test]'
/tmp/shipsmith-cli-dev/bin/python -m pytest packages/cli/tests -q
```

## 登录与部署

```sh
# 指向 Core，不是 Web Panel 页面；密码在终端隐藏输入
shipsmith login --url http://127.0.0.1:18180 --username admin
shipsmith projects
shipsmith status 7

# 替换为你实际要发布的 commit。不会自动 commit/push 或读取当前目录。
shipsmith deploy 7 --commit d811401
# 仅本次部署 API，不修改项目配置；部分部署跳过数据库迁移
shipsmith deploy 7 --commit d811401 --services api
shipsmith deploy 7 --commit d811401 --services api,web
# 默认显示目标并确认，提交后跟踪日志和结果；不覆盖服务器上的项目配置。

shipsmith deployments 7 --limit 20
shipsmith show 123
shipsmith logs 123 --follow
# 新版 Core：从上次结果中的 log_cursor 继续读补传/修订事件
shipsmith logs 123 --after-cursor 17
# 将当前入库的全部日志快照写入文件（所有 target 均可）
shipsmith logs 123 --download > deployment-123.log

# 只排队，不等待；0 退出码此时仅表示 Core 接受任务
shipsmith deploy 7 --commit d811401 --yes --no-wait
shipsmith logout
```

部署前仍需按应用发布规程核对备份、迁移和任务交接。CLI 不增加发布审批、不验证 GitHub 是否已推送，也不自行备份；它只触发项目在 Core 中已有的发布流程。完整 Git SHA 更适合严格固定版本；短 SHA 的解析和仓库可用性由 Agent 处理。

## CI 与 JSON

全局选项 `--url`、`--config`、`--json` 放在子命令之前（login 也支持子命令后的 `--url`）：

```sh
# 由 CI Secret 注入变量；不要在脚本中硬编码 token。
export SHIPSMITH_URL=https://deploy.example.com
# SHIPSMITH_TOKEN 应通过 CI Secret 配置为现有用户 access_token
shipsmith --json deploy 7 --commit "$RELEASE_COMMIT" --yes --timeout 5400
shipsmith --json show 123

# CI 也可以通过管道登录；密码不放在参数或历史记录里
printf '%s\n' "$SHIPSMITH_PASSWORD" | shipsmith login \
  --url https://deploy.example.com --username admin --password-stdin
```

JSON 模式 stdout 输出单个结果对象或列表，进度和增量日志写 stderr。参数解析错误由 argparse 写 stderr，退出 2；不保证此类错误为 JSON。日志快照 JSON 为 `{deployment_id, log_snapshot}`。日志命令的参数是**部署 ID**，不是项目 ID；它不拉取应用运行时日志。

`--timeout` 是本机跟踪等待预算，不修改服务端构建超时；`--poll-interval` 默认 2 秒。每次跟踪请求以剩余预算设置网络阶段超时，返回后再检查期限；它不是强制终止网络线程的墙钟期限，慢速持续响应可能延迟退出。退出码：0 成功（或 no-wait 排队成功），1 API/配置/部署失败，2 参数错误，3 等待超时，130 用户中断。超时、中断和连接丢失都不会取消任务或自动回滚。提交时 stderr 会立即打印部署 ID；用 show/logs 继续查看。POST 网络错误可能表示请求已经成功，不要直接重跑部署，先检查 deployments 历史。

## 凭据与限制

- 默认配置 `$XDG_CONFIG_HOME/shipsmith/cli.json`，未设置 XDG 时为 `~/.config/shipsmith/cli.json`。目录首次创建为 0700，文件 0600，原子保存。只保存 URL 和 access_token，不保存密码。
- URL：`--url` > `SHIPSMITH_URL` > 已保存 URL。token：`SHIPSMITH_TOKEN` > 与当前 URL 完全匹配的已保存 token。环境变量 token 不保存；若配置了环境 token，logout 后仍会继续使用它，需自行 unset。
- 权限正确但内容损坏的旧配置可用 `login --url URL` 替换；权限过宽或符号链接仍需先人工修正或用全局 `--config` 选择新路径。显式 URL 与环境 token 都已提供时，不依赖本地配置内容。
- 管理员用户 token 与 Agent token 不同，不能互换。Core 目前没有 refresh/logout API：过期后重新 login；logout 只删除本地配置，不使已签发 token 失效。
- 远程只允许 HTTPS，HTTP 只允许 loopback。验证 TLS，不跟随 HTTP 重定向，不读取服务端密钥，不输出完整项目配置或原始 HTTP 错误体。
- 新版 Core（detail 含 `log_cursor_version: 1`）使用按部署分配的入库事件游标，支持多 target、低 seq 补传和同日志修订。输出带 target/seq/cursor，JSON 结果含 `log_cursor`；用 `logs ID --after-cursor N` 续读。启用它需要 Core 完成 `0027` 迁移并升级，不能只更新 CLI。
- 连接旧 Core 时保留 best-effort seq 行为：logs 增量读取要求恰好一个 target；其他任务可用 `--download`，deploy 则只轮询状态。旧 Core 不接受事件游标，`--after-cursor` 会明确报错。
- **任务终态不保证日志已经传完**。新版游标解决已入库变更漏读，不改变 Agent 先报终态再补传的时序。follow 退出后可稍后从 cursor 续读，或 `--download` 获取当前入库快照；新版下载含 target/seq 标识。已经超过服务端保留期的数据不能凭游标恢复。
- 首版不提供项目编辑、启停、回滚、多 profile 或长效 API token。不会为绕过认证而修改账号、伪造 JWT。

架构详见 [CLI 架构](../../docs/cli-architecture.md)，Core 协议与升级顺序见 [部署日志游标](../../docs/deployment-log-cursor.md)。
