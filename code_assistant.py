#!/usr/bin/env python3
"""A dependency-free retrieval-augmented assistant for local codebases."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, Sequence
from urllib import request
from urllib.error import HTTPError, URLError

DEFAULT_INDEX = Path(".code-assistant/index.json")
SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "vendor",
    "dist", "build", "coverage", "__pycache__", ".code-assistant",
}
TEXT_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".kt", ".kts", ".go", ".rs",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".cs", ".rb", ".php", ".swift",
    ".scala", ".sh", ".bash", ".zsh", ".fish", ".ps1", ".sql", ".html", ".css",
    ".scss", ".vue", ".svelte", ".md", ".rst", ".txt", ".yaml", ".yml", ".json",
    ".toml", ".ini", ".cfg", ".conf", ".xml", ".gradle", ".sol", ".proto",
}
MAX_FILE_BYTES = 1_000_000
CHUNK_LINES = 80
CHUNK_OVERLAP = 15


def tokenize(text: str) -> list[str]:
    return [token for token in re.findall(r"[A-Za-z0-9_]+", text.lower()) if len(token) > 1]


def iter_source_files(root: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        if not path.is_file() or path.suffix.lower() not in TEXT_EXTENSIONS:
            continue
        try:
            if path.stat().st_size <= MAX_FILE_BYTES:
                yield path
        except OSError:
            continue


def chunk_file(path: Path, root: Path) -> list[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    lines = text.splitlines()
    chunks = []
    start = 0
    while start < len(lines):
        end = min(start + CHUNK_LINES, len(lines))
        content = "\n".join(lines[start:end])
        if content.strip():
            relative = path.relative_to(root).as_posix()
            chunk_id = hashlib.sha1(
                f"{relative}:{start + 1}:{end}".encode("utf-8")
            ).hexdigest()
            chunks.append({
                "id": chunk_id,
                "path": relative,
                "start_line": start + 1,
                "end_line": end,
                "content": content,
                "tokens": tokenize(content),
            })
        if end == len(lines):
            break
        start = end - CHUNK_OVERLAP
    return chunks


def build_index(root: Path) -> dict:
    root = root.resolve()
    chunks = []
    for path in iter_source_files(root):
        chunks.extend(chunk_file(path, root))

    document_frequency = Counter()
    for chunk in chunks:
        document_frequency.update(set(chunk["tokens"]))

    return {
        "root": str(root),
        "chunks": [{key: value for key, value in chunk.items() if key != "tokens"}
                   for chunk in chunks],
        "tokens": [chunk["tokens"] for chunk in chunks],
        "document_frequency": dict(document_frequency),
    }


def save_index(root: Path, index: dict) -> Path:
    output = root.resolve() / DEFAULT_INDEX
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return output


def load_index(root: Path) -> dict:
    path = root.resolve() / DEFAULT_INDEX
    if not path.exists():
        raise FileNotFoundError(
            f"No index found at {path}. Run: python code_assistant.py index"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def bm25_search(index: dict, query: str, limit: int = 8) -> list[dict]:
    query_terms = tokenize(query)
    if not query_terms:
        return []

    chunks = index["chunks"]
    token_lists = index["tokens"]
    if not chunks:
        return []

    lengths = [len(tokens) for tokens in token_lists]
    average_length = sum(lengths) / max(len(lengths), 1)
    document_frequency = index["document_frequency"]
    document_count = len(chunks)
    scores = []

    for position, chunk in enumerate(chunks):
        frequencies = Counter(token_lists[position])
        score = 0.0
        for term in set(query_terms):
            frequency = frequencies.get(term, 0)
            if not frequency:
                continue
            df = document_frequency.get(term, 0)
            idf = math.log(1 + (document_count - df + 0.5) / (df + 0.5))
            denominator = frequency + 1.2 * (1 - 0.75 + 0.75 * lengths[position] / max(average_length, 1))
            score += idf * frequency * 2.2 / denominator
        if score > 0:
            scores.append((score, position))

    scores.sort(key=lambda item: (-item[0], item[1]))
    return [dict(chunks[position], score=round(score, 4))
            for score, position in scores[:limit]]


def format_context(results: Sequence[dict]) -> str:
    if not results:
        return "No relevant indexed code was found."
    sections = []
    for result in results:
        sections.append(
            f"### {result['path']}:{result['start_line']}-{result['end_line']}\n"
            f"{result['content']}"
        )
    return "\n\n".join(sections)


def build_prompt(question: str, context: str) -> str:
    return (
        "You are a codebase assistant. Answer the user's question using only the "
        "retrieved repository context below. Cite files and line ranges in your "
        "answer. If the context does not contain enough information, say so.\n\n"
        f"## Retrieved context\n{context}\n\n"
        f"## Question\n{question}\n\n"
        "## Answer\n"
    )


def call_llm(prompt: str) -> str:
    provider = os.getenv("LLM_PROVIDER", "ollama").lower()
    model = os.getenv("LLM_MODEL", "qwen2.5-coder:7b")
    base_url = os.getenv("LLM_BASE_URL", "http://localhost:11434").rstrip("/")

    if provider == "openai":
        url = f"{base_url}/chat/completions"
        api_key = os.getenv("LLM_API_KEY", "")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
        }
    else:
        url = f"{base_url}/api/chat"
        headers = {"Content-Type": "application/json"}
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {"temperature": 0.2},
        }

    data = json.dumps(payload).encode("utf-8")
    req = request.Request(url, data=data, headers=headers, method="POST")
    try:
        with request.urlopen(req, timeout=120) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM endpoint returned HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Could not reach LLM endpoint at {url}: {exc.reason}") from exc

    if provider == "openai":
        return result["choices"][0]["message"]["content"]
    return result["message"]["content"]


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    index_parser = subparsers.add_parser("index", help="Index a repository")
    index_parser.add_argument("--root", default=".", help="Repository root")

    ask_parser = subparsers.add_parser("ask", help="Ask about a repository")
    ask_parser.add_argument("question", help="Question for the code assistant")
    ask_parser.add_argument("--root", default=".", help="Repository root")
    ask_parser.add_argument("--limit", type=int, default=8, help="Maximum context chunks")
    ask_parser.add_argument("--offline", action="store_true",
                            help="Print retrieved context without calling an LLM")
    ask_parser.add_argument("--show-context", action="store_true",
                            help="Print retrieved source context")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    root = Path(args.root).resolve()

    try:
        if args.command == "index":
            index = build_index(root)
            output = save_index(root, index)
            print(f"Indexed {len(index['chunks'])} chunks in {output}")
            return 0

        if not (root / DEFAULT_INDEX).exists():
            index = build_index(root)
            save_index(root, index)
            print(f"Built index for {root}")
        else:
            index = load_index(root)

        results = bm25_search(index, args.question, args.limit)
        context = format_context(results)
        if args.show_context or args.offline:
            print("## Retrieved context")
            print(context)
        if args.offline:
            return 0

        print(call_llm(build_prompt(args.question, context)))
        return 0
    except (FileNotFoundError, RuntimeError, KeyError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
