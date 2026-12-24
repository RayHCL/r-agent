"""Conversation text search helpers and portable, credential-free export rendering."""

import json
import re


def message_text(message: dict) -> str:
    if message.get("role") not in {"user", "assistant"}:
        return ""
    draft = message.get("draft")
    if draft:
        return "\n\n".join(
            block["text"] for block in sorted(draft["text_blocks"], key=lambda b: b["index"])
        )
    return "\n\n".join(part["text"] for part in message["content"] if part["type"] == "text")


def searchable_text(data: str) -> str:
    return message_text(json.loads(data)).casefold()


def search_snippet(text: str, query: str) -> str:
    """Keep Unicode casefold expansions from displacing the visible match."""
    start = text.casefold().find(query.casefold())
    offset = 0
    index = 0
    while index < len(text) and offset < max(0, start):
        offset += len(text[index].casefold())
        index += 1
    left = max(0, index - 40)
    right = min(len(text), index + len(query) + 100)
    return (
        ("…" if left else "")
        + " ".join(text[left:right].split())
        + ("…" if right < len(text) else "")
    )


def _plain(value: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#+.!|~-])", r"\\\1", " ".join(value.split()))


def _code(value) -> str:
    content = json.dumps(value, ensure_ascii=False, indent=2)
    fence = "`" * max(3, max((len(x) + 1 for x in re.findall(r"`+", content)), default=3))
    return f"{fence}json\n{content}\n{fence}"


def markdown_export(snapshot: dict) -> str:
    session = snapshot["session"]
    lines = [
        f"# {_plain(session['title'])}",
        f"导出时间：{snapshot['exported_at']}",
        f"会话 ID：{session['id']}",
        "本文件包含全部已保存的对话版本和工具记录。附件仅含文件信息，原文件需单独下载。",
    ]
    if session["active_run_id"]:
        lines.append("> 导出时任务仍在运行；以下为当时已保存的内容。")
    runs = {run["id"]: run for run in snapshot["runs"]}
    available = {file["id"] for file in snapshot["files"]}
    labels = {"user": "用户", "assistant": "助手", "tool": "工具"}
    statuses = {"streaming": "生成中", "partial": "未完成"}
    for message in snapshot["messages"]:
        lines.append("---")
        lines.append(f"## {labels[message['role']]} · {message['sequence']}")
        lines.append(f"{message['created_at']} · {message['run_id']}")
        run = runs.get(message["run_id"], {})
        if message["role"] == "user" and run.get("revision_of"):
            lines.append(f"> 编辑 / 重新生成自：{run['revision_of']}")
        if message["status"] in statuses:
            lines.append(f"> {statuses[message['status']]}")
        if text := message_text(message):
            lines.append(text)
        for part in message["content"]:
            if part["type"] != "text":
                lines.append(_code(part))
        if draft := message.get("draft"):
            for call in draft["tool_calls"]:
                lines.append(_code(call))
        for file in message.get("attachments", []):
            state = "" if file["id"] in available else "；原文件已不可用"
            lines.append(f"附件：{_plain(file['name'])}（{file['size_bytes']} 字节{state}）")
    return "\n\n".join(lines) + "\n"
