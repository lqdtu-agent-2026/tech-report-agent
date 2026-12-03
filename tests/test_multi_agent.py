import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent import ToolSessionCache, detect_response_language, execute_pdf_tool
from multi_agent import (
    GlossaryMemory,
    MultiAgentOrchestrator,
    extract_pdf_paths,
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
                "### 3. Major Issues\n- Thiếu baseline so sánh ở Bảng 1 (Trang 2).\n"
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


if __name__ == "__main__":
    unittest.main()
