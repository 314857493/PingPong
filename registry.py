"""Local agent registrations. Only the local management command writes launch commands."""

import argparse
import http.client
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Optional, Tuple

from local import LocalError, executable, private_dir, request


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    command: Optional[Tuple[str, ...]]

    def public(self):
        return {"id": self.id, "name": self.name, "available": self.command is not None}


BUILTINS = {a.id: a for a in (Agent("agy", "agy", ("agy",)), Agent("codex", "Codex", ("codex",)))}


class Registry:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS agents(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, command TEXT
        )""")

    def all(self):
        agents = BUILTINS.copy()
        for key, name, raw in self.db.execute("SELECT id,name,command FROM agents ORDER BY id"):
            agents[key] = Agent(key, name, tuple(json.loads(raw)) if raw is not None else None)
        return agents

    def register(self, key, name, command):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", key) or key in {*BUILTINS, "you", "start", "agents"}:
            raise LocalError("请使用未被内置身份占用的小写 ID，可含数字、短横线和下划线。")
        name = name.strip() if name is not None else key
        if not name or len(name) > 80 or not name.isprintable():
            raise LocalError("请输入 1 到 80 个可显示字符作为 agent 名称。")
        if not command:
            raise LocalError("请在 -- 后提供 agent 的启动命令。")
        binary = executable(os.path.expanduser(command[0]))
        if not binary:
            raise LocalError(f"找不到可执行文件 {command[0]}。请使用已安装的命令或可执行文件路径。")
        argv = [os.path.abspath(binary), *command[1:]]
        with self.db:
            self.db.execute("""INSERT INTO agents(id,name,command) VALUES(?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,command=excluded.command""",
                            (key, name, json.dumps(argv, ensure_ascii=False)))

    def remove(self, key):
        if key in BUILTINS:
            raise LocalError("内置 agent 随 PingPong 提供。")
        with self.db:
            row = self.db.execute("UPDATE agents SET command=NULL WHERE id=? AND command IS NOT NULL", (key,))
            if not row.rowcount:
                raise LocalError(f"找不到已注册的 agent {key}。")


def manage_agents(argv):
    parser = argparse.ArgumentParser(prog="peer.py agents", description="管理本机可邀请的 agent。")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="列出可邀请的 agent")
    add = actions.add_parser("add", help="注册或更新一个接收标准输入、输出最终答复的本机命令")
    add.add_argument("id")
    add.add_argument("--name", help="讨论室里的显示名，默认使用 ID")
    add.add_argument("command", nargs="+", help="-- 后跟可执行文件及其固定参数")
    actions.add_parser("remove", help="取消注册并保留以往发言").add_argument("id")
    options = parser.parse_args(argv)
    with closing(sqlite3.connect(private_dir() / "rooms.sqlite3")) as db:
        registry = Registry(db)
        if options.action == "add":
            registry.register(options.id, options.name, options.command)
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
        request("GET", "/api/agents", timeout=1)
    except (OSError, http.client.HTTPException, ValueError, LocalError):
        pass
