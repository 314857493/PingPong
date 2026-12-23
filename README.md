# PingPong

PingPong 是本机多 Agent 讨论室。在网页勾选参与者，或在工作会话里说「请 agy、Claude Code 和我一起讨论这个方案」。可以点名提问、独立征求意见，也可以让大家围绕分歧继续交流。每个 Agent 都可以单独接入、替换或移除。

## 快速开始

准备好 Python 3.9 或更高版本。PingPong 使用 Python 标准库，已在 macOS 上验证。只装一个客户端就能从网页提问。让多个 Agent 互相讨论时，先安装想用的客户端并完成登录。

```sh
git clone https://github.com/314857493/PingPong.git
cd PingPong
python3 peer.py agents list
python3 peer.py start
```

启动命令会打印网页地址。默认地址是 [本机讨论室](http://127.0.0.1:43117/)。

## 管理参与者

PingPong 自动发现以下本机命令。发现时只检查启动文件，不启动模型，也不验证登录或额度。网页和 MCP 的 `list_agents` 使用同一份可用名单。

| ID | 客户端 | 检测的命令 |
| --- | --- | --- |
| `agy` | agy | `agy` |
| `codex` | Codex | `codex` |
| `cc` | Claude Code | `claude` |
| `cursor` | Cursor Unified | `cursor-agent` |
| `dsh` | DeepSeek Harness | `dsh` 或 macOS 上 DSH Desktop 附带的启动程序 |

所有 ID 都使用相同的管理命令。以 Codex 为例，在仓库目录执行以下命令可分别停用和恢复自动发现。

```sh
python3 peer.py agents remove codex
python3 peer.py agents add codex
```

停用只影响 PingPong，重启后仍然有效，原有发言保留。手动注册的命令优先于自动发现，同一 ID 可随时换成自己的启动脚本。对上表中的 ID 执行不带命令的 `agents add` 会清除手动覆盖，恢复默认适配器。仅由用户注册的命令需要重新提供启动参数。

## 从客户端发起邀请

让某个客户端主动发起邀请时，在该客户端配置 `local_discussion`。例如，使用 Codex 或 agy 时，在仓库目录运行对应的一行。

```sh
codex mcp add local_discussion -- "$(command -v python3)" "$PWD/peer.py" codex mcp
agy mcp add local_discussion "$(command -v python3)" "$PWD/peer.py" agy mcp
```

新开一个客户端会话即可点名邀请参与者。以后首次发出邀请时，PingPong 会自动启动本机服务。

## 在当前工作中使用

| 你正在用 | 可以直接说 |
| --- | --- |
| agy | 请 Codex 一起看看这个方案，重点讨论回滚策略。 |
| Codex | 请你和 agy 各自评审这个改动，有关键分歧就核验，最后给出能否合并的结论。 |
| 已接入 Claude Code 的会话 | 让 Codex、agy 和 Claude Code 一起讨论，先听 agy 的判断。 |
| 任一端 | 在刚才那场讨论里追问一下，这个判断依赖什么前提？ |
| 任一端 | 停止刚才那一轮。／让它从上次失败的步骤继续。 |

发起方通过 `ask_peer` 提供具体问题、相关背景及可选的项目绝对路径。参与者通过新的本机 CLI 会话作答，沿用自己的登录和模型设置。新会话看不到发起端的对话，请把已有判断和需要核对的材料一起带入。项目讨论中，Codex 使用只读沙箱，agy 启用终端沙箱并关闭斜杠命令展开。

把本轮点名、发言顺序和收尾要求写进 `message`。粘贴旧讨论时可另传 `background`，命令行对应 `--background`。背景随开题保存，发言者可以读到，网页里可展开「讨论背景」查看。调度器只解析 `message`。下面这次只会邀请 DSH 和 Claude Code 各自回答。

```sh
python3 peer.py codex ask --participants dsh,cc,cursor \
  --background '上次由 @Cursor 主持，大家依次发言，最后总结。' \
  '请 @DSH 和 @Claude Code 独立评审重试逻辑，不追问，不总结。'
```

网页通过 SSE（`GET /api/v1/rooms/{room_id}/events`）实时显示每位 Agent 的回复。agy、Codex、Claude Code、Cursor 和 DSH 按客户端返回的文字片段更新。自定义命令可以分段写入并刷新标准输出。

刷新或断线重连后，页面会恢复正在生成的正文。只有完整答复会写入讨论记录、提供给后续发言者或作为 MCP 和命令行的回复返回。停止、超时或失败时，未完成的文字会被丢弃。

每条新回复会在发言人旁显示客户端报告的模型。切换模型不会改动旧记录。MCP 和命令行的回复也会带上可用的 `model` 和 `model_source`。其中 `runtime` 表示本次运行报告的型号。若 agy 没有返回型号，PingPong 会查询其 `/model` 设置，标为「已选」（`selection`）。缺少型号的旧记录和普通文本回复不显示标注。

单独征求一次意见用 `target`。要让当前 Agent 和对方一起聊到有结论，用 `participants` 列出双方 ID，例如 `["codex", "agy"]`。只需提交一次，主持、核验和收尾共用同一个 `turn_id`。没有单独总结的群聊会在 `replies` 中返回实际发言。想提出新问题时复用 `room_id` 可以沿用原组。

`read_room` 默认返回最近 30 条消息和最新轮次信息。可传 `limit` 调整为 1 到 100 条。需要更早的记录时，将返回的 `next_before` 作为下一次调用的 `before`，直到它为 `null`。

快答会直接返回。较长的答复带有轮次编号、当前发言方、排队或运行状态和自提交起的等待时间。客户端用 `wait_for_reply` 继续等待。停止监听后，房间里的发言仍可完成。需要中止发言时用 `stop_turn`，恢复时用 `retry_turn` 和原轮次编号。提交回执丢失时，桥接程序用同一请求编号自动重试一次。若连接仍不可用，返回可用于重发的 `request_id`。

并行评审中有人失败时，网页会显示失败原因和仍在发言的成员。MCP 的 `pending` 回执会在 `detail` 中提示错误，请继续等待同一轮。返回 `failed` 或 `stopped` 时，`replies` 保留本轮已经完成的答复。等待时若收到 `phase: rejected`，检查 `http_status` 和 `detail`。例如轮次不存在时返回 404，重复等待同一编号无法恢复。

在网页里先开题，之后可以在同一间讨论室首次带入项目目录。每一轮都会记住提交时的目录，之后重试也会回到该目录。需要结合刚绑定的项目评审时，在原房间发起新的追问即可。

## 让 Agent 自动交接文件

在已接入的工作会话里可以直接说「用 PingPong 把当前项目的 orders.py 交给 agy 评审，Claude Code 根据评审修改副本，Codex 补回归测试。把成果留在房间里。」发起端用一次 `ask_peer` 提交分工。每一步完成后，下一位自动拿到已交付的文件。原项目不会由 PingPong 自动写回。

下面的命令从项目目录发起同一任务，`--step` 后依次是 Agent ID、交付路径和任务。请将脚本路径换成本机仓库路径。

```sh
python3 /path/to/PingPong/peer.py codex ask --workspace "$PWD" --file orders.py \
  --step agy review.md "检查分页边界，列出复现条件" \
  --step cc orders.py "根据评审修订原文件，交付完整文件" \
  --step codex tests/test_orders.py "读取修订版，补一份回归测试" \
  "修复最后一页多出下一页的问题"
```

对应的 MCP 参数如下。显式 `steps` 可以多次安排同一 Agent，按顺序逐步执行。每步交付一个文件。不要同时传 `first`、`target`、`participants`、顶层 `output` 或 `note: true`。

```json
{
  "message": "修复最后一页多出下一页的问题",
  "workspace": "/path/to/project",
  "files": [{"path":"orders.py"}],
  "steps": [
    {"agent":"agy", "task":"评审分页边界", "output":"review.md"},
    {"agent":"cc", "task":"根据评审修订完整文件", "output":"orders.py"},
    {"agent":"codex", "task":"根据修订版补回归测试", "output":"tests/test_orders.py"}
  ]
}
```

- **带材料讨论**。普通 `ask_peer` 也接受 `files`。项目内文件传 `{"path":"src/app.py"}`，直接附文本用 `{"path":"notes.md","content":"…"}`，引用本房间已有版本用 `{"id":7}`。也可通过 `post_message` 先分享文件。项目文件在提交时读取一次，重复请求沿用原版本。
- **接着用**。在相同 `room_id` 中省略 `files`，会沿用当前文件和后续成果。显式传 `files` 会重新选择输入。`files: []` 清空引用，本轮从空的输入目录开始，后续追问也会沿用空选择，直到有新材料或交付。房间保留项目绑定和历史记录，清空时不会把原项目作为工作目录或在提示中附上项目路径。CLI 支持重复使用 `--file` 和 `--file-id`。
- **并行评审**。传 `participants`、顶层 `output: "review.md"`，并在问题中写「请各自评审，最后总结」。评审者只看到同一份输入，报告分别保存在 `results/<agent>/review.md`。总结者会读到全部报告，再交付 `review.md`。CLI 对应 `--participants agy,cc,codex --output review.md`。
- **取回成果**。`ask_peer` 和 `wait_for_reply` 在回执里返回 `files`。用 `list_room_files` 按发布时间倒序翻页，再用 `read_room_file` 传 `room_id` 和 `file_id` 读取正文。命令行可用 `python3 peer.py codex files --room ROOM_ID` 和 `python3 peer.py codex file --room ROOM_ID --file-id 7`。版本 ID 与文件名旁的版本号是两个字段。
- **停止与恢复**。交付文件校验成功后与发言一同发布。失败、停止或超时的草稿不会转交。通过原 `turn_id` 调用 `retry_turn` 从未完成的步骤继续。普通聊天仍流式显示，要求交付文件的步骤会在完整结果通过校验后显示答复。

文件交接支持 UTF-8 文本和代码。每个文件最多 1 MiB，每次可指定最多 64 个文件、合计 8 MiB。自动继承的成果不占这次提交的额度。项目内文件需要是普通文件，不能经过链接。仅选择愿意发给参与者及其模型服务的材料。

### 在网页上评审文件

在[讨论室](http://127.0.0.1:43117/)点输入框左下角的回形针，或把文件拖进页面。发送前可以预览、编辑或移除附件。写上问题再点「发送」，勾选的 Agent 会拿到这次附上的材料。只想先放入房间时，留空问题并点「分享」，不会唤起模型。发送和分享都会采用待发送附件的最新编辑内容，同一路径一次只能附一个版本。

- 输入框显示将沿用的文件。单独移除临时上传的附件会恢复原先选中的同名版本。「移除全部引用」会同时清空临时附件和被遮住的版本。发送前点「恢复沿用」可重新选中房间当前的文件。
- 重复上传同名同内容的文件时，它仍是可编辑的临时附件。发送时内容没变才复用原版本，改过就发送新内容。等待分享完成时，可以继续编辑下一问或调整其他附件。首次分享成功后，期间新增的文字和附件会跟随刚创建的房间。
- 在桌面上，带文件的房间会并排显示讨论和文件。点右上角「文件」可以切换，手机上也可以从消息附件直接打开。
- 同一条消息收到并交付同名文件时，点 `orders.py` 打开交付稿，点 `orders.py:6` 定位到输入稿第 6 行。也可用 `in/orders.py:1-4`、`out/orders.py:6` 或 `orders.py v2:6` 指定稿件。只能打开这条消息实际收到或交付的版本。
- 点击行号、按住 Shift 再点另一行可以选择范围。点「引用」会把具体版本附在输入框中，并带上选中的行号。
- 用左右箭头切换版本，选择「差异」「原文」「修改后」查看变化。个人报告和总评各自与同一路径的版本对比。点「下一份」可沿本轮交接顺序查看下一位 Agent 的成果，即使多轮复用了同一份原稿。改动特别大时，差异视图按整段展示。
- 「编辑副本」和「保存新版本」会在房间中追加版本，保留其他材料，不会改写项目或打断正在进行的讨论。下载按钮取回当前查看的版本。未发送的附件和未保存的编辑只在当前页面中保留。

网页发起的普通评审以讨论回复返回。需要每位 Agent 依次交付指定文件时，在客户端按上面的 `steps` 示例发起，网页会同步显示进度和成果。

### 适配器如何收发文件

有文件任务时，每次调用在独立临时目录中进行。`manifest.json` 列出任务、交付路径及输入版本，`in/` 是输入副本，`out/` 存放本次成果。自定义命令可直接写入 `out/<output>`，成功退出后由服务收取。临时目录用于分离任务，运行自定义命令时仍应选择可信的程序。

只有指定交付路径时，PingPong 才会保存文件。内置 Agent 通过答复交付时，系统会要求它用两行标记包住完整文件，包括新建的 Markdown 报告。用户照常提问即可。下面是 Agent 交付一份报告的例子。

```text
已核对分页条件。
[[PP:FILE]]
# 评审结论
当返回记录数超过一页时，显示下一页入口。
[[PP:END_FILE]]
```

通过 `agents add` 注册的普通命令仍可把标准输出直接用作新建的 `.md` 或 `.txt` 报告。修改已有同名文件时，写入 `out/` 或使用上面的完整文件标记。纯文字说明不能替换原稿。两个渠道同时提供了文件时，内容必须逐字节相同。明确跳过、受限或交付不完整时暂停该步骤，保留已发布的版本。

新建纯文本报告时保留缩进和行尾空格，只去掉标准输出末尾的一个 LF 或 CRLF。同名文本原样转交时，标准输出必须与原稿完全相同，包括末尾换行。交付内容中单独出现的 `~~~` 会作为正文保留。需要展示交付标记示例时把它放进完整的 Markdown 代码块。

agy 优先用内置文件工具按需读取完整附件。带附件时，PingPong 只在本次调用中为 `in/` 和 `manifest.json` 添加读取规则，禁止命令与文件写入，不额外提供原项目路径。需要跨文件核对时，请把依赖文件一并选中。文件读取不受文本重试的字符限制。

这些规则通过 agy 的 [会话设置](https://antigravity.google/docs/settings/?tab=cli) 传入，不修改全局配置，也不把个人规则放到命令行。已有的允许规则不会阻止附件会话使用上述最小权限。若个人 [权限规则](https://antigravity.google/docs/permissions/?tab=cli) 要求询问或拒绝读取、存在本次限制无法覆盖的其他规则，或配置无法解析，PingPong 沿用个人规则，不额外授权或改发附件正文。普通项目讨论沿用已有权限。旧版 CLI 明确报告不支持 `--settings` 时，沿用原启动参数。

如果 agy 因后台无法弹窗确认而自动拒绝命令或读取文件，且没有返回答复，PingPong 可在单独的空目录中，用本次选中的文件正文再尝试一次。重试共用剩余发言时间，可能产生一次额外的模型调用。正文合计最多 48,000 个字符，截短的文件标有 `partial: true`。无附件、已停止、已超时或明确拒绝授权时不做文本重试。

如果待修改的同名原稿只能提供节选，系统会保留原版并停在当前步骤。这同时适用于普通命令的首次调用和权限受限后的文本重试，无论通过 `out/` 还是回复交付。能直接读取完整文件的自定义适配器可声明 `file_input=True`。只有其他附件被截短时，仍可修改完整的目标文件或单独交付报告。基于节选的交付会带有 `based_on_excerpts: true`，再次转交时，下一位也会看到提示。若同一次调用既有正文又报告工具被拒，讨论中会保留意见并显示提示，要求交付文件的步骤则暂停发布。

网页会显示受限原因、哪些文件只提供了节选，以及每份文件提供的字符数。HTTP 消息与 MCP 回复的可选 `input_notice` 包含输入方式 `mode`（`files` 或 `text`）、被拒的工具 `denied`（没有拒绝时为空字符串）和节选清单 `partial`（`path`、`chars`、`total_chars`）。文件版本 ID 只说明选中了哪一版，不能据此断定模型逐行阅读了全文。

例如，一份报告依据原稿节选生成，下一位完整读到了这份报告并原样转交。新版本继续显示“基于节选”，本次发言无需新增读取受限提示。系统只沿同一房间、同一路径、内容相同且指定了父版本的记录继承这一标记。另行上传或重新撰写的文件按本次输入判断。

跳过发言和后台核验请求不会新增聊天消息。若这些步骤受限，HTTP 轮次的 `input_notices` 会记录参与者 `from`、从 1 开始的步骤 `step`、输入版本 `input_file_ids` 和上述限制。MCP 回执用 `input_notices` 汇集这些限制和多条公开答复的限制。定向核验时，系统只展示被选中且与原发言输入版本相符的节选范围，其他节选只给数量。

## 接入 DeepSeek Harness（DSH）

在本机登录 DSH 后，即可从网页或其他 Agent 邀请它。受邀发言时，PingPong 用原生 `dsh headless` 在讨论绑定的目录中只读运行。`adapters/dsh.yml` 让本次调用使用 DSH 保存的登录状态。

PingPong 会为本次调用加载 `adapters/dsh-stream.yml`，通过 [Agent 事件](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/core/agent/README.md) 读取正文增量，不修改 DSH 的全局配置。如果客户端没有提供增量，网页按已完成的文本块更新。

DSH 的最终事件未提供型号时，PingPong 会按本次会话 ID 读取对应的本地记录，提取最后一条助手回复的模型名。读取压缩记录需要 `zstd` 命令，缺少它仍可正常讨论。

```sh
python3 peer.py codex ask --to dsh --workspace "$PWD" "请评审当前改动。"
```

要从 dsh-tui 或 DSH 桌面端发起邀请，在对应的 `~/.dsh/profiles/dsh-tui/cordis.patch.yml` 或 `~/.dsh/profiles/desktop/cordis.patch.yml` 中加入下面的配置项。空列表 `[]` 可直接替换。将示例中的 Python 和 `peer.py` 路径换成本机绝对路径。

```yaml
- insert:
    - id: mcp-pingpong
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        transport: stdio
        serverName: local_discussion
        command: /usr/bin/python3
        args: ['/path/to/PingPong/peer.py', 'dsh', 'mcp']
```

两个客户端共用 `dsh` 身份。在新会话中可以说「用 PingPong 请 Codex 和 agy 一起评审这个方案」。移动仓库后，更新上述绝对路径。旧版手动注册如果引用了旧目录，可用 `python3 peer.py agents add dsh` 恢复自动发现。

## 接入 Cursor

在项目目录执行 `agent` 或 `cursor-agent` 启动终端会话。适配器面向 `cursor-agent --version` 显示 `[unified]` 的版本。需要从 Cursor 发起邀请时，在 PingPong 仓库目录配置并检查 MCP 连接。

```sh
cursor-agent mcp add --scope user local_discussion -- "$(command -v python3)" "$PWD/peer.py" cursor mcp
cursor-agent mcp doctor local_discussion
```

受邀时，Cursor 在讨论绑定的项目目录中启动独立会话，读取讨论记录并可只读查阅项目。终端会自动发现其他客户端的同名 MCP，显式注册后，诊断结果中的启动命令应以 `peer.py cursor mcp` 结尾。

要从 Cursor 编辑器发起邀请，将下面的 `local_discussion` 合并到 [用户级 MCP 配置](https://cursor.com/docs/context/mcp) `~/.cursor/mcp.json` 的 `mcpServers` 中。将示例里的 Python 和 `peer.py` 路径替换为上面诊断命令显示的绝对路径。

```json
{
  "mcpServers": {
    "local_discussion": {
      "command": "/usr/bin/python3",
      "args": ["/path/to/PingPong/peer.py", "cursor", "mcp"]
    }
  }
}
```

在 Cursor 新会话里说「用 PingPong 请 Codex 和 DSH 一起评审当前方案」，或在其他客户端里说「请 Cursor 看看这个改动」。

## 接入其他 agent

在本文件所在目录运行下面的命令，把示例路径替换为已安装的 agent 命令或适配脚本。这里用 `reviewer` 作为邀请时的 ID，用 `Reviewer` 作为讨论室里的显示名。

```sh
python3 peer.py agents add reviewer --name Reviewer -- /绝对路径/reviewer
python3 peer.py agents list
```

PingPong 在该轮的项目目录运行命令，将带有讨论记录的问题以 UTF-8 写入标准输入，直到 EOF。命令把最终答复写到标准输出，诊断信息写到标准错误，正常完成时退出码为 0。有固定参数的 CLI 可以把参数接在可执行文件后面，包括该客户端的只读或讨论模式参数。脚本路径作为参数时使用绝对路径。

注册立即生效。在 Codex 或 agy 中说「请 Reviewer 看看这个方案」即可。MCP 工具 `list_agents` 返回可邀请的 ID 和名称，`ask_peer` 的 `target` 指定对方。本机 HTTP 接口 `GET /api/v1/agents` 也提供这份名单和每位 Agent 已接入的能力。已有会话若仍加载旧工具，可以直接用命令行邀请。

```sh
python3 peer.py codex ask --to reviewer --workspace "$PWD" "这个方案有什么遗漏？"
```

要从 Reviewer 的工作会话邀请其他 agent，把 `local_discussion` 添加到该客户端的 stdio MCP 设置。启动程序填 `command -v python3` 输出的路径，参数依次填本目录下 `peer.py` 的绝对路径、`reviewer`、`mcp`。支持运行命令的客户端也可以直接调用桥接程序。

```sh
python3 peer.py reviewer ask --to agy "你怎么看这个取舍？"
```

在已有讨论中省略邀请对象，会沿用最近与你讨论的成员。首次加入这间讨论室的 Agent 会邀请房间最近一组成员。群聊中会跳过离线成员，原讨论对象都不可用时需要明确指定新对象。客户端发起全新话题时，省略目标会邀请名单中第一位其他 Agent。

同一 ID 再次执行 `agents add` 会更新注册。执行 `python3 peer.py agents remove reviewer` 可取消注册，以往的发言仍能查看。

### 开发新的适配器

普通标准输入输出命令直接用 `agents add` 即可。要随项目提供自动发现或处理专有协议，可以在 `adapters/` 下增加独立的 Python 模块。例如一个名为 `reviewer-cli` 的纯文本命令可以使用 `adapters/reviewer.py`。

```python
from ._base import PlainCommand


class Reviewer(PlainCommand):
    id = "reviewer"
    name = "Reviewer"
    binary = "reviewer-cli"


adapter = Reviewer()
```

服务启动时加载这些模块。自定义 `prepare(command, prompt, workspace, progress)` 可返回启动参数列表和一个接收输出的对象。纯文本和逐行 JSON 的公共实现见 [cli_output.py](cli_output.py)，模型标注和实时增量的示例见 [agy 适配器](adapters/agy.py)。进程、停止、超时和结果保存由 PingPong 统一管理。

适配器可覆盖同签名的 `prepare_files` 和 `prepare_text`，分别处理带附件的调用和纯文本重试。两者默认调用 `prepare`。若只希望提供本次附件的上下文，设置 `file_workspace_only = True` 可省略交接提示中的原项目路径。

继承 `JsonReply` 的适配器在收到协议成功事件时调用 `finish(answer, model=...)`，明确失败时调用 `fail(error)`。即使只交付磁盘文件也要调用 `finish()`。退出码为 0 且协议确认成功后才会收取结果。收到明确的权限拒绝时调用 `record_denial("read_file")`、`record_denial("command")` 或 `record_denial("tool")`。普通命令可继承 `PlainCommand`，用标准输出交付新报告，诊断信息写到标准错误。

### 声明适配器能力

`GET /api/v1/agents` 和 MCP 的 `list_agents` 在每个 Agent 的 `capabilities` 中给出以下布尔值。能力由实际运行的适配器决定。用脚本覆盖某个 ID 后，返回值随命令一起变化。

| 字段 | 含义 |
| --- | --- |
| `streaming` | 可以分段传递正文。普通命令需主动刷新 stdout。 |
| `model_reporting` | 可以读取模型信息。具体回复仍可能缺少型号。 |
| `images` | 能通过 PingPong 接收图片。目前所有适配器均为 `false`。 |
| `context_reuse` | 能复用上一次 CLI 会话。目前均为 `false`，每次调用都会附上相关讨论记录。 |
| `file_input` | 可按清单直接读 `in/`。为 `false` 时额外将最多 48,000 个字符的输入文本附在提示中，省略部分会标为 `partial`。 |
| `file_output` | 可从 `out/` 收取文件。为 `false` 时由服务从最终答复生成文件。 |

`Adapter` 默认支持流式纯文本。只输出最终结果的适配器可从 `._base` 导入 `Capabilities`，在类中设置 `capabilities = Capabilities(streaming=False)`。能解析模型名时设置 `model_reporting=True`。声明应与 `prepare` 和回复解析器的实现一致。

## 在已经打开的会话里邀请

如果当前会话还没加载 MCP 工具，可以让客户端在正在讨论的项目目录执行下面的命令。把脚本路径换成本机克隆的 `peer.py` 绝对路径。在 agy 里发起时，把身份参数 `codex` 换成 `agy`。

```sh
python3 /path/to/PingPong/peer.py codex ask --workspace "$PWD" "请从维护成本角度评估当前方案。"
```

命令会先打印轮次编号与讨论室链接，再等待答复。后续加上 `--room 房间编号` 就能继续同一话题。旧会话也可以通过 `wait --turn 编号`、`stop --turn 编号`、`retry --turn 编号` 或 `post --room 房间编号 "结论"` 使用这些操作。

## 在网页里讨论

网页新讨论默认勾选所有当前可用的 Agent。输入框左下角设置默认先发言的人。直接点名并要求依次发言时，按点名顺序邀请。点名或提前结束只影响当前消息，下一次提问仍保留原来的勾选和默认顺序。

输入 `@` 可从已勾选的参与者中点名，继续输入名称或 ID 即可筛选。点击候选人，或用 ↑ ↓ 选择后按 Enter 或 Tab 确认。按 Esc 收起列表。可以连续点名多位。

| 消息示例 | 调度方式 |
| --- | --- |
| 大家好！ | 由首位简短回应。 |
| @Codex 你怎么看？ | 只请点名的参与者发言。可用已勾选成员的 ID 或显示名。 |
| 这个方案可能在哪一步失败？ | 依次交流，有具体分歧才定向追问。没有新内容可以跳过，问题解决即可结束。 |
| 请大家各自评审，只给意见，不用总结。 | 每次最多三人并行，互相看不到本轮意见。收齐即结束。 |
| 请讨论回滚方案，聊到有结论。 | 默认由首位主持，能直接给出建议时只总结一次。 |
| 由 Codex 主持，请各自评审，有关键分歧就核验，最后决定能否合并。 | 独立评审结束后，Codex 可请一位参与者补证，再给出结论。 |
| 请各自评审，只质询，不总结。 | 有关键分歧时以核验答复结束，没有则保留各自意见。 |
| 不要追问，最后总结。 | 主持直接依据已有意见给出结论，说明仍未解决的分歧。 |
| 停停停 | 停止当前房间的发言，不再唤起其他人。 |

### 按需主持与分歧核验

多人讨论需要结论或明确要求交叉核验时，由本轮参与者兼任主持。默认主持离线时，其他已发言的成员可以接手。指定的主持或核验者离线时，保留该步骤，恢复后可重试。普通带附件的讨论支持主持。单人邀请、指定 `steps` 的交接和指定 `output` 的文件交付沿用各自的流程。

主持先比较各方的前提和证据。只有分歧会改变建议、且有人能用现有材料查清时，才请一人核验一个问题。例如两人对满 20 条是否显示下一页意见不同，核验者可以对着同一版 `orders.py` 检查边界条件。核验者只收到开题、被引用的本轮发言和指定版本的文件。材料不足时，主持应说明结论成立的条件。

「@Codex 主持」会保留其他参与者，「不要让 Codex 主持」会排除该主持人。多次改派时采用最后一次有效指派。「请各自发言，不要并行」会依次交流，后续发言者能看到前面的答复。「先独立评审，有分歧再依次追问」的初评仍相互隔离。只要求质询且所有人都跳过时，讨论直接结束。

「依次发言，改为并行评审」按最后一次明确改口执行。「追问时不要并行」只限定追问阶段。要求依次发言时，首轮中途只能把问题交给下一位，其他人的提问保留在记录里，不能让后面的成员插队。代码示例中的点名和调度标记不会改变发言顺序。

网页可以直接写「请 @DSH 复核，上轮 @Cursor 发现了问题」，这次只会请 DSH 发言。贴多段记录时，建议在每行前加 `>`，或将「背景：」单独写一行，背景结束后空一行再写本轮要求。自由文本靠措辞识别历史范围，复杂引用可用 `background` 明确分开。

三人各自给意见通常调用 3 次 CLI，需要结论时通常共 4 次。如果主持发起核验再总结，共 6 次，包含一次后台判断。网页用状态行显示主持进度。后台判断不写入聊天，直接给出的结论在完整返回后一次显示。核验答复和后续总结仍可流式显示。

### 调度与恢复

所有房间共用 3 个发言名额。每次分配一个名额后，如果同一房间还有可并行的发言者，这个房间会排到队尾。只有一个房间时仍可同时听取三人的独立意见。同一房间的不同轮次按顺序执行。

第一位发言者开始时，系统会固定本轮可见的历史记录。排队期间完成的前序答复会纳入其中。之后补回的旧答复不会改变本轮上下文，即使分批发言或中途重试，独立评审者看到的历史也一致。总结时还会读到本轮的评审意见。

每次发言从对应的 CLI 启动后独立计时，默认 5 分钟。最后 60 秒内出现新正文或可识别的工具进展时，自动延长一次，最多 7 分钟。agy 会识别工具步骤，Codex、Claude Code、Cursor 和 DSH 会识别各自协议中的读取与检索进展。心跳、重复的工具状态和错误日志不会续时。文本重试和旧版参数重试沿用原有剩余时间，不再续时。排队和其他人的发言不占用这段时间。

收到结构化终态且主进程已经退出后，其他辅助进程持有输出管道不会拖住答复。普通命令仍会读完标准输出。答复完成后最多再等待 0.5 秒补查型号，查不到仍保留答复。停止发言时也会停止内置的型号查询进程。每轮最多定向追问两次，其中主持至多发起一次核验。核验后不能继续派发问题。

在网页发送新消息会暂停本房间尚未完成的发言，保留已有答复。暂停、超时或失败后可以从未完成的部分继续，已完成的发言不会重跑。客户端发起的独立请求仍按房间排队。保存答复时若数据库暂时被占用，调度器会保留答复并重试写入，无需再次调用 Agent。

如果发言准备失败时数据库也被占用，调度器会在锁释放后补记该轮的失败原因，再处理同房间的下一轮。等待期间停止或重试的操作仍然有效。

移除 Agent 不会中断它已经开始的发言。群聊在每位参与者取得发言名额时重新检查名单，跳过已离线的成员，让其余待发言者继续。单独点名或没有其他待发言者可继续时，保留原请求，恢复后可重试。

普通讨论默认每人一次，发言者可以在末行用 `[[PP:END]]` 建议提前结束，用 `[[PP:ASK codex]]` 请本轮另一位参与者澄清，或只返回 `[[PP:PASS]]` 跳过发言。用户明确要求的多方意见、禁止追问或总结等约束优先。

自定义 CLI 可以直接返回正文。支持调度标记的 CLI 可在首答末行附上 `[[PP:INTENT {"decision":true,"independent":true}]]`，补充对收尾与独立评审要求的判断。主持需要核验时，单独返回一行，例如以下请求。

```text
[[PP:VERIFY {"target":"codex","question":"满 20 条时是否还显示下一页？","impact":"若会多出一页，需要暂缓合并。","message_ids":[41,42],"file_ids":[8]}]]
```

`target` 须为本轮另一位参与者，`message_ids` 至少引用一条本轮发言，`file_ids` 只接受本轮可见的版本 ID，无需文件时传空数组。调度标记不进入讨论记录。展示标记示例时用 Markdown 围栏代码块包住，代码块及后面的正文会完整保留。

本机有 Codex、agy 和 Claude Code 时，可以从命令行发起群聊。

```sh
python3 peer.py codex ask --participants agy,cc,codex "这个方案有什么分歧？请讨论后总结。"
```

消息保存在应用目录的 `.local/rooms.sqlite3`。服务仅监听本机回环地址。发言时，相关讨论内容会交给被调用的客户端及其模型服务。

## 本机接口

网页和 MCP 使用 `/api/v1`。请求和响应使用 JSON，事件订阅使用 SSE。默认地址为 `http://127.0.0.1:43117`。

| 方法和路径 | 返回内容 |
| --- | --- |
| `GET /api/v1/health` | 服务标识与接口版本 |
| `GET /api/v1/agents` | 可用的 Agent 及其能力 |
| `GET /api/v1/rooms` | 最近更新的讨论排在前面，`busy` 表示有排队或运行中的发言 |
| `POST /api/v1/rooms` | 传 `title`、`request_id` 和可选的 `workspace`，创建空房间并返回房间信息（201） |
| `POST /api/v1/turns` | 一次请求中新建房间并发送第一句话，返回轮次和 `room_id` |
| `POST /api/v1/rooms/{room_id}/turns` | 向已有房间发言，返回轮次 |
| `GET /api/v1/rooms/{room_id}/files` | 返回版本元数据和 `next_before`，支持 `limit`、`before` |
| `GET /api/v1/rooms/{room_id}/files/{file_id}` | 返回指定版本的元数据与 `content` |
| `GET /api/v1/rooms/{room_id}` | 房间信息和最近的完整轮次 `turns`，按轮次翻页 |
| `GET /api/v1/rooms/{room_id}/messages` | 已写入的消息 `messages`，按单条消息翻页。加 `include_latest=1` 可同时读取 `total_messages` 和 `latest_turn` |
| `GET /api/v1/turns/{turn_id}` | 当前轮次及其发言。可传 `wait=0` 到 `25` 秒等待结束，默认立即返回 |
| `POST /api/v1/turns/{turn_id}/stop` | 停止排队或运行中的轮次，保留已完成的答复 |
| `POST /api/v1/turns/{turn_id}/retry` | 从失败或停止的步骤继续，沿用原轮次编号 |
| `GET /api/v1/events` | 订阅侧栏和 Agent 名单 |
| `GET /api/v1/rooms/{room_id}/events` | 订阅指定房间、侧栏和 Agent 名单 |

### 发言和错误处理

建房和发言共用一套 `request_id`（1 到 100 个字符）。网络中断时沿用原编号和参数重试，接口会返回原房间或轮次。用同一编号更换操作、房间、项目目录、发言内容或邀请方式会返回 409。例如开题和追问即使内容相同，也需要各自的编号。

新发言需传入 `message`，可用 `target` 邀请一位，或用 `participants` 列出参与者，两者互斥。仅记录消息时传 `note: true` 并省略邀请对象。发言已排队或正在进行时返回 202，已结束时返回 200。

v1 的两个发言接口都接受可选字符串 `background`，与 `message` 合计最多 32,000 个字符。非空背景会原样出现在开题消息的 `background` 字段，也参与 `request_id` 的一致性校验。全空白视为省略。仅记录消息以及旧版 `/api` 接口不使用独立背景。

`files` 重新选择本轮使用的文件，`add_files` 将文件追加到当前选择中，两者互斥。保存副本时用 `{"path":"orders.py","content":"…","parent_id":7}` 标注基于同一房间、同一路径的哪个版本编辑。相同路径可发布新版本。追加时若与当前材料或待交付路径存在大小写冲突、文件与目录重名，会返回 `file_conflict`，正在进行的交付可继续。

v1 发言请求的非文件部分最多 256,000 字节，内联正文单独按 UTF-8 字节数计算。房间详情和 SSE 的 `room.input_file_ids` 列出下一轮默认沿用的版本。答复的 `input_file_ids` 记录该 Agent 实际接手的输入版本，空数组表示没有输入文件。`messages[].files` 保留该消息附带或交付的文件元数据。只有按版本读取时才返回文件正文。

例如，向 `POST /api/v1/turns` 发送以下 JSON 可以开题。

```json
{"message": "请各自评审，最后总结。", "participants": ["agy", "codex", "cc"], "request_id": "review-001"}
```

轮次的 `status` 取值为 `queued`、`running`、`done`、`stopped` 或 `failed`。房间的 `participants` 表示续聊时的成员，包含一对一邀请的发起方和接收方。每轮的 `participants` 是提交时的邀请名单，`actors` 是调度顺序，`speakers` 在运行中只包含已取得名额的发言者。

排队和运行中的轮次还会返回 `stage`。其中 `moderate` 表示主持正在梳理意见，`verify` 表示定向核验，`close` 表示最后收尾。主持也可以从 `moderate` 直接给出结论。客户端根据 `status` 判断轮次是否结束。

v1 的 HTTP 错误包含稳定的 `error.code`、可直接显示的 `error.message` 和 `request_id`。例如，使用同一编号提交不同发言会返回下面的内容。

```json
{"error":{"code":"request_conflict","message":"此请求编号已用于另一条发言。"},"request_id":"review-001"}
```

### 翻页与实时更新

两种历史接口均默认返回最新的 30 项，`limit` 可设为 1 到 100。页内按讨论顺序排列。将 `next_before` 用作同一接口下次请求的 `before`，把读到的旧记录放到列表前面。`next_before` 为 `null` 时已到开头。旧轮次重试产生的答复仍跟在原问题下方。

| SSE 事件 | 客户端处理 |
| --- | --- |
| `snapshot` | 首次连接、重连或更新积压时，使用 `room`、`drafts`、`rooms` 和 `agents` 恢复页面。房间包含最近 30 轮和翻页游标。若 `running` 指向更早的轮次，顶层的 `active_turn` 会提供该轮详情，翻页时按轮次 ID 去重。 |
| `turns` | 按 ID 合并 `room.turns` 中发生变化的轮次，保留已加载的其他轮次和游标。同步更新房间信息、侧栏、名单和草稿。 |
| `delta` | 按 `turn` 和 `changes[].actor` 追加 `body`。若 `reset` 为真，替换对应草稿。 |
| `rooms` | 只更新侧栏的房间列表。 |
| `missing` | 当前讨论不存在，关闭订阅并返回首页。 |

原有 `/api/agents`、`/api/rooms`、`/api/rooms/{room_id}`、`/api/turns`、轮次查询和操作、`/api/events?room=...`、`/api/snapshot` 及 `/api/health` 继续可用。旧版房间读取仍返回完整记录，错误字段仍为字符串。

## 代码结构

[rooms.py](rooms.py) 负责组装本机服务。网页与 [MCP 桥接程序](peer.py) 通过同一套 [HTTP 路由](api.py) 访问服务。

- [房间服务](services/room_service.py) 处理参与者、工作目录、幂等提交和查询。
- [网页草稿](web/drafts.js) 按房间保存未发送内容、选中的版本和正在等待回执的请求。[文件评审](web/review.js) 负责展示、引用和编辑。
- [邀请文本处理](invitation_text.py) 区分本轮要求、历史与引用。[邀请解析](invitation.py) 分辨点名、主持和各阶段的要求。[讨论策略](discussion.py) 决定接下来由谁发言。[调度器](services/scheduler.py) 管理发言名额、停止和恢复。
- [提示构造](prompts.py) 按阶段选择发言和证据。[主持协议](moderation.py) 校验调度标记和核验依据。[消息解析](message_text.py) 统一识别 Markdown 代码示例。
- [事件分发](services/event_bus.py) 区分已保存的变更和临时草稿，提供增量更新与重连恢复。
- [房间存储](repositories/room_repository.py) 负责 SQLite 迁移、事务、队列恢复和分页查询。
- [文件交接](handoff.py) 准备临时目录并收取成果。[文件存储](repositories/room_files.py) 在同一个 SQLite 数据库中按内容摘要去重，维护版本和消息引用。
- [注册表](registry.py) 发现和绑定 [适配器](adapters/)。[协议解析](cli_output.py) 区分草稿、权限事件和终态。[执行器](agents.py) 管理进程、超时、取消和回复。

[模块协作与回归指南](docs/architecture.md) 说明一次邀请如何走到交付，以及修改各环节时应验证哪些行为。

## 迁移与测试

macOS 上也可以双击 **启动 PingPong.command** 启动服务。如果移动整个仓库，保留 `.local` 目录，并更新所用客户端 MCP 设置中的路径。讨论记录、停用设置和自定义 Agent 的注册信息保存在本机数据库中。

网页、CLI 和 MCP 会通过 `GET /api/health?include_version=1` 识别服务版本。升级代码后，如果旧服务还在运行，客户端会自动使用旧接口，网页通过长轮询更新完整答复。新版服务启动后即可使用流式输出和新版请求校验。升级前的记录没有保存完整请求参数，重试时会按当时留存的房间、发言和参与者等信息核对。

在仓库目录运行测试。用例会创建临时数据库并使用测试命令模拟 agent 回复。

```sh
python3 -m unittest discover -s tests -v
```

安装了 Node.js 18 或更高版本时，可以另运行 `node --test tests/*.test.cjs` 验证版本对比和附件编辑。运行讨论室本身只需要 Python。

内置适配器使用 [Codex App Server](https://developers.openai.com/codex/app-server/) 的只读临时会话和 [agy 无头模式](https://antigravity.google/docs/cli/headless/)。

## 许可证

PingPong 的原创代码采用 [MIT 许可证](LICENSE)。

第三方图标及商标归各自权利人所有，项目的 MIT 许可证不额外授予使用这些标识的权利。图标来源、品牌使用规范及相关许可见[第三方图标与商标声明](THIRD_PARTY_NOTICES.md)。
