"""Local agent registrations. Only the local management command writes launch commands."""

import argparse
import http.client
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from typing import Optional, Tuple

from adapters import ADAPTERS, PLAIN, Adapter, adapter_for, valid_id
from local import LEGACY_API, LocalError, private_dir, request


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    command: Optional[Tuple[str, ...]]
    adapter: Adapter = PLAIN

    @classmethod
    def from_command(cls, key, name, command):
        adapter = adapter_for(key, command)
        return cls(key, name, adapter.resolve(command), adapter)

    def public(self, include_capabilities=False):
        data = {"id": self.id, "name": self.name, "available": self.command is not None}
        if include_capabilities:
            data["capabilities"] = asdict(self.adapter.capabilities)
        icon = self.adapter.icon
        if icon:
            data["icon"] = "/icons/" + icon
        return data


class Registry:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS agents(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, command TEXT
        )""")

    def all(self):
        # A saved command overrides discovery. NULL is an explicit removal, even after restart.
        saved = {key: (name, raw) for key, name, raw in
                 self.db.execute("SELECT id,name,command FROM agents ORDER BY id")}
        agents = {}
        for key in dict.fromkeys([*ADAPTERS, *saved]):
            preset = ADAPTERS.get(key)
            name, raw = saved[key] if key in saved else (preset.name, None)
            try:
                if raw:
                    agents[key] = Agent.from_command(key, name, json.loads(raw))
                else:
                    # A plugin may discover a wrapper with an unrelated executable name.
                    command = None if key in saved else preset.discover()
                    agents[key] = Agent(key, name, command, preset or PLAIN)
            except Exception as exc:
                logging.warning("无法检测 Agent %s (%s)", key, type(exc).__name__)
                agents[key] = Agent(key, name, None, preset or PLAIN)
        return agents

    def register(self, key, name, command):
        if not valid_id(key):
            raise LocalError("请使用小写 ID，可含数字、短横线和下划线。you、start 和 agents 为保留字。")
        preset = ADAPTERS.get(key)
        if not command and preset and name is None:
            if not preset.discover():
                raise LocalError(f"未找到 {preset.name} 的启动命令。可以在 -- 后指定可执行文件。")
            with self.db:
                self.db.execute("DELETE FROM agents WHERE id=?", (key,))
            return
        name = name.strip() if name is not None else (preset.name if preset else key)
        if not name or len(name) > 80 or not name.isprintable():
            raise LocalError("请输入 1 到 80 个可显示字符作为 agent 名称。")
        if not command:
            raise LocalError("请在 -- 后提供 agent 的启动命令。")
        argv = Agent.from_command(key, name, command).command
        if not argv:
            raise LocalError(f"找不到可执行文件 {command[0]}。请使用已安装的命令或可执行文件路径。")
        with self.db:
            self.db.execute("""INSERT INTO agents(id,name,command) VALUES(?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,command=excluded.command""",
                            (key, name, json.dumps(argv, ensure_ascii=False)))

    def remove(self, key):
        with self.db:
            agent = self.all().get(key)
            if not agent:
                raise LocalError(f"找不到已注册的 agent {key}。")
            self.db.execute("""INSERT INTO agents(id,name,command) VALUES(?,?,NULL)
                ON CONFLICT(id) DO UPDATE SET command=NULL""", (key, agent.name))


def manage_agents(argv):
    # The command following -- belongs to the agent, including its own flags.
    command = []
    if argv[:1] == ["add"] and "--" in argv:
        index = argv.index("--")
        argv, command = argv[:index], argv[index + 1:]
    parser = argparse.ArgumentParser(prog="peer.py agents", description="管理本机可邀请的 agent。")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="列出可邀请的 agent")
    add = actions.add_parser("add", help="注册本机命令，或只传 ID 恢复自动发现")
    add.add_argument("id")
    add.add_argument("--name", help="讨论室里的显示名，默认使用 ID")
    add.add_argument("command", nargs="*", help="-- 后跟可执行文件及其固定参数，省略时恢复默认适配器")
    actions.add_parser("remove", help="取消注册并保留以往发言").add_argument("id")
    options = parser.parse_args(argv)
    with closing(sqlite3.connect(private_dir() / "rooms.sqlite3")) as db:
        registry = Registry(db)
        if options.action == "add":
            registry.register(options.id, options.name, options.command + command)
            print(f"已注册 {options.id}。")
        elif options.action == "remove":
            registry.remove(options.id)
            print(f"已取消注册 {options.id}。")
        else:
            for agent in registry.all().values():
                if agent.command is not None:
                    print(f"{agent.id}\t{agent.name}")
            return
    # Reading the committed catalog wakes any open pages. The next snapshot also
    # sees the database change if the service is offline or this request is lost.
    try:
        request("GET", LEGACY_API + "/agents", timeout=1)
    except (OSError, http.client.HTTPException, ValueError, LocalError):
        pass
