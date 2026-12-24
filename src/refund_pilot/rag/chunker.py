"""政策文档结构化切分器：按条款编号（### [POL-xxx]）切分，而非固定字符硬切。

为什么不用 RecursiveCharacterTextSplitter 固定 500 字切？
因为政策中的“适用条件、金额上限、例外情况”必须作为完整语义单元在一起，
且每个 chunk 自带唯一条款号，天然支持客服场景的强制引用溯源（Citation）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class PolicyChunk:
    chunk_id: str
    clause_id: str
    title: str
    content: str
    keywords: list[str] = field(default_factory=list)


def parse_policy_markdown(markdown_text: str) -> list[PolicyChunk]:
    """按 `### [POL-xxx] 标题` 切分条款，保留所属章节上下文。"""
    lines = markdown_text.splitlines()
    chapter = "总则"
    chunks: list[PolicyChunk] = []
    cur_clause_id = ""
    cur_title = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf, cur_clause_id, cur_title
        if cur_clause_id and "\n".join(buf).strip():
            body = "\n".join(buf).strip()
            full_text = f"{chapter} > {body}"
            chunks.append(
                PolicyChunk(
                    chunk_id=cur_clause_id,
                    clause_id=cur_clause_id,
                    title=cur_title,
                    content=full_text,
                )
            )
        buf = []

    for line in lines:
        h2 = re.match(r"^##\s+(.+)$", line)
        clause = re.match(r"^###\s*\[([A-Z]+-\d+)\]\s*(.+)$", line)
        if h2:
            flush()
            chapter = h2.group(1).strip()
            cur_clause_id = ""
            continue
        if clause:
            flush()
            cur_clause_id = clause.group(1).strip()
            cur_title = f"[{cur_clause_id}] {clause.group(2).strip()}"
            buf = [cur_title]
            continue
        if cur_clause_id:
            # 忽略引用块中的手册说明，但保留正文
            buf.append(line)
    flush()
    return chunks


def load_policy_chunks(file_path: str | Path) -> list[PolicyChunk]:
    text = Path(file_path).read_text(encoding="utf-8")
    return parse_policy_markdown(text)
