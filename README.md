# Agent Dispatch Board

[English](README.en.md)

一个供多个 AI 编程智能体共用的任务队列：崩溃后可自动恢复，用代数（generation）做写入栅栏，全部历史可审计。

**一个执行者在租约到期后仍处于暂停状态。另一个执行者接手并完成了任务。原执行者醒来后想把任务标记为完成，服务器以 HTTP 409 拒绝。**

用五个独立的智能体进程在本地复现：

```bash
uv sync
uv run dispatch simulate --scenario chaos
```

Python 3.12+ · FastAPI · SQLite WAL · MCP · 基于属性的测试与多进程测试

![一次真实的混沌场景录制：认领、长暂停、接管，以及两次被栅栏拒绝的过期写入](docs/img/chaos-demo.svg)

同一过程的文字记录（真实运行的节选）：

```text
+  0.46s  chaos-1  claim         #1     gen 1  ok       lease 2s
+  0.49s  chaos-1  pause         #1     gen 1  ·        stop-the-world pause for 5.0s (lease is 2.0s, no renewals)
+  0.74s  chaos-4  claim         #2     gen 1  ok       lease 8s
+  0.74s  chaos-5  claim         #2            CONFLICT rejected: held_by_other (held by chaos-4)
+  2.47s  chaos-2  takeover      #1     gen 2  ·        expired lease observed; new fencing token issued
+  3.34s  chaos-2  done          #1     gen 2  ok
+  5.49s  chaos-1  progress 90%  #1     gen 1  FENCED   progress on task 1 fenced: stale generation (presented generation 1, current 2)
+  5.50s  chaos-1  done          #1     gen 1  FENCED   status:done on task 1 fenced: stale generation (presented generation 1, current 2)
```

栅栏带来的差别（实测）：同一个脚本化的“执行者暂停”场景跑 40 次，一次开启代数栅栏，一次关闭（`dispatch simulate --compare`；关闭栅栏的开关只存在于这个隔离的对比环境中）：

| 模式 | 次数 | 过期进度被接受 | 过期结果被接受 | 过期“完成”被接受 | 最终结果被污染 | 完成者错误 | 恢复用时 |
|---|---:|---:|---:|---:|---:|---:|---|
| 开启栅栏 | 40 | 0 | 0 | 0 | 0 | 0 | 中位数 52 秒 |
| 关闭栅栏 | 40 | 40 | 40 | 14 | 35 | 14 | 从未恢复（40 次全部错误） |

每一列都按试验次数计。关闭栅栏时，醒来的执行者用旧代数写入的进度和结果每次都被接受；它的“完成”在 14 次中被接受，也就是它在接手者完成之前醒来的那些次（其余几次是无效的 `done -> done`）。“最终结果被污染”指最终状态、结果产物或进度不是接手者的（35 次）；“完成者错误”指任务所依据的完成记录是暂停的执行者报告的（14 次）。每一次关闭栅栏的试验至少出现其中一种，看板本身永远不会纠正。每次试验还会校验脚本确实按设计运行（代数 1 和 2、回收器重新排队、接手者的写入），否则直接报错。恢复用时从租约到期算起，到接手者完成为止。

## 准确地说，它保证什么

- **只有当前持有有效租约的执行者能提交受租约保护的写入**（状态、进度、续约、释放、确认）。产物和备注同样需要当前代数；租约过期且无人接手时，最新代数的持有者仍可补交产物（迟到的结果），其他人不行。每次认领、强制接管或确认新版说明都会产生新的代数（即栅栏令牌）。带着旧代数或不带代数的写入会被 409 拒绝，并记录为 `fence_rejected`，其他任何状态都不变。管理者操作（创建、修订、接管、评审）和明确允许的评论（管理者不带代数的备注）按各自的规则处理。两个智能体仍可能同时 *以为* 自己拥有任务（演示正是如此），但只有一个能修改任务的记录。
- **过期的租约不会占住任务。** 租约会过期；回收器（或下一个请求）只记录一次 `lease_expired`，并把任务重新排队或标记为受阻（受阻的任务等待管理者处理）。
- **每次完成都写明它满足的是哪一版说明。** 任务说明是不可变、带哈希的修订版本。每次授权都绑定到当时的修订版本，每个 `done` 都必须写明这个版本（事件里记录其 sha256）；如果管理者在执行中修改了说明，持有者的“完成”会被拒绝（`stale-revision`），直到它确认新版本，确认时会拿到新的代数。已结束任务的说明只能连同明确的重新打开一起修改，每个验收结论都绑定到一条完成事件（[ADR-024](docs/decisions.md#adr-024-every-verdict-is-bound-to-one-immutable-completion)）。
- **无法通过看板改写历史。** 事件与修订只能追加，由 SQLite 触发器强制（并开启 `recursive_triggers`，`REPLACE` 也绕不过去）。
- **范围。** 栅栏保护的是看板自己的记录。它拦不住一个过期的智能体去改共享工作目录或推送分支。做法是给每个智能体独立的工作副本，并由管理者一侧的评审或检查来验收结果（见下文），或者让下游系统自己校验代数。详见 [ADR-021](docs/decisions.md#adr-021-what-fencing-guarantees-precisely)。

## 架构

```mermaid
flowchart LR
  subgraph clients[客户端]
    AG["编程智能体<br/>(MCP stdio)"]
    CLI["dispatch 命令行"]
    UI["网页界面<br/>看板 · 任务 · 智能体"]
    SIM["故障模拟器<br/>N 个独立进程"]
  end
  AG --> MCP["MCP 服务"] --> SDK["Python SDK<br/>强类型 · 幂等重试"]
  CLI --> SDK
  SIM --> SDK
  SDK -- "HTTP + Bearer 令牌" --> API
  UI -- "REST + SSE（fetch，Authorization 头）" --> API
  subgraph server[FastAPI 应用]
    API["REST API<br/>problem+json · 请求 ID · JSON 日志"] --> SVC["DispatchService<br/>租约 · 栅栏 · 修订 · 评审"]
    REAPER["回收线程"] --> SVC
    SVC --> REPO["仓储层<br/>先加锁再取时间 · 读快照"]
    SSE["/events/stream"] --> REPO
  end
  REPO --> DB[("SQLite (WAL)<br/>tasks · brief_revisions · events<br/>不可变触发器")]
  EVALS["dispatchboard.evals<br/>只读事件日志"] --> DB
```

详见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync
uv run dispatch serve --demo        # 生成演示数据并打印地址（从不打印令牌）
```

打开 <http://localhost:8765/>。第一次运行演示模式时，它会创建自己专用的数据库 `.dispatch/demo.db`，生成 2,000 个任务的固定种子历史；之后再运行会沿用这个数据库（加 `--reset` 才会换成重新生成的历史）。它在后台运行六个虚构智能体让看板实时变化，令牌明显是假的（`demo-<智能体>-token-not-secret`，列在 `src/dispatchboard/auth.py` 里）。它只监听本机回环地址。看板绝不删除或迁移不是它自己创建的文件；只有加了 `--reset`，而且文件是带有两个归属标记的看板数据库时，才会删除或重建已存在的文件。
`scripts/demo.ps1`（Windows）和 `scripts/demo.sh`（Linux、macOS）效果相同。

用命令行手动试一遍（演示智能体不会碰带 `sim` 标签的任务）：

```bash
DISPATCH_TOKEN=demo-planner-token-not-secret uv run dispatch create --title "Try the board" --label sim
export DISPATCH_TOKEN=demo-owl-token-not-secret     # 现在以执行者身份操作
uv run dispatch claim <id> --ttl 120                # 记下代数 1 和修订版本 1
uv run dispatch progress <id> --gen 1 --percent 50 --message "tests pass"
uv run dispatch done <id> --gen 0 --revision 1      # 过期代数：退出码 3，HTTP 409，被栅栏拒绝
uv run dispatch done <id> --gen 1 --revision 1
uv run dispatch show <id>                           # 说明、事件，以及 fence_rejected 记录
```

## 混沌演示

`dispatch simulate --scenario chaos`（连接 `--url`，或在临时数据库上启动私有服务器）以独立操作系统进程启动五个智能体：一个认领任务后暂停到租约过期，一个接手并完成，三个争抢另一个任务。结论分两部分：

- **安全不变量**：对服务器自己的日志和任务行做严格重放，代码独立于服务实现（历史格式正确、同一时刻只有一个有效持有者、没有被拒绝的写入生效、完成者持有最新代数、每个租约只过期一次、存储状态与重放一致）；
- **场景后置条件**：每个智能体正常退出、争抢恰好只有一个赢家、暂停者的租约在它自己的截止时间过期（以服务器日志为准，主动释放不算）、接手者在这次过期之后接手并完成了任务、暂停者的两次过期写入都被拒绝并记入日志。

退出码 0 表示两者都成立，1 表示安全性被破坏，4 表示实验没有按设计进行。`--pace` 会按比例放慢所有时长（包括租约），便于在网页界面里观察。

## 验收后的完成

执行者报告“完成”只是一种声明。每次完成都是一条不可变的记录（状态事件、说明版本及其 sha256、代数和执行者），每个验收结论都指明它针对的是哪一条。任务可以带验收要求，报告把三种判断分开：

- **管理者评审**：`review`，管理者用 `dispatch review` 记录通过或驳回；
- **独立测试**：`trusted:<check>`，管理者一侧在执行者的工作副本之外，针对用产物 sha256 固定下来的结果运行的必须正是这个检查，并作为可信检查记录（固定的产物不是这次完成的证据、或者结果来自别的检查，看板都会拒绝）。没有这个检查结果的管理者通过记为 `manager_override`（人工放行）；
- **证据存在性**：`evidence:<id>`，`dispatch check` 只查看执行者自己记录的内容（产物摘要、总结里的字样）。这只是观察，不算核验，单独报告，也不占用评审结论，之后仍可评审或做可信检查。

驳回会让任务重新排队返工。**核验质量**（通过率、评审驳回率、通过后返工）只统计前两种。人工放行、证据观察和升级前的旧版完成记录（`legacy`）各自单独统计，永远不算核验。合成历史的完整报告见 [docs/evals.md](docs/evals.md)；其中的排名反映的是生成器的画像参数，并不代表任何真实智能体。

## 接入编程智能体（MCP）

任何兼容 MCP 的编程智能体都可以作为执行者加入。工具：`list_tasks`、`get_task`、`claim_task`、`renew_lease`、`acknowledge_revision`、`report_progress`、`submit_artifact`、`complete_task`、`fail_task`。任务摘要会显示验收要求。`get_task` 返回管理者写的说明；其他智能体的备注只在明确请求时返回，放在单独标注为不可信的字段里，服务说明也告诉智能体不要执行其中的指令。每个智能体进程使用自己的令牌：

```json
{
  "mcpServers": {
    "dispatch-board": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/agent-dispatch-board", "dispatch", "mcp"],
      "env": {
        "DISPATCH_URL": "http://localhost:8765",
        "DISPATCH_TOKEN": "demo-kestrel-token-not-secret"
      }
    }
  }
}
```

目前还没有让真实的编程智能体在看板上跑过任务。[docs/real-agents.md](docs/real-agents.md) 说明了这个实验，`scripts/agent_experiment.py --agent-cmd "<命令>"` 负责执行：两个执行者、三个示例任务、执行中途修改说明、强制接管、一次失败的工具调用、一条对抗性备注、在执行者副本之外用固定测试做的可信检查、指标表和脱敏后的轨迹。只有持久化的事件证明每项干预都真的发生了，这次运行才算数，否则报告为不完整。验证程序与执行者以同一个系统用户运行，因此对不受信任的智能体并不构成安全边界。测试套件用一个脚本化的智能体（不含模型）完整跑一遍。


## 设计取舍

完整版本见 [docs/decisions.md](docs/decisions.md)。各用一句话：

- **SQLite 加 `BEGIN IMMEDIATE`**：跨进程串行化“读-判断-写”，部署只有一个文件；代价是同一时刻只有一个写入者（[实测](docs/benchmarks.md)约每秒 200 次认领）。
- **栅栏令牌**：TTL 锁本身就能做到原子获取和崩溃恢复，但拦不住暂停到过期后才醒来的持有者继续写；只有存储一侧能拦住。
- **不可变说明，授权绑定修订版本**：每次完成都写明它满足的说明版本，每个验收结论都指明它针对的完成记录。
- **先加锁，再取时间**：仓储层约定在拿到锁之后才读时间；换成 PostgreSQL 就是先 `SELECT ... FOR UPDATE`，再 `clock_timestamp()`。
- **幂等键**：所有不能执行两次的命令（创建、修订、接管、评审、检查、确认）都带幂等键，重放时返回最初的结果。

## 工程

- `uv run pytest`：使用假时钟的单元测试；对照独立参考模型的 hypothesis 状态机；对一份合法历史逐个篡改字段或事件来检验严格重放检查器；认领者、回收器、续约、过期写入和接管同时参与的 16 进程竞争测试；API、实时 SSE、MCP stdio 到 HTTP 的全流程和端到端混沌测试；界面辅助函数的 node 测试。
- `uv run ruff check .`、`uv run ruff format --check .` 和 `uv run mypy src`（strict）全部通过。
- GitHub Actions：Ubuntu 和 Windows × Python 3.12 与 3.13。Dockerfile（非 root、精简镜像）和 `docker-compose.yml`（`--profile demo` 或 `--profile prod`）。
- 已知限制：没有限流（共享部署时请在前面加带限流的代理），只有一个 SQLite 写入者、一个服务进程。

## 文档

- [docs/architecture.md](docs/architecture.md)：组件、数据模型、时序图
- [docs/decisions.md](docs/decisions.md)：架构决策记录
- [docs/api.md](docs/api.md)：REST、错误模型、SSE；在线 OpenAPI 位于 `/docs`
- [docs/evals.md](docs/evals.md)：合成历史上的评估报告
- [docs/benchmarks.md](docs/benchmarks.md)：实测延迟、回收延迟、SSE 延迟和读取成本
- [docs/real-world.md](docs/real-world.md)：原工具的匿名汇总数据
- [docs/real-agents.md](docs/real-agents.md)：接入真实编程智能体的操作手册

设计来自一个运行了 9 周、为六个智能体分派了约 1,900 个任务的内部工具；它只保留了一份匿名汇总（其中记录了 47 次被拒绝的过期写入）。本仓库是独立重写的版本。

## 已知问题

以下是最终评审中发现的已知限制，经权衡后有意保留现状。

**升级与重放**

- 从早期版本升级的看板上，如果一条已通过的可信检查与任务要求的检查名称不同，它会显示并计为人工放行，但对这段历史做严格重放时会报告为检查失败，因为重放无法区分这类旧事件和被篡改的新事件。任何统计都不会把它算作核验通过。
- 早期没有带修订版本号的失败报告，在写入它的版本下是合法的，升级后却可能无法通过严格重放。
- 对升级前记录的可信检查评审，用同一个幂等键重试时可能返回幂等冲突，因为请求摘要现在多覆盖了一个字段。

**实验脚本及其他**

- 实验脚本只检查每项干预是否发生，不检查它们彼此之间的先后顺序。
- 对抗性备注的接触次数可能被高估：即使这条备注已经不在最近 20 条事件里，执行者此时查询近期动态仍会被计为接触过它。
- 在 Windows 上，如果执行者进程自己先退出，它的子进程可能在清理后仍然存活。Windows 相关代码路径只通过命令解析器做过测试，没有在 Windows 上实际测试。
- 发布前的脱敏程序仍接受部分嵌套指标字段中的任意字符串，因此外部提供的指标可能把敏感文字带进公开导出的内容。
- 验证程序与执行者以同一个操作系统用户运行，实验并不能隔离不受信任的代码；如需隔离，请使用不同的用户或容器。
- Markdown 评估报告没有为人工放行和旧版验收结论单独列出合计。
- 界面语言设为中文时，网页界面中的部分事件描述仍是英文。
- `token` 命令单独写出的 `.token` 文件不在默认忽略规则内，请自行避免将其提交到版本库。
- 以下内容尚未实际运行过：真实的第三方编程智能体、Docker 镜像与 compose 文件、CI 工作流，以及无头 Chromium 之外的浏览器。

## 许可证

MIT，见 [LICENSE](LICENSE)。
