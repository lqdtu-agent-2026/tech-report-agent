import hashlib
import importlib.util
import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import List, Optional


REPO_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:github\.com|huggingface\.co|gitlab\.com)/[^\s\)\]\}>,\"']+",
    re.IGNORECASE,
)
TABLE_ROW_RE = re.compile(r"^\s*\|.+\|\s*$", re.MULTILINE)
FORMULA_RE = re.compile(r"\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\$[^$\n]+\$")
HEADING_RE = re.compile(
    r"^(?:#{1,4}\s+.+|(?:\d+(?:\.\d+){0,2}\.?)\s+[A-Z][^\n]{2,80}|"
    r"(?:Abstract|Introduction|Related Work|Background|Methodology|Method|Methods|"
    r"Experiments|Experimental Setup|Results|Evaluation|Discussion|Limitations|"
    r"Conclusion|Conclusions|References|Appendix(?:\s+[A-Z0-9]+)?))\s*$",
    re.MULTILINE,
)

LIGATURE_MAP = str.maketrans({
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
    "\u00a0": " ",
    "\u2002": " ",
    "\u2003": " ",
    "\u2009": " ",
    "\u202f": " ",
    "\u205f": " ",
    "\u3000": " ",
})
INVISIBLE_CHARS_RE = re.compile(r"[\u00ad\u200b\u200c\u200d\ufeff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
HYPHEN_WRAP_RE = re.compile(r"([A-Za-z]{2,})-\s*\n\s*([a-z]{2,})")
STANDALONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-–—]\s*\d{1,4}\s*[-–—]|(?:page|tr\.?|trang)\s*\d{1,4}(?:\s*/\s*\d{1,4})?|\d{1,4})\s*$",
    re.IGNORECASE,
)
MD_TABLE_OR_RULE_RE = re.compile(r"^\s*(?:\|.*\|.*|\s*[-*_]{3,}\s*|#{1,6}\s+.*|\$\$|\\\[|\\\]|```)")
ABSTRACT_HEADING_RE = re.compile(r"(?m)^(?:#{1,4}\s*)?Abstract\s*$")
REFERENCES_HEADING_RE = re.compile(r"(?m)^(?:#{1,4}\s*)?(?:References|Bibliography)\s*$")
INTRO_HEADING_RE = re.compile(r"(?m)^(?:#{1,4}\s*)?(?:1\.?|I\.?)\s+Introduction\s*$", re.IGNORECASE)


@dataclass
class ParsedSection:
    section_id: str
    title: str
    level: int
    page_start: int
    page_end: int
    content: str


@dataclass
class ParsedDocument:
    file_path: str
    file_name: str
    engine: str
    total_pages: int
    parsed_pages: int
    sections: List[ParsedSection] = field(default_factory=list)
    pages: List[str] = field(default_factory=list)
    table_count: int = 0
    formula_count: int = 0
    ocr_noise_removed: int = 0
    secondary_paper_cut_page: Optional[int] = None
    repo_urls: List[str] = field(default_factory=list)


def truncate_at_next_paper(pages: List[str]) -> tuple[List[str], Optional[int]]:
    """
    Detect where a new/second paper starts inside the same PDF (e.g. after References
    or a repeated Abstract/Introduction on a later page) and cut off all text from
    that boundary onward so content from the next paper never leaks into the review.
    """
    if len(pages) < 2:
        return pages, None

    seen_abstract = bool(ABSTRACT_HEADING_RE.search(pages[0]))
    seen_intro = bool(INTRO_HEADING_RE.search(pages[0]))
    seen_references = bool(REFERENCES_HEADING_RE.search(pages[0]))

    for idx in range(1, len(pages)):
        text = pages[idx]
        cut_pos: Optional[int] = None

        abs_match = ABSTRACT_HEADING_RE.search(text)
        intro_match = INTRO_HEADING_RE.search(text)

        if abs_match and (seen_references or (seen_abstract and idx >= 2)):
            cut_pos = abs_match.start()
        elif intro_match and (seen_references or (seen_intro and idx >= 2)):
            cut_pos = intro_match.start()

        if cut_pos is not None:
            # If the new paper starts near the top of this page, drop the whole page
            if cut_pos <= 120:
                return pages[:idx], idx + 1
            kept_prefix = text[:cut_pos].rstrip()
            result = pages[:idx] + ([kept_prefix] if kept_prefix else [])
            return result, idx + 1

        if abs_match:
            seen_abstract = True
        if intro_match:
            seen_intro = True
        if REFERENCES_HEADING_RE.search(text):
            seen_references = True

    return pages, None


def _is_garbled_ocr_line(line: str) -> bool:
    """Detect lines that are mostly random OCR symbol noise while preserving Markdown/LaTeX."""
    stripped = line.strip()
    if len(stripped) < 4:
        return False
    if MD_TABLE_OR_RULE_RE.match(stripped):
        return False
    if "$" in stripped or "\\" in stripped:
        return False

    non_ws = [ch for ch in stripped if not ch.isspace()]
    if len(non_ws) < 4:
        return False
    alnum_count = sum(1 for ch in non_ws if ch.isalnum())
    noise_ratio = 1.0 - (alnum_count / len(non_ws))
    return noise_ratio > 0.65


def filter_ocr_noise(pages: List[str]) -> tuple[List[str], int]:
    """
    Clean common PDF/OCR extraction artifacts across pages:
    - Invisible/control chars and ligatures (ﬁ, ﬂ, etc.)
    - Hyphenated line breaks (e.g. 'algo-\\nrithm' -> 'algorithm')
    - Repeated headers/footers and standalone page numbers
    - Garbled OCR symbol lines and excessive whitespace
    """
    if not pages:
        return pages, 0

    removed_count = 0
    cleaned_pages: List[str] = []

    for text in pages:
        t = text.translate(LIGATURE_MAP)
        t, inv_n = INVISIBLE_CHARS_RE.subn("", t)
        removed_count += inv_n
        t, hyph_n = HYPHEN_WRAP_RE.subn(r"\1\2", t)
        removed_count += hyph_n
        cleaned_pages.append(t)

    # Detect repeated top/bottom header & footer lines across pages (>= 3 pages)
    repeated_edge_lines: set[str] = set()
    if len(cleaned_pages) >= 3:
        edge_counts: dict[str, int] = {}
        for t in cleaned_pages:
            lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
            edges = set(lines[:2] + lines[-2:]) if lines else set()
            for ln in edges:
                norm = re.sub(r"\d+", "#", ln)
                if 3 <= len(norm) <= 120:
                    edge_counts[norm] = edge_counts.get(norm, 0) + 1
        threshold = max(3, int(len(cleaned_pages) * 0.4))
        repeated_edge_lines = {k for k, v in edge_counts.items() if v >= threshold}

    final_pages: List[str] = []
    for t in cleaned_pages:
        raw_lines = t.splitlines()
        kept_lines: List[str] = []
        non_empty_indices = [i for i, ln in enumerate(raw_lines) if ln.strip()]
        edge_indices = set(non_empty_indices[:2] + non_empty_indices[-2:])

        for idx, line in enumerate(raw_lines):
            stripped = line.strip()
            if not stripped:
                kept_lines.append("")
                continue

            if idx in edge_indices:
                norm = re.sub(r"\d+", "#", stripped)
                if norm in repeated_edge_lines or STANDALONE_PAGE_NUM_RE.match(stripped):
                    removed_count += 1
                    continue

            if _is_garbled_ocr_line(stripped):
                removed_count += 1
                continue

            # Collapse 3+ spaces outside Markdown table/code lines
            if not stripped.startswith("|") and not line.startswith("    "):
                line = re.sub(r" {3,}", " ", line)
            kept_lines.append(line)

        joined = "\n".join(kept_lines)
        joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
        final_pages.append(joined or "[Trang không có văn bản]")

    return final_pages, removed_count


class StructureAwarePDFParser:
    """Phân tích PDF bảo toàn cấu trúc (TOC, bảng biểu, công thức, URL mã nguồn) có cache."""

    def __init__(
        self,
        cache_dir: str = ".parser_cache",
        default_max_pages: int = 60,
        filter_ocr: bool = True,
    ):
        self.cache_dir = cache_dir
        self.default_max_pages = default_max_pages
        self.filter_ocr = filter_ocr
        self._memory_cache: dict[str, ParsedDocument] = {}

    @staticmethod
    def available_engines() -> dict[str, bool]:
        """Kiểm tra các engine phân tích PDF hiện có trong môi trường."""
        return {
            "pymupdf": importlib.util.find_spec("fitz") is not None,
            "pymupdf4llm": importlib.util.find_spec("pymupdf4llm") is not None,
            "docling": importlib.util.find_spec("docling") is not None,
            "pypdf": importlib.util.find_spec("pypdf") is not None,
        }

    def _resolve_engine(self, engine: str) -> str:
        avail = self.available_engines()
        req = (engine or "auto").lower()
        if req == "auto":
            if avail["pymupdf"]:
                return "pymupdf"
            if avail["docling"]:
                return "docling"
            if avail["pypdf"]:
                return "pypdf"
            raise RuntimeError("Không có engine PDF nào khả dụng (cần pymupdf, docling hoặc pypdf).")

        if req not in ("pymupdf", "docling", "pypdf"):
            raise ValueError(f"Engine '{engine}' không được hỗ trợ. Chọn: auto, pymupdf, docling, pypdf.")
        if not avail.get(req, False):
            raise RuntimeError(f"Engine '{req}' chưa được cài đặt trong môi trường Python hiện tại.")
        return req

    def _cache_key(
        self, clean_path: str, resolved_engine: str, max_pages: int, filter_ocr: bool
    ) -> str:
        stat = os.stat(clean_path)
        raw = (
            f"{os.path.abspath(clean_path)}|{stat.st_mtime_ns}|{stat.st_size}|"
            f"{resolved_engine}|{max_pages}|{int(filter_ocr)}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _load_disk_cache(self, key: str) -> Optional[ParsedDocument]:
        if not self.cache_dir:
            return None
        cache_file = os.path.join(self.cache_dir, f"{key}.json")
        if not os.path.exists(cache_file):
            return None
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            sections = [ParsedSection(**s) for s in data.pop("sections", [])]
            return ParsedDocument(**data, sections=sections)
        except Exception:
            return None

    def _save_disk_cache(self, key: str, doc: ParsedDocument) -> None:
        if not self.cache_dir:
            return
        os.makedirs(self.cache_dir, exist_ok=True)
        cache_file = os.path.join(self.cache_dir, f"{key}.json")
        payload = asdict(doc)
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    def parse(
        self,
        file_path: str,
        engine: str = "auto",
        max_pages: Optional[int] = None,
        filter_ocr: Optional[bool] = None,
    ) -> ParsedDocument:
        clean_path = file_path.strip().strip("'\"")
        if not os.path.exists(clean_path):
            raise FileNotFoundError(f"Không tìm thấy file tại đường dẫn '{clean_path}'.")
        if not clean_path.lower().endswith(".pdf"):
            raise ValueError(f"File '{clean_path}' không phải định dạng .pdf.")

        resolved = self._resolve_engine(engine)
        limit = max_pages or self.default_max_pages
        use_ocr_filter = self.filter_ocr if filter_ocr is None else filter_ocr
        key = self._cache_key(clean_path, resolved, limit, use_ocr_filter)

        if key in self._memory_cache:
            return self._memory_cache[key]
        cached = self._load_disk_cache(key)
        if cached is not None:
            self._memory_cache[key] = cached
            return cached

        if resolved == "pymupdf":
            doc = self._parse_pymupdf(clean_path, limit, use_ocr_filter)
        elif resolved == "docling":
            doc = self._parse_docling(clean_path, limit, use_ocr_filter)
        else:
            doc = self._parse_pypdf(clean_path, limit, use_ocr_filter)

        self._memory_cache[key] = doc
        self._save_disk_cache(key, doc)
        return doc

    def _finalize_doc(
        self,
        file_path: str,
        engine: str,
        total_pages: int,
        pages: List[str],
        toc_entries: Optional[List[tuple[int, str, int]]] = None,
        use_ocr_filter: bool = True,
    ) -> ParsedDocument:
        ocr_noise_removed = 0
        if use_ocr_filter:
            pages, ocr_noise_removed = filter_ocr_noise(pages)
        pages, cut_page = truncate_at_next_paper(pages)
        parsed_pages = len(pages)
        sections = self._build_sections(pages, toc_entries)
        full_text = "\n\n".join(pages)
        urls = sorted(set(m.rstrip(".,;:") for m in REPO_URL_RE.findall(full_text)))
        table_blocks = len(re.findall(r"(?:^\s*\|.+\|\s*\n){2,}", full_text, re.MULTILINE))
        formula_count = len(FORMULA_RE.findall(full_text))
        return ParsedDocument(
            file_path=file_path,
            file_name=os.path.basename(file_path),
            engine=engine,
            total_pages=total_pages,
            parsed_pages=parsed_pages,
            sections=sections,
            pages=pages,
            table_count=table_blocks,
            formula_count=formula_count,
            ocr_noise_removed=ocr_noise_removed,
            secondary_paper_cut_page=cut_page,
            repo_urls=urls,
        )

    def _build_sections(
        self,
        pages: List[str],
        toc_entries: Optional[List[tuple[int, str, int]]] = None,
    ) -> List[ParsedSection]:
        parsed_pages = len(pages)
        if parsed_pages == 0:
            return []

        if toc_entries:
            valid = [
                (lvl, title.strip(), max(1, min(page, parsed_pages)))
                for lvl, title, page in toc_entries
                if title.strip() and 1 <= page <= parsed_pages
            ]
            if valid:
                sections: List[ParsedSection] = []
                for idx, (lvl, title, p_start) in enumerate(valid):
                    p_end = valid[idx + 1][2] if idx + 1 < len(valid) else parsed_pages
                    p_end = max(p_start, p_end)
                    chunk = "\n\n".join(
                        f"--- TRANG {p} ---\n{pages[p - 1]}"
                        for p in range(p_start, p_end + 1)
                    )
                    sections.append(
                        ParsedSection(
                            section_id=f"S{idx + 1}",
                            title=title,
                            level=lvl,
                            page_start=p_start,
                            page_end=p_end,
                            content=chunk,
                        )
                    )
                return sections

        # Fallback: phát hiện heading bằng regex trên từng trang
        detected: List[tuple[str, int]] = []
        for p_idx, text in enumerate(pages, start=1):
            for match in HEADING_RE.finditer(text):
                heading = match.group(0).lstrip("#").strip()
                if heading and (not detected or detected[-1][0] != heading):
                    detected.append((heading, p_idx))

        if detected:
            sections = []
            for idx, (title, p_start) in enumerate(detected):
                p_end = detected[idx + 1][1] if idx + 1 < len(detected) else parsed_pages
                p_end = max(p_start, p_end)
                chunk = "\n\n".join(
                    f"--- TRANG {p} ---\n{pages[p - 1]}"
                    for p in range(p_start, p_end + 1)
                )
                sections.append(
                    ParsedSection(
                        section_id=f"S{idx + 1}",
                        title=title,
                        level=1,
                        page_start=p_start,
                        page_end=p_end,
                        content=chunk,
                    )
                )
            return sections

        # Fallback cuối: gom theo cụm 5 trang nếu tài liệu không có mục lục/heading rõ ràng
        sections = []
        chunk_size = 5
        for idx, start in enumerate(range(1, parsed_pages + 1, chunk_size), start=1):
            end = min(start + chunk_size - 1, parsed_pages)
            chunk = "\n\n".join(
                f"--- TRANG {p} ---\n{pages[p - 1]}"
                for p in range(start, end + 1)
            )
            sections.append(
                ParsedSection(
                    section_id=f"S{idx}",
                    title=f"Pages {start}-{end}",
                    level=1,
                    page_start=start,
                    page_end=end,
                    content=chunk,
                )
            )
        return sections

    def _parse_pypdf(self, file_path: str, max_pages: int, use_ocr_filter: bool = True) -> ParsedDocument:
        from pypdf import PdfReader

        reader = PdfReader(file_path)
        total_pages = len(reader.pages)
        limit = min(total_pages, max_pages)
        pages = [
            (reader.pages[i].extract_text() or "[Trang không có văn bản]")
            for i in range(limit)
        ]

        toc_entries: List[tuple[int, str, int]] = []
        try:
            outline = getattr(reader, "outline", None) or []
            def _walk_outline(items, level=1):
                for item in items:
                    if isinstance(item, list):
                        _walk_outline(item, level + 1)
                    else:
                        title = getattr(item, "title", None) or (item.get("/Title") if isinstance(item, dict) else "")
                        if title:
                            try:
                                page_num = reader.get_destination_page_number(item) + 1
                                toc_entries.append((level, str(title), page_num))
                            except Exception:
                                pass
            _walk_outline(outline)
        except Exception:
            toc_entries = []

        return self._finalize_doc(
            file_path, "pypdf", total_pages, pages, toc_entries or None, use_ocr_filter=use_ocr_filter
        )

    def _parse_pymupdf(self, file_path: str, max_pages: int, use_ocr_filter: bool = True) -> ParsedDocument:
        import fitz

        pdf = fitz.open(file_path)
        try:
            total_pages = len(pdf)
            limit = min(total_pages, max_pages)
            toc_raw = pdf.get_toc() or []
            toc_entries = [(lvl, title, page) for lvl, title, page in toc_raw if page <= limit]

            if importlib.util.find_spec("pymupdf4llm") is not None:
                import pymupdf4llm

                page_chunks = pymupdf4llm.to_markdown(
                    pdf,
                    pages=list(range(limit)),
                    page_chunks=True,
                )
                pages = [chunk.get("text", "") or "[Trang không có văn bản]" for chunk in page_chunks]
            else:
                pages = [
                    (pdf[i].get_text("text") or "[Trang không có văn bản]")
                    for i in range(limit)
                ]
        finally:
            pdf.close()

        return self._finalize_doc(
            file_path, "pymupdf", total_pages, pages, toc_entries or None, use_ocr_filter=use_ocr_filter
        )

    def _parse_docling(self, file_path: str, max_pages: int, use_ocr_filter: bool = True) -> ParsedDocument:
        from docling.document_converter import DocumentConverter
        from pypdf import PdfReader

        total_pages = len(PdfReader(file_path).pages)
        converter = DocumentConverter()
        result = converter.convert(file_path)
        md_text = result.document.export_to_markdown()
        pages = [md_text]
        return self._finalize_doc(
            file_path, "docling", total_pages, pages, None, use_ocr_filter=use_ocr_filter
        )

    def _wrap_boundary(self, doc: ParsedDocument, body: str) -> str:
        """Enforce explicit document boundaries and sanitize embedded boundary markers."""
        safe_body = body.replace("=== BEGIN DOCUMENT:", "[SANITIZED BEGIN DOCUMENT:]").replace(
            "=== END DOCUMENT:", "[SANITIZED END DOCUMENT:]"
        )
        trunc_note = ""
        if doc.secondary_paper_cut_page is not None:
            trunc_note += (
                f"\n[BOUNDARY NOTICE: Đã phát hiện ranh giới bài báo mới tại trang {doc.secondary_paper_cut_page} "
                f"và cắt hoàn toàn phần từ ranh giới đó trở đi khỏi phạm vi đánh giá.]"
            )
        if doc.parsed_pages < doc.total_pages and doc.secondary_paper_cut_page is None:
            trunc_note += (
                f"\n[BOUNDARY NOTICE: Đã giới hạn đọc {doc.parsed_pages}/{doc.total_pages} trang đầu; "
                f"các trang {doc.parsed_pages + 1}–{doc.total_pages} chưa được nạp.]"
            )
        header = (
            f"=== BEGIN DOCUMENT: {doc.file_name} "
            f"(pages 1-{doc.parsed_pages}/{doc.total_pages}, engine={doc.engine}) ==="
        )
        footer = f"=== END DOCUMENT: {doc.file_name} ==="
        return f"{header}\n{safe_body}{trunc_note}\n{footer}"

    def format_structure_overview(self, doc: ParsedDocument) -> str:
        lines = [
            f"### Cấu trúc tài liệu: {doc.file_name}",
            f"- **Engine:** `{doc.engine}` | **Số trang đã đọc:** {doc.parsed_pages}/{doc.total_pages}",
            f"- **Bảng biểu Markdown phát hiện:** {doc.table_count} | **Công thức:** {doc.formula_count} | **OCR noise đã lọc:** {doc.ocr_noise_removed}",
            f"- **repo_urls:** {', '.join(doc.repo_urls) if doc.repo_urls else 'Không tìm thấy'}",
            "",
            "### Mục lục phân cấp (TOC):",
        ]
        for sec in doc.sections:
            indent = "  " * max(0, sec.level - 1)
            lines.append(f"{indent}- **[{sec.section_id}]** {sec.title} (tr. {sec.page_start}–{sec.page_end})")
        return self._wrap_boundary(doc, "\n".join(lines))

    def get_sections_content(
        self,
        doc: ParsedDocument,
        section_ids: Optional[List[str]] = None,
        page_start: Optional[int] = None,
        page_end: Optional[int] = None,
    ) -> str:
        if section_ids:
            wanted = {sid.strip().upper() for sid in section_ids}
            matched = [s for s in doc.sections if s.section_id.upper() in wanted]
            if not matched:
                available = ", ".join(s.section_id for s in doc.sections)
                return self._wrap_boundary(
                    doc, f"Không tìm thấy mục {section_ids}. Các mã mục hợp lệ: {available}"
                )
            content = "\n\n".join(
                f"## [{s.section_id}] {s.title} (tr. {s.page_start}–{s.page_end})\n{s.content}"
                for s in matched
            )
            return self._wrap_boundary(doc, content)

        if page_start is not None or page_end is not None:
            start = max(1, page_start or 1)
            end = min(doc.parsed_pages, page_end or doc.parsed_pages)
            if start > end:
                return self._wrap_boundary(
                    doc,
                    f"Khoảng trang không hợp lệ: {start}..{end} (tài liệu có {doc.parsed_pages} trang đã đọc).",
                )
            content = "\n\n".join(
                f"--- TRANG {p} ---\n{doc.pages[p - 1]}"
                for p in range(start, end + 1)
            )
            return self._wrap_boundary(doc, content)

        content = "\n\n".join(
            f"--- TRANG {p} ---\n{text}"
            for p, text in enumerate(doc.pages, start=1)
        )
        return self._wrap_boundary(doc, content)

    def search_content(self, doc: ParsedDocument, query: str, max_hits: int = 15) -> str:
        q = (query or "").strip()
        if not q:
            return "Từ khóa tìm kiếm trống."

        pattern = re.compile(re.escape(q), re.IGNORECASE)
        hits: List[str] = []
        for p_idx, page_text in enumerate(doc.pages, start=1):
            for match in pattern.finditer(page_text):
                start = max(0, match.start() - 120)
                end = min(len(page_text), match.end() + 160)
                snippet = page_text[start:end].replace("\n", " ").strip()
                hits.append(f"- **Trang {p_idx}:** ...{snippet}...")
                if len(hits) >= max_hits:
                    break
            if len(hits) >= max_hits:
                break

        if not hits:
            return self._wrap_boundary(
                doc, f"Không tìm thấy '{query}' trong {doc.parsed_pages} trang đã đọc của {doc.file_name}."
            )
        return self._wrap_boundary(
            doc, f"Tìm thấy {len(hits)} kết quả cho '{query}' trong {doc.file_name}:\n" + "\n".join(hits)
        )
