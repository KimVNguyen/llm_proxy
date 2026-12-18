"""Notebooks document extraction (MD/TXT/PDF), security guards, and structural chunking."""

import io
import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from llm_proxy.models import (
    NotebookChunkInput,
    NotebookSourceType,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_PAGE_MARKER_RE = re.compile(r"^\[Page\s+(\d+)\]$")
_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
_MAX_CHUNKS_PER_UPLOAD = 1000
_MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MiB for PDFs / docs
_MAX_PDF_PAGES = 200
_MAX_EXTRACTED_CHARS = 500_000
_TEXT_EXTS = frozenset({".txt", ".md", ".markdown", ".rst", ""})
_FORBIDDEN_MAGIC_PREFIXES = (
    b"MZ",  # Windows PE/EXE/DLL
    b"\x7fELF",  # Linux ELF binary
    b"\xca\xfe\xba\xbe",  # Mach-O / Java class
    b"\xcf\xfa\xed\xfe",  # Mach-O 64-bit
    b"PK\x03\x04",  # ZIP / JAR / Office macro container
    b"%!PS",  # PostScript
    b"#!",  # Shell/script shebang
)
_DANGEROUS_PDF_TOKENS = (
    b"/JavaScript",
    b"/JS",
    b"/Launch",
    b"/EmbeddedFile",
    b"/OpenAction",
    b"/AA",
    b"/RichMedia",
)
_CONTROL_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _estimate_chunk_tokens(text: str) -> int:
    """Estimate token count for a chunk string using ~4 chars/token."""
    return max(1, (len(text) + 3) // 4)


def extract_text_from_upload(
    raw_bytes: bytes,
    *,
    filename: str = "",
) -> tuple[str, NotebookSourceType]:
    """Validate and extract UTF-8 text from a .txt, .md, or .pdf upload with malware guards."""
    if not raw_bytes:
        raise ValueError("Uploaded source cannot be empty")
    if len(raw_bytes) > _MAX_UPLOAD_BYTES:
        raise ValueError("Uploaded source exceeds 5 MiB size limit")

    if filename and (
        "\x00" in filename
        or len(filename) > 255
        or "/" in filename
        or "\\" in filename
        or ".." in filename
    ):
        raise ValueError("Invalid upload filename")

    if any(raw_bytes.startswith(prefix) for prefix in _FORBIDDEN_MAGIC_PREFIXES):
        raise ValueError("Executable, archive, or script payloads are not allowed")

    ext = Path(filename).suffix.lower() if filename else ""
    if ext == ".pdf":
        if b"%PDF-" not in raw_bytes[:1024]:
            raise ValueError("Invalid PDF header")
        if any(token in raw_bytes for token in _DANGEROUS_PDF_TOKENS):
            raise ValueError(
                "PDF contains disallowed active content (JavaScript, Launch, or EmbeddedFile)"
            )
        try:
            reader = PdfReader(io.BytesIO(raw_bytes))
            if len(reader.pages) > _MAX_PDF_PAGES:
                raise ValueError(f"PDF exceeds maximum {_MAX_PDF_PAGES} page limit")
            pages: list[str] = []
            total_chars = 0
            multi_page = len(reader.pages) > 1
            for page_num, page in enumerate(reader.pages, start=1):
                page_txt = (page.extract_text() or "").strip()
                if page_txt:
                    formatted_page = (
                        f"[Page {page_num}]\n{page_txt}" if multi_page else page_txt
                    )
                    total_chars += len(formatted_page)
                    if total_chars > _MAX_EXTRACTED_CHARS:
                        raise ValueError(
                            "Extracted PDF text exceeds maximum allowed size"
                        )
                    pages.append(formatted_page)
            text = "\n\n".join(pages).strip()
        except ValueError:
            raise
        except (PdfReadError, OSError) as exc:
            raise ValueError("Failed to parse PDF document") from exc
        if not text:
            raise ValueError("Uploaded PDF contains no extractable text")
        return text, "pdf"

    if ext not in _TEXT_EXTS:
        raise ValueError(
            "Only .txt, .md, .markdown, .rst, and .pdf sources are supported"
        )
    if _CONTROL_BYTES_RE.search(raw_bytes):
        raise ValueError("Text source contains disallowed binary or control bytes")
    try:
        text = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("Uploaded document must be valid UTF-8 text") from exc
    if len(text) > _MAX_EXTRACTED_CHARS:
        raise ValueError("Uploaded document exceeds maximum extracted text limit")
    if not text:
        raise ValueError("Uploaded document contains no text to index")
    source_type: NotebookSourceType = (
        "markdown" if ext in {".md", ".markdown"} else "text"
    )
    return text, source_type


@dataclass(frozen=True)
class AtomicBlock:
    """Indivisible structural unit (paragraph, code fence, table, or Q&A turn) with offsets."""

    block_id: int
    text: str
    heading_path: str
    start_char: int
    end_char: int
    token_count: int
    is_qa_user: bool = False
    is_qa_assistant: bool = False


def parse_atomic_blocks(text: str) -> list[AtomicBlock]:
    """Parse text into indivisible structural blocks preserving code fences, tables, and offsets."""
    if not text or not text.strip():
        return []

    raw_lines = text.splitlines(keepends=True)
    heading_stack: list[tuple[int, str]] = []
    current_page = ""
    raw_blocks: list[AtomicBlock] = []

    buf_lines: list[str] = []
    buf_start = 0
    buf_heading = ""
    buf_kind = "prose"  # prose | fence | table
    fence_marker = ""
    offset = 0

    def _current_heading_path() -> str:
        parts = [h_text for _lvl, h_text in heading_stack]
        if current_page and not parts:
            return current_page
        if current_page:
            return f"{' > '.join(parts)} ({current_page})"
        return " > ".join(parts)

    def _flush(end_pos: int) -> None:
        nonlocal buf_lines, buf_kind, fence_marker
        if not buf_lines:
            return
        joined = "".join(buf_lines).strip()
        if joined:
            lowered_h = (
                buf_heading.split(" > ")[-1].strip().lower() if buf_heading else ""
            )
            raw_blocks.append(
                AtomicBlock(
                    block_id=len(raw_blocks) + 1,
                    text=joined,
                    heading_path=buf_heading,
                    start_char=buf_start,
                    end_char=end_pos,
                    token_count=_estimate_chunk_tokens(joined),
                    is_qa_user=lowered_h == "user",
                    is_qa_assistant=lowered_h.startswith("assistant"),
                )
            )
        buf_lines = []
        buf_kind = "prose"
        fence_marker = ""

    for line in raw_lines:
        line_start = offset
        line_end = offset + len(line)
        offset = line_end
        stripped = line.strip()

        if buf_kind == "fence":
            buf_lines.append(line)
            if stripped.startswith(fence_marker[0] * len(fence_marker)) and len(
                stripped
            ) >= len(fence_marker):
                _flush(line_end)
            continue

        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            _flush(line_start)
            buf_kind = "fence"
            fence_marker = fence_match.group(1)
            buf_start = line_start
            buf_heading = _current_heading_path()
            buf_lines = [line]
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            _flush(line_start)
            level = len(heading_match.group(1))
            h_title = heading_match.group(2).strip()
            heading_stack = [(lvl, txt) for lvl, txt in heading_stack if lvl < level]
            heading_stack.append((level, h_title))
            continue

        page_match = _PAGE_MARKER_RE.match(stripped)
        if page_match:
            _flush(line_start)
            current_page = f"Page {page_match.group(1)}"
            continue

        is_table_row = stripped.startswith("|") and "|" in stripped[1:]
        if buf_kind == "table":
            if is_table_row:
                buf_lines.append(line)
                continue
            _flush(line_start)

        if is_table_row:
            _flush(line_start)
            buf_kind = "table"
            buf_start = line_start
            buf_heading = _current_heading_path()
            buf_lines = [line]
            continue

        if not stripped:
            _flush(line_start)
            continue

        if not buf_lines:
            buf_start = line_start
            buf_heading = _current_heading_path()
        buf_lines.append(line)

    _flush(offset)

    # Merge adjacent User + Assistant blocks into cohesive Q&A pairs
    merged: list[AtomicBlock] = []
    idx = 0
    while idx < len(raw_blocks):
        cur = raw_blocks[idx]
        if (
            cur.is_qa_user
            and idx + 1 < len(raw_blocks)
            and raw_blocks[idx + 1].is_qa_assistant
        ):
            nxt = raw_blocks[idx + 1]
            combined_text = f"User: {cur.text}\n\nAssistant: {nxt.text}"
            merged.append(
                AtomicBlock(
                    block_id=len(merged) + 1,
                    text=combined_text,
                    heading_path=cur.heading_path.rsplit(" > ", 1)[0]
                    if " > " in cur.heading_path
                    else "Q&A",
                    start_char=cur.start_char,
                    end_char=nxt.end_char,
                    token_count=_estimate_chunk_tokens(combined_text),
                )
            )
            idx += 2
            continue
        merged.append(
            AtomicBlock(
                block_id=len(merged) + 1,
                text=cur.text,
                heading_path=cur.heading_path,
                start_char=cur.start_char,
                end_char=cur.end_char,
                token_count=cur.token_count,
            )
        )
        idx += 1
    return merged


def build_structural_chunks(
    base_title: str,
    text: str,
    *,
    target_tokens: int = 450,
    max_tokens: int = 700,
) -> list[NotebookChunkInput]:
    """Group indivisible structural blocks into coherent, bounded NotebookChunkInput objects."""
    cleaned = text.strip()
    if not cleaned:
        return []
    safe_title = base_title.strip() or "Source"
    blocks = parse_atomic_blocks(text)
    if not blocks:
        return [
            NotebookChunkInput(
                title=safe_title,
                content=cleaned,
                token_count=_estimate_chunk_tokens(cleaned),
                start_char=0,
                end_char=len(text),
            )
        ]

    groups: list[list[AtomicBlock]] = []
    cur_group: list[AtomicBlock] = []
    cur_tokens = 0

    for blk in blocks:
        if not cur_group:
            cur_group = [blk]
            cur_tokens = blk.token_count
            continue
        same_heading = blk.heading_path == cur_group[-1].heading_path
        fits_target = cur_tokens + blk.token_count <= target_tokens
        tiny_orphan = (cur_tokens < 60 or blk.token_count < 60) and (
            cur_tokens + blk.token_count <= max_tokens
        )
        if (same_heading and fits_target) or (same_heading and tiny_orphan):
            cur_group.append(blk)
            cur_tokens += blk.token_count
        else:
            groups.append(cur_group)
            cur_group = [blk]
            cur_tokens = blk.token_count
    if cur_group:
        groups.append(cur_group)

    chunks: list[NotebookChunkInput] = []
    for grp in groups[:_MAX_CHUNKS_PER_UPLOAD]:
        heading = grp[0].heading_path
        body = "\n\n".join(b.text for b in grp).strip()
        if not body:
            continue
        chunk_title = f"{safe_title} — {heading}" if heading else safe_title
        chunks.append(
            NotebookChunkInput(
                title=chunk_title[:240],
                content=body,
                heading_path=heading[:240],
                token_count=_estimate_chunk_tokens(body),
                start_char=grp[0].start_char,
                end_char=grp[-1].end_char,
            )
        )
    return chunks


def chunk_document_text(
    base_title: str,
    text: str,
    *,
    max_chars: int = 1800,
    overlap: int = 0,
) -> list[tuple[str, str]]:
    """Split a document structurally into (title, content) RAG chunks."""
    del overlap
    target_tokens = max(50, max_chars // 4)
    max_tokens = max(target_tokens + 100, int(target_tokens * 1.5))
    return [
        (c.title, c.content)
        for c in build_structural_chunks(
            base_title,
            text,
            target_tokens=target_tokens,
            max_tokens=max_tokens,
        )
    ]
