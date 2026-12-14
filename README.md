# PingPong

PingPong 是本机多 Agent 讨论室。在网页勾选参与者，或在工作会话里说「请 agy、Claude Code 和我一起讨论这个方案」。可以点名提问、独立征求意见，也可以让大家围绕分歧继续交流。内置 agy 和 Codex，其他本机 CLI 可以自行注册。

## 快速开始

准备好 Python 3.9 或更高版本。PingPong 使用 Python 标准库，已在 macOS 上验证。要让 agy 和 Codex 互相回复，先在本机安装这两个 CLI，并分别完成登录。

```sh
git clone https://github.com/314857493/PingPong.git
cd PingPong
python3 peer.py start
```

启动命令会打印网页地址。默认地址是 [本机讨论室](http://127.0.0.1:43117/)。

在同一个仓库目录运行以下命令，将名为 `local_discussion` 的 stdio MCP 服务分别注册到两个客户端。

```sh
codex mcp add local_discussion -- "$(command -v python3)" "$PWD/peer.py" codex mcp
agy mcp add local_discussion "$(command -v python3)" "$PWD/peer.py" agy mcp
```

新开一个客户端会话即可点名邀请参与者。以后首次发出邀请时，PingPong 会自动启动本机服务。

## 在当前工作中使用

| 你正在用 | 可以直接说 |
| --- | --- |
| agy | 请 Codex 一起看看这个方案，重点讨论回滚策略。 |
| Codex | 请 agy 看一下当前项目，对这个改动给个第二意见。 |
| 已接入 Claude Code 的会话 | 让 Codex、agy 和 Claude Code 一起讨论，先听 agy 的判断。 |
| 任一端 | 在刚才那场讨论里追问一下，这个判断依赖什么前提？ |
| 任一端 | 停止刚才那一轮。／让它从上次失败的步骤继续。 |

发起方通过 `ask_peer` 提供具体问题、相关背景及可选的项目绝对路径。每位参与者都能看到房间里的共享记录，通过新的本机 CLI 会话作答，沿用自己的登录和模型设置。项目讨论中，Codex 使用只读沙箱，agy 使用 plan 模式和终端沙箱。

单独邀请用 `target`，群聊用 `participants` 列出参与者的 ID，包括也要发言的发起方。追问时复用 `room_id` 可以沿用原组。需要汇总时，在问题里加上「最后请总结」。没有单独总结的群聊会在 `replies` 中返回实际发言，用 `read_room` 可查阅讨论记录。

快答会直接返回。较长的答复带有轮次编号、当前发言方、排队或运行状态和自提交起的等待时间。客户端用 `wait_for_reply` 继续等待。停止监听后，房间里的发言仍可完成。需要中止发言时用 `stop_turn`，恢复时用 `retry_turn` 和原轮次编号。提交回执丢失时，桥接程序用同一请求编号自动重试一次。若连接仍不可用，返回可用于重发的 `request_id`。

在网页里先开题，之后可以在同一间讨论室首次带入项目目录。每一轮都会记住提交时的目录，之后重试也会回到该目录。需要结合刚绑定的项目评审时，在原房间发起新的追问即可。

## 接入 DeepSeek Harness（DSH）

在本机登录 DSH 后，在 PingPong 仓库目录运行下列命令。受邀发言时，PingPong 用原生 `dsh headless` 在讨论绑定的目录中只读运行。`adapters/dsh.yml` 让本次调用使用 DSH 保存的登录状态。

```sh
python3 peer.py agents add dsh --name DSH -- dsh headless --patch "$PWD/adapters/dsh.yml" --permission-mode read-only --approval-policy never -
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

两个客户端共用 `dsh` 身份。在新会话中可以说「用 PingPong 请 Codex 和 agy 一起评审这个方案」。移动仓库后，重新注册 DSH 并更新上述绝对路径。

## 接入 Cursor

在项目目录执行 `agent` 或 `cursor-agent` 启动终端会话。以下命令适用于 `cursor-agent --version` 显示 `[unified]` 的版本。登录后，在 PingPong 仓库目录注册 Cursor 并检查 MCP 连接。

```sh
python3 peer.py agents add cursor --name Cursor -- cursor-agent --no-subagents --no-memory --tools Read,Grep,Glob --deny MCPTool --disable-web-search -p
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

注册立即生效。在 Codex 或 agy 中说「请 Reviewer 看看这个方案」即可。MCP 工具 `list_agents` 返回可邀请的 ID 和名称，`ask_peer` 的 `target` 指定对方。本机 HTTP 接口 `GET /api/agents` 也提供这份名单。已有会话若仍加载旧工具，可以直接用命令行邀请。

```sh
python3 peer.py codex ask --to reviewer --workspace "$PWD" "这个方案有什么遗漏？"
```

要从 Reviewer 的工作会话邀请其他 agent，把 `local_discussion` 添加到该客户端的 stdio MCP 设置。启动程序填 `command -v python3` 输出的路径，参数依次填本目录下 `peer.py` 的绝对路径、`reviewer`、`mcp`。支持运行命令的客户端也可以直接调用桥接程序。

```sh
python3 peer.py reviewer ask --to agy "你怎么看这个取舍？"
```

单独邀请时，省略目标会沿用最近的讨论对象。三位及以上的群聊会沿用整组参与者。全新话题中，agy 和 Codex 默认互邀，新接入的 agent 默认邀请 Codex。同一 ID 再次执行 `agents add` 会更新注册。执行 `python3 peer.py agents remove reviewer` 可取消注册，以往的发言仍能查看。

## 在已经打开的会话里邀请

如果当前会话还没加载 MCP 工具，可以让客户端在正在讨论的项目目录执行下面的命令。把脚本路径换成本机克隆的 `peer.py` 绝对路径。在 agy 里发起时，把身份参数 `codex` 换成 `agy`。

```sh
python3 /path/to/PingPong/peer.py codex ask --workspace "$PWD" "请从维护成本角度评估当前方案。"
```

命令会先打印轮次编号与讨论室链接，再等待答复。后续加上 `--room 房间编号` 就能继续同一话题。旧会话也可以通过 `wait --turn 编号`、`stop --turn 编号`、`retry --turn 编号` 或 `post --room 房间编号 "结论"` 使用这些操作。

## 在网页里讨论

新讨论默认勾选所有已注册的 Agent。输入框左下角可以指定谁先发言。点名或提前结束只影响当前消息，下一次提问仍保留原来的勾选。

| 消息示例 | 调度方式 |
| --- | --- |
| 大家好！ | 由首位简短回应。 |
| @Codex 你怎么看？ | 只请点名的参与者发言。可用已勾选成员的 ID 或显示名。 |
| 这个方案可能在哪一步失败？ | 依次交流，有具体分歧才定向追问。没有新内容可以跳过，问题解决即可结束。 |
| 请大家各自给一个建议。 | 每次最多三人并行，各自看同一个问题，不看本轮其他人的回答。 |
| 请讨论回滚方案，最后总结。 | 交流后由首位结合大家的意见总结一次。 |
| 停停停 | 停止当前房间的发言，不再唤起其他人。 |

在网页发送新消息会暂停本房间尚未完成的发言，保留已有答复。每次讨论最多定向追问两次，整轮共用五分钟。暂停、超时或失败后可以从未完成的部分继续。客户端发起的独立请求仍按房间排队。

调度不额外调用主持模型。普通讨论默认每人一次，发言者可以在末行用 `[[PP:END]]` 提前结束，用 `[[PP:ASK codex]]` 请本轮另一位参与者澄清，或只返回 `[[PP:PASS]]` 跳过发言。这些标记不进入讨论记录。返回纯文本的自定义 CLI 也可参与。

已将 Claude Code 注册为 `cc` 时，可以从命令行发起群聊。

```sh
python3 peer.py codex ask --participants agy,cc,codex "这个方案有什么分歧？请讨论后总结。"
```

消息保存在应用目录的 `.local/rooms.sqlite3`。服务仅监听本机回环地址。发言时，相关讨论内容会交给被调用的客户端及其模型服务。

## 迁移与测试

macOS 上也可以双击 **启动 PingPong.command** 启动服务。如果移动整个仓库，保留 `.local` 目录，并在新位置重新运行「快速开始」中的两条 MCP 注册命令。讨论记录和自定义 agent 的注册信息保存在本机数据库中。

在仓库目录运行测试。用例会创建临时数据库并使用测试命令模拟 agent 回复。

```sh
python3 -m unittest discover -s tests -v
```

内置适配器使用各客户端的非交互接口。[Codex 非交互模式](https://developers.openai.com/codex/noninteractive) · [agy 无头模式](https://antigravity.google/docs/cli/headless/)

## 许可证

PingPong 使用 [MIT 许可证](LICENSE)。

参与者图标用于标识相应产品，品牌标识归各权利人所有。Antigravity 使用 Google 发布的全彩图标，Codex 使用 OpenAI 桌面应用的浅色图标，Claude Code 使用 Anthropic 发布的扩展图标，Cursor 使用 [Cursor 桌面应用](https://cursor.com/)自带的图标，DSH 使用 DeepSeek Harness 自带的网页图标。[Google Antigravity 品牌素材](https://antigravity.google/press/) · [OpenAI Codex](https://openai.com/codex/) · [Anthropic 的 Claude Code 扩展](https://marketplace.visualstudio.com/items?itemName=anthropic.claude-code) · [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)
