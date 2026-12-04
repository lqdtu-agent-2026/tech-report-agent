import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent import (
    ToolSessionCache,
    check_decision_consistency,
    compact_messages_for_context,
    detect_response_language,
    execute_pdf_tool,
)
from multi_agent import (
    GlossaryMemory,
    MultiAgentOrchestrator,
    SharedState,
    TerminologyStyleAgent,
    extract_pdf_paths,
    is_vietnamese_document,
    verify_technical_quotes,
)
from structure_parser import ParsedDocument, ParsedSection, StructureAwarePDFParser


class FakeCompletions:
    """Deterministic mock for OpenAI chat.completions.create."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        system_msg = kwargs["messages"][0]["content"]
        if "You are the Router Agent" in system_msg:
            return self._make_msg("technical-report-reviewer")
        if "You are the **Critic & Synthesis Agent**" in system_msg:
            return self._make_msg(
                "### 1. Executive Summary & Final Recommendation\n**Final Recommendation:** Accept\n\n"
                "### 3. Content/Methodology Issues\n- [Severe] Thiếu baseline so sánh ở Bảng 1 (Trang 2).\n"
                "### 4. Presentation/Style Issues\n- [Minor] Chưa định nghĩa viết tắt ở Trang 1.\n"
            )
        if "You are the **Terminology & Style Agent**" in system_msg:
            return self._make_msg(
                "### Thuật ngữ & Thể thức\n- Vị trí: Mục 1, Trang 1\n- Nguyên văn (Before): \"RAG\"\n- Đề xuất sửa (After): \"Retrieval-Augmented Generation (RAG)\""
            )
        if "You are the **Technical Logic & Evidence Agent**" in system_msg:
            return self._make_msg(
                '### Technical Evaluation\n'
                '- Missing baseline comparison in Table 1 (Page 2). Quote: "LLM results in Table 1."\n'
                '- Hallucinated claim with fake quote. Quote: "This text does not exist anywhere."\n'
            )
        return self._make_msg("OK")

    @staticmethod
    def _make_msg(content: str):
        message = SimpleNamespace(content=content, tool_calls=None)
        choice = SimpleNamespace(message=message)
        return SimpleNamespace(choices=[choice])


class FakeClient:
    def __init__(self):
        self.chat = SimpleNamespace(completions=FakeCompletions([]))


class TestMultiAgentPipeline(unittest.TestCase):
    def test_extract_pdf_paths(self):
        prompt = (
            "Hãy đọc '/tmp/my report.pdf', \"docs/spec_v2.pdf\", "
            r"và /home/hai/My\ Docs/test\ report.pdf rồi so sánh với docs/spec_v2.pdf"
        )
        paths = extract_pdf_paths(prompt)
        self.assertEqual(
            paths,
            ["/tmp/my report.pdf", "docs/spec_v2.pdf", "/home/hai/My Docs/test report.pdf"],
        )

    def test_glossary_memory_seeding(self):
        doc = ParsedDocument(
            file_path="dummy.pdf",
            file_name="dummy.pdf",
            engine="pypdf",
            total_pages=2,
            parsed_pages=2,
            pages=[
                "Retrieval-Augmented Generation (RAG) uses RGB on GPU with LGFF.",
                "RAG and LGFF run on ARM under IEEE benchmark. LLM is also used.",
            ],
        )
        glossary = GlossaryMemory()
        glossary.seed_from_document(doc)

        self.assertIn("RAG", glossary.entries)
        self.assertEqual(glossary.entries["RAG"].definition, "Retrieval-Augmented Generation")
        self.assertEqual(glossary.entries["RAG"].occurrences, 2)

        undefined = {e.term for e in glossary.undefined_acronyms(min_occurrences=2)}
        self.assertIn("LGFF", undefined)
        self.assertNotIn("RAG", undefined)
        self.assertNotIn("RGB", undefined)
        self.assertNotIn("GPU", undefined)
        self.assertNotIn("ARM", undefined)
        self.assertNotIn("IEEE", undefined)
        self.assertNotIn("LLM", undefined)

    def test_orchestrator_end_to_end_and_consistency_guard(self):
        fake_doc = ParsedDocument(
            file_path="sample.pdf",
            file_name="sample.pdf",
            engine="pypdf",
            total_pages=2,
            parsed_pages=2,
            sections=[
                ParsedSection(
                    section_id="S1",
                    title="1. Introduction",
                    level=1,
                    page_start=1,
                    page_end=2,
                    content="Retrieval-Augmented Generation (RAG) is tested with LLM.",
                )
            ],
            pages=[
                "1. Introduction\nRetrieval-Augmented Generation (RAG) is tested with LLM.",
                "LLM results in Table 1.",
            ],
            table_count=1,
            formula_count=0,
        )

        fake_client = FakeClient()
        orchestrator = MultiAgentOrchestrator(llm_client=fake_client, parallel_workers=True)

        with patch("multi_agent.pdf_parser.parse", return_value=fake_doc):
            state = orchestrator.run("Đánh giá báo cáo kỹ thuật sample.pdf")

        self.assertEqual(detect_response_language("review it sample.pdf"), "English")
        self.assertEqual(detect_response_language("đánh giá báo cáo sample.pdf"), "Vietnamese")
        self.assertEqual(detect_response_language("hãy review bằng tiếng anh sample.pdf"), "English")
        self.assertEqual(detect_response_language("review sample.pdf in Vietnamese"), "Vietnamese")

        self.assertEqual(state.selected_skill_name, "technical-report-reviewer")
        self.assertEqual(state.response_language, "Vietnamese")
        self.assertIn("sample.pdf", state.parsed_docs)
        self.assertIn("RAG", state.glossary.entries)
        self.assertTrue(state.terminology_report)
        self.assertIn("LLM results in Table 1.", state.technical_report)
        self.assertNotIn("This text does not exist anywhere.", state.technical_report)
        self.assertIn("Decision Consistency Warning", state.final_report)
        self.assertEqual(len(state.execution_trace), 6)

    def test_tool_session_cache_and_deduplication(self):
        cache = ToolSessionCache()
        key1 = ToolSessionCache.canonical_key(
            "read_pdf_section", {"file_path": "'sample.pdf'", "section_ids": ["S2", "S1"]}
        )
        key2 = ToolSessionCache.canonical_key(
            "read_pdf_section", {"file_path": "sample.pdf", "section_ids": ["S1", "S2"], "engine": "auto"}
        )
        self.assertEqual(key1, key2)

        with patch("agent.search_pdf_content", return_value="Found Table 1 on page 2") as mock_search:
            agent1_seen = set()
            r1 = execute_pdf_tool(
                "search_pdf_content",
                {"file_path": "sample.pdf", "query": "  Table   1 "},
                cache=cache,
                seen_keys=agent1_seen,
            )
            r2 = execute_pdf_tool(
                "search_pdf_content",
                {"file_path": "sample.pdf", "query": "table 1"},
                cache=cache,
                seen_keys=agent1_seen,
            )
            agent2_seen = set()
            r3 = execute_pdf_tool(
                "search_pdf_content",
                {"file_path": "sample.pdf", "query": "Table 1"},
                cache=cache,
                seen_keys=agent2_seen,
            )

        self.assertEqual(mock_search.call_count, 1)
        self.assertEqual(r1, "Found Table 1 on page 2")
        self.assertTrue(r2.startswith("[Deduplicated]"))
        self.assertEqual(r3, "Found Table 1 on page 2")
        self.assertEqual(cache.dedup_hits, 1)
        self.assertEqual(cache.cache_hits, 1)

    def test_extract_multiformat_paths(self):
        prompt = "Review docs/report.docx, paper.tex, and notes.md"
        self.assertEqual(extract_pdf_paths(prompt), ["docs/report.docx", "paper.tex", "notes.md"])

    def test_parse_markdown_latex_and_docx(self):
        parser = StructureAwarePDFParser(cache_dir=None)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            # 1. Markdown
            md_path = tmp / "report.md"
            md_path.write_text(
                "# 1. Introduction\nCode at https://github.com/org/repo.\n\n"
                "| Metric | Score |\n| --- | --- |\n| F1 | 0.91 |\n\n"
                "Loss is $L = x + y$.\n",
                encoding="utf-8",
            )
            md_doc = parser.parse(md_path)
            self.assertEqual(md_doc.engine, "markdown")
            self.assertEqual(md_doc.table_count, 1)
            self.assertGreaterEqual(md_doc.formula_count, 1)
            self.assertIn("https://github.com/org/repo", md_doc.repo_urls)

            # 2. LaTeX
            tex_path = tmp / "paper.tex"
            tex_path.write_text(
                "% comment line\n"
                "\\section{Introduction}\nWe propose X.\n"
                "\\subsection{Results}\n"
                "\\begin{tabular}{cc} A & B \\\\ \\end{tabular}\n"
                "$$E = mc^2$$\n",
                encoding="utf-8",
            )
            tex_doc = parser.parse(tex_path)
            self.assertEqual(tex_doc.engine, "latex")
            self.assertEqual(tex_doc.table_count, 1)
            self.assertGreaterEqual(tex_doc.formula_count, 1)
            self.assertTrue(any("Introduction" in s.title for s in tex_doc.sections))
            self.assertNotIn("comment line", "\n".join(tex_doc.pages))

            # 3. DOCX (minimal valid OOXML package)
            docx_path = tmp / "thesis.docx"
            doc_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>"
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>1. Overview</w:t></w:r></w:p>'
                "<w:p><w:r><w:t>System architecture details.</w:t></w:r></w:p>"
                "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Model</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>Acc</w:t></w:r></w:p></w:tc></w:tr>"
                "<w:tr><w:tc><w:p><w:r><w:t>Base</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>95%</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                "</w:body></w:document>"
            )
            with zipfile.ZipFile(docx_path, "w") as zf:
                zf.writestr("word/document.xml", doc_xml)

            docx_doc = parser.parse(docx_path)
            self.assertIn(docx_doc.engine, ("docx-xml", "python-docx"))
            self.assertEqual(docx_doc.table_count, 1)
            self.assertTrue(any("Overview" in s.title for s in docx_doc.sections))
            self.assertIn("System architecture details.", "\n".join(docx_doc.pages))

    def test_orchestrator_aborts_when_parsed_pages_empty(self):
        empty_doc = ParsedDocument(
            file_path="empty.pdf",
            file_name="empty.pdf",
            engine="pypdf",
            total_pages=0,
            parsed_pages=0,
            pages=[],
        )
        fake_client = FakeClient()
        orchestrator = MultiAgentOrchestrator(llm_client=fake_client, parallel_workers=True)

        with patch("multi_agent.pdf_parser.parse", return_value=empty_doc):
            state = orchestrator.run("review it empty.pdf")

        self.assertTrue(state.final_report.startswith("File read error"))
        self.assertEqual(len(fake_client.chat.completions.calls), 0)

    def test_verify_technical_quotes_filters_unmatched(self):
        doc = ParsedDocument(
            file_path="a.pdf",
            file_name="a.pdf",
            engine="pypdf",
            total_pages=1,
            parsed_pages=1,
            pages=["The proposed model achieves 92.5% accuracy on Dataset X."],
        )
        raw = (
            "### Technical Findings\n"
            '- Valid finding (Page 1). Quote: "achieves 92.5% accuracy on Dataset X"\n'
            '- Unmatched quote finding. Quote: "achieves 99.9% accuracy on Dataset Y"\n'
            "- Finding without any quote at all.\n"
        )
        filtered, removed = verify_technical_quotes(raw, {"a.pdf": doc})
        self.assertEqual(removed, 2)
        self.assertIn("achieves 92.5% accuracy on Dataset X", filtered)
        self.assertNotIn("Dataset Y", filtered)
        self.assertNotIn("without any quote", filtered)

    def test_long_document_over_100_pages_and_section_truncation(self):
        parser = StructureAwarePDFParser(cache_dir=None)
        self.assertGreaterEqual(parser.default_max_pages, 300)

        with tempfile.TemporaryDirectory() as tmpdir:
            md_path = Path(tmpdir) / "long_report.md"
            # Build a 120-page document using explicit pagebreak markers
            pages_md = [
                f"# Section {i}\nContent for page {i}. " + ("word " * 120)
                for i in range(1, 121)
            ]
            md_path.write_text("\n<!-- pagebreak -->\n".join(pages_md), encoding="utf-8")

            doc = parser.parse(md_path)
            self.assertEqual(doc.total_pages, 120)
            self.assertEqual(doc.parsed_pages, 120)

            # Reading a small page slice works cleanly without truncation
            small_slice = parser.get_sections_content(doc, page_start=105, page_end=107)
            self.assertIn("TRANG 105", small_slice)
            self.assertIn("TRANG 107", small_slice)
            self.assertNotIn("OUTPUT TRUNCATED", small_slice)

            # Reading all 120 pages at once is safely capped to protect the LLM context window
            huge_read = parser.get_sections_content(doc, max_chars=4000)
            self.assertIn("OUTPUT TRUNCATED", huge_read)

    def test_tcvn_5707_only_checked_for_vietnamese_input_document(self):
        en_doc = ParsedDocument(
            file_path="en.pdf",
            file_name="en.pdf",
            engine="pypdf",
            total_pages=1,
            parsed_pages=1,
            pages=["By Trần Bình. This paper proposes a lightweight vision transformer for edge devices."],
        )
        vi_doc = ParsedDocument(
            file_path="vi.pdf",
            file_name="vi.pdf",
            engine="pypdf",
            total_pages=1,
            parsed_pages=1,
            pages=["Báo cáo này trình bày phương pháp phân loại ảnh y tế sử dụng mạng nơ-ron tích chập."],
        )
        self.assertFalse(is_vietnamese_document({"en.pdf": en_doc}))
        self.assertTrue(is_vietnamese_document({"vi.pdf": vi_doc}))

        # English paper requested in Vietnamese -> must NOT check TCVN 5707:2007
        en_client = FakeClient()
        en_state = SharedState(
            user_prompt="Đánh giá en.pdf",
            response_language="Vietnamese",
            parsed_docs={"en.pdf": en_doc},
        )
        TerminologyStyleAgent(llm_client=en_client).run(en_state)
        en_sys = en_client.chat.completions.calls[0]["messages"][0]["content"]
        self.assertIn("Do NOT apply or check TCVN 5707:2007", en_sys)

        # Vietnamese paper -> MUST check TCVN 5707:2007
        vi_client = FakeClient()
        vi_state = SharedState(
            user_prompt="Review vi.pdf in English",
            response_language="English",
            parsed_docs={"vi.pdf": vi_doc},
        )
        TerminologyStyleAgent(llm_client=vi_client).run(vi_state)
        vi_sys = vi_client.chat.completions.calls[0]["messages"][0]["content"]
        self.assertIn("check TCVN 5707:2007 formatting rules", vi_sys)

    def test_content_vs_presentation_issue_decision_consistency(self):
        # 1. Presentation/Style issues only + Minor Revision -> valid (no warning)
        style_only_minor = (
            "### 1. Executive Summary & Final Recommendation\n**Final Recommendation:** Minor Revision\n\n"
            "### 3. Content/Methodology Issues\nNone\n\n"
            "### 4. Presentation/Style Issues\n- Typo in Section 2.\n- Undefined acronym XYZ.\n"
        )
        self.assertEqual(check_decision_consistency(style_only_minor), [])

        # 2. Presentation/Style issues only + Major Revision -> warning (style cannot trigger Major Revision)
        style_only_major = (
            "### 1. Executive Summary & Final Recommendation\n**Final Recommendation:** Major Revision\n\n"
            "### 3. Content/Methodology Issues\nNone\n\n"
            "### 4. Presentation/Style Issues\n- Formatting error in Table 1.\n"
        )
        self.assertTrue(check_decision_consistency(style_only_major))

        # 3. Minor Content issues only + Minor Revision -> valid (no warning)
        minor_content = (
            "### 1. Executive Summary & Final Recommendation\n**Final Recommendation:** Minor Revision\n\n"
            "### 3. Content/Methodology Issues\n- [Minor] Could clarify hyperparameter sensitivity.\n\n"
            "### 4. Presentation/Style Issues\n- Minor typo.\n"
        )
        self.assertEqual(check_decision_consistency(minor_content), [])

        # 4. Severe Content issue + Minor Revision -> warning (must be Major Revision)
        severe_content_under_rated = (
            "### 1. Executive Summary & Final Recommendation\n**Final Recommendation:** Minor Revision\n\n"
            "### 3. Content/Methodology Issues\n- [Severe] Data leakage between train and test splits.\n"
        )
        self.assertTrue(check_decision_consistency(severe_content_under_rated))

    def test_compact_messages_for_context_preserves_recent_tools(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
            {"role": "tool", "tool_call_id": "1", "content": "OLD_1 " * 400},
            {"role": "tool", "tool_call_id": "2", "content": "OLD_2 " * 400},
            {"role": "tool", "tool_call_id": "3", "content": "RECENT " * 200},
        ]
        compacted = compact_messages_for_context(msgs, max_context_chars=2500, keep_recent_tools=1)
        self.assertEqual(compacted[0]["content"], "sys")
        self.assertEqual(compacted[1]["content"], "usr")
        self.assertIn("Earlier tool output trimmed", compacted[2]["content"])
        self.assertIn("Earlier tool output trimmed", compacted[3]["content"])
        self.assertEqual(compacted[4]["content"], "RECENT " * 200)


if __name__ == "__main__":
    unittest.main()
