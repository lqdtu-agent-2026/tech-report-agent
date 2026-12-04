import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent import (
    DEFAULT_PARSER_ENGINE,
    MODEL,
    SHARED_GUARDRAILS,
    ToolSessionCache,
    VIETNAMESE_DIACRITICS_RE,
    build_pdf_tools,
    check_decision_consistency,
    client as default_client,
    compact_messages_for_context,
    detect_response_language,
    discover_skills,
    execute_pdf_tool,
    pdf_parser,
)
from structure_parser import ParsedDocument


DOC_EXT_PATTERN = r"(?:pdf|docx|tex|latex|md|markdown)"
PDF_PATH_RE = re.compile(
    rf"""(?:"([^"]+\.{DOC_EXT_PATTERN})"|'([^']+\.{DOC_EXT_PATTERN})'|((?:[^\s"'<>\\]|\\.)+\.{DOC_EXT_PATTERN}))""",
    re.IGNORECASE,
)
UNQUOTED_SPACE_PATH_RE = re.compile(
    rf"""((?:~|\.\.?|/)[^\n"'<>]*?\.{DOC_EXT_PATTERN})""",
    re.IGNORECASE,
)
ACRONYM_DEF_RE = re.compile(
    r"\b([A-Za-zÀ-ỹ][A-Za-zÀ-ỹ0-9\s\-]{3,60}?)\s*\(([A-Z][A-Z0-9\-]{1,12})\)"
)
ACRONYM_TOKEN_RE = re.compile(r"\b([A-Z][A-Z0-9\-]{1,12})\b")
COMMON_NON_GLOSSARY = {
    "PDF",
    "TOC",
    "URL",
    "HTTP",
    "HTTPS",
    "API",
    "CLI",
    "TRANG",
    "PAGE",
    "FIG",
    "TABLE",
    "SECTION",
    "APPENDIX",
    "II",
    "III",
    "IV",
    "VI",
    "VII",
    "VIII",
    "IX",
    "XI",
    "XII",
}

# Standard CS/AI/Hardware acronyms that do NOT require inline expansion in technical papers
STANDARD_CS_AI_ALLOWLIST = {
    "RGB",
    "BGR",
    "HSV",
    "GPU",
    "CPU",
    "RAM",
    "VRAM",
    "TPU",
    "NPU",
    "IEEE",
    "ACM",
    "ARM",
    "INT8",
    "FP16",
    "FP32",
    "BF16",
    "FLOPS",
    "GFLOPS",
    "MFLOPS",
    "FPS",
    "ADAM",
    "ADAMW",
    "SGD",
    "RELU",
    "GELU",
    "SILU",
    "SOFTMAX",
    "CNN",
    "RNN",
    "MLP",
    "LSTM",
    "VIT",
    "F1",
    "F1-SCORE",
    "AUC",
    "ROC",
    "IOU",
    "MAP",
    "PSNR",
    "SSIM",
    "MAE",
    "MSE",
    "RMSE",
    "LR",
    "ONNX",
    "CUDA",
    "IOT",
    "LLM",
}


@dataclass
class GlossaryEntry:
    """Tracks a technical term or acronym across the entire document."""

    term: str
    definition: Optional[str] = None
    first_seen_page: int = 1
    pages: List[int] = field(default_factory=list)
    occurrences: int = 0


class GlossaryMemory:
    """Global Glossary Memory shared across all agents to verify term consistency."""

    def __init__(self) -> None:
        self.entries: Dict[str, GlossaryEntry] = {}

    def seed_from_document(self, doc: ParsedDocument) -> None:
        """Extract acronyms, explicit definitions, and page occurrences from parsed pages."""
        for page_idx, page_text in enumerate(doc.pages, start=1):
            for match in ACRONYM_DEF_RE.finditer(page_text):
                definition = " ".join(match.group(1).split())
                term = match.group(2).strip()
                if term in COMMON_NON_GLOSSARY:
                    continue
                entry = self.entries.get(term)
                if entry is None:
                    self.entries[term] = GlossaryEntry(
                        term=term,
                        definition=definition,
                        first_seen_page=page_idx,
                        pages=[page_idx],
                        occurrences=0,
                    )
                elif not entry.definition:
                    entry.definition = definition

            for match in ACRONYM_TOKEN_RE.finditer(page_text):
                term = match.group(1)
                if term in COMMON_NON_GLOSSARY or len(term) < 2:
                    continue
                entry = self.entries.get(term)
                if entry is None:
                    entry = GlossaryEntry(
                        term=term,
                        definition=None,
                        first_seen_page=page_idx,
                        pages=[],
                        occurrences=0,
                    )
                    self.entries[term] = entry
                entry.occurrences += 1
                if page_idx not in entry.pages:
                    entry.pages.append(page_idx)

    def undefined_acronyms(self, min_occurrences: int = 2) -> List[GlossaryEntry]:
        """Return domain-specific acronyms used repeatedly without an explicit inline definition."""
        return [
            e
            for e in self.entries.values()
            if e.definition is None
            and e.occurrences >= min_occurrences
            and e.term.upper() not in STANDARD_CS_AI_ALLOWLIST
        ]

    def to_prompt_context(self, max_items: int = 40) -> str:
        """Render a compact summary of the global glossary for downstream agents."""
        if not self.entries:
            return "No terminology/acronyms extracted from the document."

        sorted_entries = sorted(
            self.entries.values(),
            key=lambda e: (-e.occurrences, e.first_seen_page, e.term),
        )[:max_items]

        lines = []
        for e in sorted_entries:
            def_str = e.definition if e.definition else "NO EXPLICIT DEFINITION FOUND"
            pages_preview = ", ".join(str(p) for p in e.pages[:6])
            if len(e.pages) > 6:
                pages_preview += f", ... (+{len(e.pages) - 6})"
            lines.append(
                f"- **{e.term}** ({e.occurrences}x, first page: {e.first_seen_page}, "
                f"pages: [{pages_preview}]): {def_str}"
            )
        return "\n".join(lines)


@dataclass
class SharedState:
    """Shared state passed across all specialized agents in the workflow."""

    user_prompt: str
    response_language: str = "English"
    file_paths: List[str] = field(default_factory=list)
    parsed_docs: Dict[str, ParsedDocument] = field(default_factory=dict)
    structure_overviews: Dict[str, str] = field(default_factory=dict)
    selected_skill_name: str = ""
    skill_instructions: str = ""
    glossary: GlossaryMemory = field(default_factory=GlossaryMemory)
    tool_cache: ToolSessionCache = field(default_factory=ToolSessionCache)
    terminology_report: str = ""
    technical_report: str = ""
    final_report: str = ""
    execution_trace: List[str] = field(default_factory=list)


def extract_pdf_paths(user_prompt: str) -> List[str]:
    """Extract and normalize local PDF file paths from user prompt using pathlib.Path."""
    paths: List[str] = []
    for match in PDF_PATH_RE.finditer(user_prompt):
        candidate = next((g for g in match.groups() if g), "").strip()
        if not candidate:
            continue
        raw = candidate[1:-1] if (
            (candidate.startswith('"') and candidate.endswith('"'))
            or (candidate.startswith("'") and candidate.endswith("'"))
        ) else candidate
        normalized = str(Path(raw.replace("\\ ", " ")).expanduser())
        if normalized not in paths:
            paths.append(normalized)

    # Fallback: if an extracted path doesn't exist, check for unquoted paths containing spaces
    resolved_paths: List[str] = []
    for p in paths:
        if Path(p).is_file():
            resolved_paths.append(p)
        else:
            matched_existing = None
            for m in UNQUOTED_SPACE_PATH_RE.finditer(user_prompt):
                candidate = str(Path(m.group(1).strip().replace("\\ ", " ")).expanduser())
                if Path(candidate).is_file():
                    matched_existing = candidate
                    break
            resolved_paths.append(matched_existing or p)

    # Deduplicate while preserving order
    return list(dict.fromkeys(resolved_paths))


def _normalize_ws(text: str) -> str:
    """Collapse all whitespace sequences into single spaces for resilient substring matching."""
    return " ".join(text.split())


QUOTE_EXTRACT_RE = re.compile(r'["“]([^"”\n]{10,})["”]')
BULLET_START_RE = re.compile(r"^\s*(?:[-*]|\d+\.)\s+")


def verify_technical_quotes(
    report: str, parsed_docs: Dict[str, ParsedDocument]
) -> Tuple[str, int]:
    """Keep only technical bullet findings backed by an exact verbatim quote in parsed_pages."""
    if not report or not parsed_docs:
        return report, 0

    corpus = _normalize_ws(
        "\n".join(page for doc in parsed_docs.values() for page in doc.pages if page)
    )
    if not corpus:
        return report, 0

    lines = report.splitlines()
    kept_lines: List[str] = []
    removed_count = 0
    i = 0

    while i < len(lines):
        line = lines[i]
        if BULLET_START_RE.match(line):
            block = [line]
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip():
                    break
                if nxt.startswith(("  ", "\t")) or (
                    not BULLET_START_RE.match(nxt) and not nxt.lstrip().startswith("#")
                ):
                    block.append(nxt)
                    j += 1
                else:
                    break

            block_text = "\n".join(block)
            quotes = QUOTE_EXTRACT_RE.findall(block_text)
            has_valid_quote = any(_normalize_ws(q) in corpus for q in quotes)

            if has_valid_quote:
                kept_lines.extend(block)
            else:
                removed_count += 1
            i = j
        else:
            kept_lines.append(line)
            i += 1

    return "\n".join(kept_lines).strip(), removed_count


def is_vietnamese_document(parsed_docs: Dict[str, ParsedDocument], min_diacritics: int = 15) -> bool:
    """Detect whether the input document itself is written in Vietnamese."""
    if not parsed_docs:
        return False
    sample_chunks: List[str] = []
    total_len = 0
    for doc in parsed_docs.values():
        for page in doc.pages[:5]:
            if not page:
                continue
            sample_chunks.append(page)
            total_len += len(page)
            if total_len >= 12000:
                break
        if total_len >= 12000:
            break
    sample = "\n".join(sample_chunks)
    return len(VIETNAMESE_DIACRITICS_RE.findall(sample)) >= min_diacritics


def _language_directive(language: str) -> str:
    """Return a strict output language instruction for worker and critic agents."""
    return (
        f"CRITICAL OUTPUT LANGUAGE REQUIREMENT: You MUST write 100% of your output "
        f"(all headings, analysis, bullets, and edit suggestions) strictly in **{language}**."
    )


class BaseWorkerAgent:
    """Base class for LLM-backed specialized agents with optional tool-calling loop."""

    role_name: str = "WorkerAgent"

    def __init__(
        self,
        llm_client: Any = None,
        model: str = MODEL,
        max_steps: int = 8,
    ) -> None:
        self.client = llm_client or default_client
        self.model = model
        self.max_steps = max_steps

    def run_chat(
        self,
        system_prompt: str,
        user_content: str,
        tools: Optional[List[Dict[str, Any]]] = None,
        skills: Optional[Dict[str, Any]] = None,
        tool_cache: Optional[ToolSessionCache] = None,
    ) -> str:
        """Execute an OpenAI-compatible chat/tool-calling loop."""
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        seen_keys: set[str] = set()

        for _ in range(self.max_steps):
            kwargs: Dict[str, Any] = {
                "model": self.model,
                "messages": compact_messages_for_context(messages),
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = "auto"

            response = self.client.chat.completions.create(**kwargs)
            msg = response.choices[0].message

            if not getattr(msg, "tool_calls", None):
                return msg.content or ""

            messages.append(msg)
            for tool_call in msg.tool_calls:
                func_name = tool_call.function.name
                args = json.loads(tool_call.function.arguments or "{}")
                tool_result = execute_pdf_tool(
                    func_name,
                    args,
                    skills=skills,
                    agent_label=self.role_name,
                    cache=tool_cache,
                    seen_keys=seen_keys,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": tool_result,
                    }
                )

        return f"[{self.role_name}] Reached the maximum limit of {self.max_steps} processing steps."


class ParserRouterAgent(BaseWorkerAgent):
    """Agent 1: Parses PDF structure, seeds Global Glossary Memory, and routes to the best Skill."""

    role_name = "ParserRouterAgent"

    def _select_skill_fallback(self, prompt: str, overview: str, skills: Dict[str, Any]) -> str:
        """Deterministic keyword-based skill routing fallback."""
        combined = f"{prompt}\n{overview}".lower()
        keyword_map = [
            ("technical-report-reviewer", ["technical report", "whitepaper", "báo cáo kỹ thuật", "srs", "sad", "nckh"]),
            ("methodological-paper-reviewer", ["methodology", "protocol", "architecture", "algorithm", "phương pháp"]),
            ("systematic-review-reviewer", ["systematic review", "meta-analysis", "prisma"]),
            ("narrative-review-reviewer", ["survey", "narrative review", "literature review", "tổng quan"]),
            ("dataset-benchmark-reviewer", ["dataset", "benchmark", "corpus"]),
            ("case-study-reviewer", ["case study", "nghiên cứu tình huống"]),
            ("theoretical-paper-reviewer", ["theorem", "proof", "formal", "định lý"]),
            ("short-communication-reviewer", ["short communication", "brief report", "letter"]),
            ("empirical-paper-review", ["abstract", "experiments", "ablation", "results"]),
        ]
        for skill_name, keywords in keyword_map:
            if skill_name in skills and any(kw in combined for kw in keywords):
                return skill_name
        return "technical-report-reviewer" if "technical-report-reviewer" in skills else next(iter(skills), "")

    def select_skill(self, prompt: str, overview: str, skills: Dict[str, Any]) -> str:
        """Select the most appropriate evaluation skill using LLM with deterministic fallback."""
        if not skills:
            return ""

        skill_list = "\n".join(
            f"- {name}: {data['description']}" for name, data in skills.items()
        )
        router_prompt = (
            "You are the Router Agent. Based on the user's request and the document structure overview, "
            "return ONLY ONE exact skill name from the list below (no extra explanation):\n"
            f"{skill_list}"
        )
        user_msg = f"User request: {prompt}\n\nDocument structure overview:\n{overview[:2500]}"
        try:
            chosen = self.run_chat(router_prompt, user_msg, tools=None).strip()
            for name in skills:
                if name == chosen or name in chosen:
                    return name
        except Exception:
            pass
        return self._select_skill_fallback(prompt, overview, skills)

    def run(self, state: SharedState, skills: Dict[str, Any], engine: Optional[str] = None) -> SharedState:
        """Parse all PDFs in prompt, populate glossary memory, and select domain skill."""
        state.file_paths = extract_pdf_paths(state.user_prompt)
        selected_engine = engine or DEFAULT_PARSER_ENGINE

        for path in state.file_paths:
            print(f"[{self.role_name}] Parsing document structure ({selected_engine}): {path}...")
            try:
                doc = pdf_parser.parse(path, engine=selected_engine)
                state.parsed_docs[path] = doc
                state.structure_overviews[path] = pdf_parser.format_structure_overview(doc)
                state.glossary.seed_from_document(doc)
            except Exception as exc:
                state.structure_overviews[path] = f"Error parsing document '{path}': {exc}"

        has_parsed_pages = any(
            page and page.strip()
            for doc in state.parsed_docs.values()
            for page in doc.pages
        )
        combined_overview = "\n\n".join(state.structure_overviews.values())
        if skills and has_parsed_pages:
            chosen = self.select_skill(state.user_prompt, combined_overview, skills)
            state.selected_skill_name = chosen
            if chosen in skills:
                state.skill_instructions = skills[chosen]["instructions"]

        state.execution_trace.append(
            f"{self.role_name}: parsed={len(state.parsed_docs)} file(s), "
            f"glossary_terms={len(state.glossary.entries)}, skill={state.selected_skill_name or 'none'}"
        )
        return state


class TerminologyStyleAgent(BaseWorkerAgent):
    """Agent 2: Checks terminology consistency, academic formatting (TCVN 5707:2007 for Vietnamese manuscripts), and proposes rewrites."""

    role_name = "TerminologyStyleAgent"

    def run(self, state: SharedState) -> str:
        """Audit terminology, formatting, and produce concrete Before -> After edit suggestions."""
        lang_rule = _language_directive(state.response_language)
        is_vn_doc = is_vietnamese_document(state.parsed_docs)
        formatting_rule = (
            "2. **Formatting & Academic Style (including TCVN 5707:2007):** The input document is in Vietnamese; "
            "check TCVN 5707:2007 formatting rules alongside section numbering, table/figure captions, citation format, and unclear or non-academic phrasing."
            if is_vn_doc
            else "2. **Formatting & Academic Style:** Check section numbering, table/figure captions, citation format, and unclear or non-academic phrasing. "
            "Do NOT apply or check TCVN 5707:2007 because the input document is not in Vietnamese."
        )
        system_prompt = f"""{lang_rule}

You are the **Terminology & Style Agent** in a Multi-Agent technical report review system.
Your specialized responsibilities:
1. **Terminology Consistency (Global Glossary Check):** Using the provided Global Glossary Memory and cross-checking via `search_pdf_content` / `read_pdf_section`, identify:
   - Domain-specific or newly proposed acronyms/methods (e.g., `CIELAB`, `CLAHE`, `LGFF`, `SE`, `SRA`) used without an explicit definition on first occurrence.
   - Inconsistent term variants for the same concept (inconsistent capitalization, hyphenation, or mixed terminology).
   - **STRICT ALLOWLIST (DO NOT BE OVER-PEDANTIC):** NEVER require authors to define standard CS/AI/hardware terms or metrics on first use, including: `RGB`, `GPU`, `CPU`, `RAM`, `VRAM`, `IEEE`, `ARM`, `INT8`, `FP16`, `FP32`, `FLOPs`, `GFLOPS`, `FPS`, `Adam`, `AdamW`, `SGD`, `ReLU`, `Softmax`, `CNN`, `RNN`, `MLP`, `F1`, `F1-Score`, `AUC`, `ROC`, `IoU`, `lr`, `batch size`. Flagging these is strictly forbidden.
{formatting_rule}
3. **Actionable Edit Suggestions (Before -> After):** For each notable issue, provide a concrete rewrite:
   - **Location:** (Section / Page)
   - **Original (Before):** "..."
   - **Suggested Revision (After):** "..."
   - **Reason:** ...

Respond strictly in **{state.response_language}**. Never fabricate numbers or cite content outside `parsed_pages`.

{SHARED_GUARDRAILS}"""

        overviews = "\n\n".join(state.structure_overviews.values()) or "No PDF file provided."
        undefined = state.glossary.undefined_acronyms()
        undefined_note = (
            ", ".join(f"{e.term} ({e.occurrences}x)" for e in undefined[:15])
            if undefined
            else "No repeatedly undefined acronyms detected."
        )

        user_content = (
            f"User request: {state.user_prompt}\n\n"
            f"=== DOCUMENT STRUCTURE OVERVIEW ===\n{overviews}\n\n"
            f"=== GLOBAL GLOSSARY MEMORY ===\n{state.glossary.to_prompt_context()}\n\n"
            f"=== UNDEFINED ACRONYMS TO VERIFY ===\n{undefined_note}\n\n"
            "Selectively read key sections (Introduction, Methodology, Conclusion) with `read_pdf_section` "
            "(for 100+ page documents, read in batches of 2–4 sections or 10–15 pages per call) "
            "or verify terms with `search_pdf_content`, then output your terminology, formatting, and edit-suggestion report."
        )

        tools = build_pdf_tools(skills=None, include_inspect=False, include_load_skill=False) if state.parsed_docs else None
        result = self.run_chat(system_prompt, user_content, tools=tools, tool_cache=state.tool_cache)
        state.terminology_report = result
        state.execution_trace.append(f"{self.role_name}: completed ({len(result)} chars)")
        return result


class TechnicalLogicAgent(BaseWorkerAgent):
    """Agent 3: Performs Claim-to-Evidence verification, 7-pillar scoring, and Red Flag detection."""

    role_name = "TechnicalLogicAgent"

    def run(self, state: SharedState) -> str:
        """Audit technical soundness, experimental evidence, and domain rubric compliance."""
        skill_section = (
            f"=== DOMAIN RUBRIC (SKILL: {state.selected_skill_name}) ===\n{state.skill_instructions}"
            if state.skill_instructions
            else "No specific skill loaded; apply standard 7-pillar scientific & technical evaluation criteria."
        )

        lang_rule = _language_directive(state.response_language)
        system_prompt = f"""{lang_rule}

You are the **Technical Logic & Evidence Agent** in a Multi-Agent technical report review system.
Your specialized responsibilities:
1. **Claim-to-Evidence Verification (STRICT VERBATIM QUOTE REQUIRED):** Use `read_pdf_section` and `search_pdf_content` to deeply inspect Methodology, Experiments, Tables, Formulas, and Limitations. Every single technical finding or bullet MUST include:
   - Exact coordinates (Section, Page, Table, Figure)
   - An **exact verbatim quote** (`"..."`, at least 10 characters) copied directly from the extracted document text (`parsed_pages`). Any finding without a verbatim quote matching `parsed_pages` will be automatically discarded.
2. **Scoring & Red Flag Screening:** Strictly apply the audit protocol and 7-pillar scoring scale (1.0–5.0) in the assigned Skill.
3. **Technical Edit Suggestions:** Specify which experiments, analyses, tables, or arguments should be added or revised to improve credibility, grounded in an exact quote from the manuscript.

{skill_section}

{SHARED_GUARDRAILS}"""

        overviews = "\n\n".join(state.structure_overviews.values()) or "No PDF file provided."
        user_content = (
            f"User request: {state.user_prompt}\n\n"
            f"=== DOCUMENT STRUCTURE OVERVIEW ===\n{overviews}\n\n"
            "Read the core sections using `read_pdf_section` / `search_pdf_content` "
            "(for 100+ page documents, read in batches of 2–4 sections or 10–15 pages per call) "
            "and perform a rigorous technical audit."
        )

        tools = build_pdf_tools(skills=None, include_inspect=False, include_load_skill=False) if state.parsed_docs else None
        raw_result = self.run_chat(system_prompt, user_content, tools=tools, tool_cache=state.tool_cache)
        filtered_result, removed_count = verify_technical_quotes(raw_result, state.parsed_docs)
        state.technical_report = filtered_result
        state.execution_trace.append(
            f"{self.role_name}: completed ({len(filtered_result)} chars, unverified_removed={removed_count})"
        )
        return filtered_result


class CriticAgent(BaseWorkerAgent):
    """Agent 4: Synthesizes, deduplicates, enforces guardrails & decision consistency, and formats final output."""

    role_name = "CriticAgent"

    def run(self, state: SharedState) -> str:
        """Merge agent reports into a consistent, actionable final review."""
        lang_rule = _language_directive(state.response_language)
        system_prompt = f"""{lang_rule}

You are the **Critic & Synthesis Agent** — the final reviewer in the Multi-Agent system.
Your responsibilities:
1. Synthesize the reports from **Terminology & Style Agent** and **Technical Logic & Evidence Agent**, removing duplicates and contradictions.
2. **OCR, Scope & Efficiency Calibration:**
   - Any suspected PDF font/OCR extraction artifacts or page-cutoff omissions (`parsed_pages`) MUST go ONLY under **Scope / Extraction Notes**, NEVER under **Content/Methodology Issues** or **Actionable Edit Suggestions**.
   - **Lightweight / Real-Time Latency Nuance:** Do NOT escalate small latency differences (e.g., 14.2 ms vs. 12.8 ms, ~70 FPS on edge devices) into a `[Severe]` Content/Methodology issue or "contradiction to lightweight" when the model delivers substantially higher accuracy while remaining well within real-time throughput (>= 30 FPS).
3. **Content-Driven Decision Consistency:**
   - Classify every issue into either **Content/Methodology Issues** (logic, methodology, experiments, data/metrics) or **Presentation/Style Issues** (spelling, acronyms, formatting, phrasing).
   - **ONLY `[Severe]` Content/Methodology Issues** may trigger `Major Revision` (or `Credible with Major Caveats` / `Reject`).
   - If there are only **Presentation/Style Issues** or `[Minor]` Content/Methodology issues, Final Recommendation MUST be `Minor Revision` or `Accept` / `Credible` — never `Major Revision`.
4. **Standard Output Structure (strictly in {state.response_language}):**
   - **1. Executive Summary & Final Recommendation**
   - **2. 7-Pillar Evaluation Matrix** (if scoring data is available)
   - **3. Content/Methodology Issues** (clear bullet list tagged `[Severe]` or `[Minor]`, or `None`)
   - **4. Presentation/Style Issues** (spelling, acronyms, formatting; clear bullet list or `None`)
   - **5. Actionable Edit Suggestions (Before -> Suggested Revision)**
   - **6. Global Glossary Consistency Summary**
   - **7. Scope / Extraction Notes**

Never mention internal tool names or internal sub-agent names in the final report; phrase everything naturally.

{SHARED_GUARDRAILS}"""

        overviews = "\n\n".join(state.structure_overviews.values()) or "No PDF file provided."
        user_content = (
            f"Original user request: {state.user_prompt}\n\n"
            f"=== DOCUMENT OVERVIEW ===\n{overviews}\n\n"
            f"=== TERMINOLOGY & STYLE AGENT REPORT ===\n{state.terminology_report}\n\n"
            f"=== TECHNICAL LOGIC AGENT REPORT ===\n{state.technical_report}\n\n"
            "Synthesize, verify consistency, and produce the complete final review and actionable edit suggestions."
        )

        final = self.run_chat(system_prompt, user_content, tools=None)
        consistency_warnings = check_decision_consistency(final)
        if consistency_warnings:
            bullet_list = "\n".join(f"- {w}" for w in consistency_warnings)
            final += f"\n\n> **[Decision Consistency Warning]**\n{bullet_list}"

        state.final_report = final
        state.execution_trace.append(f"{self.role_name}: completed ({len(final)} chars)")
        return final


class MultiAgentOrchestrator:
    """Coordinates ParserRouter -> Parallel(TerminologyStyle, TechnicalLogic) -> Critic."""

    def __init__(
        self,
        llm_client: Any = None,
        model: str = MODEL,
        skills_dir: str = "skills",
        parallel_workers: bool = True,
    ) -> None:
        self.skills = discover_skills(skills_dir)
        self.parallel_workers = parallel_workers
        self.parser_router = ParserRouterAgent(llm_client=llm_client, model=model, max_steps=2)
        self.terminology_agent = TerminologyStyleAgent(llm_client=llm_client, model=model, max_steps=16)
        self.technical_agent = TechnicalLogicAgent(llm_client=llm_client, model=model, max_steps=20)
        self.critic_agent = CriticAgent(llm_client=llm_client, model=model, max_steps=2)

    def run(self, user_prompt: str, engine: Optional[str] = None) -> SharedState:
        """Execute the full Multi-Agent pipeline and return the populated SharedState."""
        response_language = detect_response_language(user_prompt)
        state = SharedState(user_prompt=user_prompt, response_language=response_language)
        state.execution_trace.append(f"LanguageDetector: target={response_language}")

        # Stage 1: Parse structure, build Global Glossary Memory, and route Skill
        self.parser_router.run(state, skills=self.skills, engine=engine)

        # Guardrail: Abort before calling any LLM agent if no readable pages were parsed
        parsed_pages = [
            page
            for doc in state.parsed_docs.values()
            for page in doc.pages
            if page and page.strip()
        ]
        if not parsed_pages:
            detail = "; ".join(state.structure_overviews.values()).strip()
            state.final_report = f"File read error: {detail}" if detail else "File read error"
            state.execution_trace.append("Guardrail: empty parsed_pages -> aborted before LLM agents")
            return state

        # Stage 2: Run Terminology & Style Agent and Technical Logic Agent
        if self.parallel_workers:
            with ThreadPoolExecutor(max_workers=2) as executor:
                term_future = executor.submit(self.terminology_agent.run, state)
                tech_future = executor.submit(self.technical_agent.run, state)
                term_future.result()
                tech_future.result()
        else:
            self.terminology_agent.run(state)
            self.technical_agent.run(state)

        # Stage 3: Critic synthesis & consistency verification
        self.critic_agent.run(state)
        state.execution_trace.append(
            f"ToolSessionCache: cache_hits={state.tool_cache.cache_hits}, dedup_hits={state.tool_cache.dedup_hits}"
        )
        return state


def run_multi_agent(user_prompt: str, engine: Optional[str] = None) -> str:
    """Convenience entrypoint returning the final synthesized report string."""
    orchestrator = MultiAgentOrchestrator()
    state = orchestrator.run(user_prompt, engine=engine)
    return state.final_report


if __name__ == "__main__":
    print("=== Tech Report Multi-Agent System (Type 'exit' to quit) ===")
    print("Pipeline: ParserRouter -> [TerminologyStyle || TechnicalLogic] -> Critic\n")
    while True:
        user_input = input("You: ")
        if user_input.strip().lower() in ["exit", "quit"]:
            break
        if not user_input.strip():
            continue

        try:
            orchestrator = MultiAgentOrchestrator()
            final_state = orchestrator.run(user_input)
            print("\n--- Execution Trace ---")
            for step in final_state.execution_trace:
                print(f"  • {step}")
            print(f"\nMulti-Agent Report:\n{final_state.final_report}\n")
        except Exception as exc:
            print(f"\n[Error]: {exc}\n")
