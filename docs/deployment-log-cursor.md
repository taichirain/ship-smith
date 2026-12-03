# 部署日志事件游标

## 修复范围

旧日志接口按 Agent 的 `seq` 读取。这个序号只在单 target 内有意义，不是整个部署的入库顺序：多 target 可产生相同 seq，离线补发的低 seq 也可能晚到。此外，Agent 重传同一 target/seq 时会修订已有日志内容，单纯按原日志主键分页也看不到修订。

新版 Core 增加不可变的日志变更事件流。原日志表仍保存当前版本，旧接口不改返回类型。事件流记录每次新建或实际修订的快照；相同内容的重复请求不产生新事件。

## API

部署 detail 返回 `log_cursor_version: 1` 时支持新协议。没有该字段的 Core 仍按旧接口工作。

```http
GET /api/v1/deployments/123/logs/feed?after_cursor=0&limit=1000
Authorization: Bearer <user-access-token>
```

```json
{
  "items": [
    {
      "id": 42,
      "deployment_id": 123,
      "deployment_target_id": 8,
      "seq": 2,
      "phase": "build",
      "content": "build complete",
      "created_at": "2026-12-03T04:00:00Z",
      "cursor": 17
    }
  ],
  "next_cursor": 17,
  "has_more": false
}
```

- `cursor` 是单次部署内的 Core 变更顺序，不是 Agent seq，不跨部署复用。
- `id` 仍是原日志的 ID。同一 ID 可在多个游标处出现，表示内容或 phase 修订。展示当前日志的客户端应按 ID upsert；审计或流式终端可逐事件显示。
- `created_at` 保留原日志创建时间，不能当成入库顺序；游标才表示变更顺序。
- 从 0 开始，处理完一页后保存 `next_cursor`。`has_more=true` 时继续读取，不要假设少于请求条数才是最后一页。
- 空页仍返回请求游标，不跳到尚未交付的数据位置。不使用本地 max(seq) 或 detail 中的最新游标跳过分页。
- 旧 `GET /deployments/{id}/logs?after_seq=...` 保持原行为，供旧客户端兼容使用；它的 seq 限制没有因此消失。

## 写入与并发

每个日志事务先锁定对应 Deployment 行，再处理 target/log。部署行上的持久计数器递增后，原日志更新和事件插入在同一事务内提交。

这不是简单新增一个自增主键：数据库 sequence 分配顺序不等于事务提交顺序。若事务 A 先取到 17 但晚提交，事务 B 的 18 先被客户端读到，A 的 17 仍可能被跳过。对同一 Deployment 的父行锁让游标分配和提交串行化，回滚不会留下只有计数没有事件的半次写入。

日志事件独立保留内容快照，不依赖原日志或 target 行的生存期；删除 target 不会让已经生成的事件消失。日志清理同时应用事件保留期，Deployment 计数器不清零。游标不是永久审计归档，已过保留期被清理的数据不能凭游标恢复。

## 迁移与上线顺序

本改动包含数据库迁移 `0027`，依赖 `0026`。迁移为现存日志按每部署的原日志 ID 顺序生成快照，并初始化计数器；历史修订版本无法回溯生成。

实际部署前应按项目流程备份数据库，并执行以下顺序：

1. 暂停全部旧 Core 写入进程及可能写部署日志的后台进程；不能让新旧 Core 混跑。
2. 使用新版数据库包执行 Alembic 升级到 `head`。迁移需要扫描已有日志并建立事件快照，耗时和空间与保留日志量相关。
3. 启动新版 Core，再发布新版 Web/CLI。
4. 验证 detail 能力字段和 feed 分页；旧 Agent 的上报协议无需改变。

PostgreSQL 迁移期间的表锁只能保护回填事务，不会阻止锁释放之后旧 Core 再写入。旧 Core 不生成事件，因此“先迁移、让旧 Core 继续跑”不是受支持的过渡方案。数据库降级会丢弃事件流与计数器；客户端保存的旧游标也随之失效，不可继续沿用。

本次开发只修改代码和本地测试环境，不对运行中的 Core 执行上述步骤。

## CLI 与 Web

新 CLI 根据 detail 的能力字段选择事件流，可跟踪多 target 和补传的低 seq。每条事件显示 target、seq 和 cursor，JSON 结果含 `log_cursor`：

```sh
shipsmith --json logs 123 --follow
# 假设结果 log_cursor 为 17，稍后继续读取已入库的新事件
shipsmith logs 123 --after-cursor 17
```

连接旧 Core 时保留原有 best-effort 行为：非单 target 部署只轮询状态，显式 logs 增量读取拒绝；`--after-cursor` 需要新版 Core，不把事件游标误当 seq。

Web Panel 同样优先使用新事件流，按原日志 ID 更新当前内容，并在自动刷新开启时继续读取终态部署的补传日志。暂停或离开页面后不会继续推进该页面的游标。

**游标可靠性和日志何时到齐是两件事。** Agent 仍可能先上报终态、后补传日志。CLI 的 follow 在任务结束并补拉当前事件后退出，不承诺未来不会再有日志；可稍后带最后的 cursor 继续读取，或使用 `logs --download` 获取当时已经入库的当前日志快照。下载不是事件历史归档。

## 本地验证

在仓库根目录使用已安装项目依赖的开发环境运行：

```sh
PYTHONPATH=packages/cli python -m pytest packages/cli/tests -q
PYTHONPATH=apps/api:packages/db:packages/config:packages/agent:packages/cli \
  python -m pytest apps/api/tests -q
```

Web 验证在 `apps/web` 目录运行，不需要连接浏览器或 Core：

```sh
node --test tests/deployment-log-feed.test.cjs
./node_modules/.bin/tsc --noEmit --incremental false
```

默认 API 测试使用内存 SQLite。PostgreSQL 并发与完整 Alembic 迁移用例默认跳过，只有显式设置 `TEST_LOG_FEED_DATABASE_URL` 才执行；不会读取生产 `DATABASE_URL` 作为替代。该 URL 必须指向专用 `shipsmith_log_feed_test` 数据库和随机 loopback 端口，不能使用真实部署数据库。每个用例创建并清理自己的临时 schema。Web 测试为源码级 hook/API 模拟测试，不替代实际浏览器集成验证。
