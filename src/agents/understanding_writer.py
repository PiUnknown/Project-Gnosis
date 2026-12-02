"""
Understanding Writer — Agent 7a (runs before Doc Generator)

Generates the six human-understanding sections that open onboarding.md:
  1. System Overview
  2. Architecture
  3. Execution Flow
  4. File Responsibilities
  5. File Relationships
  6. Key Functions

Design constraints:
  - Bounded LLM calls: at most 3 calls (one prompt per cluster of sections)
    regardless of repo size, keeping cost predictable.
  - Bounded input: each prompt is capped at MAX_PROMPT_CHARS (≈12 KB) so
    the call is fast even on large repos.
  - Fail-safe: every section falls back to a structured static summary
    when the LLM is unavailable, times out, or rate-limits. The report
    is never empty.
  - Logging: every call records tokens, latency, and success/failure to
    the standard Python logger.
  - README-aware: when state.readme_content is set, the first prompt
    includes it and the generated overview says so.
"""

import logging
import time
from pathlib import PurePosixPath
from typing import Optional

from src.state import ArchaeonState
from src.utils.nvidia_client import call_llm

logger = logging.getLogger(__name__)

# Hard cap on characters fed to any single LLM call.
MAX_PROMPT_CHARS = 12_000
# Hard cap on LLM output tokens for the understanding section.
MAX_OUTPUT_TOKENS = 1_200
# Temperature: low for factual prose, slight warmth to avoid repetition.
TEMPERATURE = 0.15
# Max files listed in file-responsibilities prompt.
MAX_FILES_IN_PROMPT = 40


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run(state: ArchaeonState) -> ArchaeonState:
    """
    Generate understanding sections and store them on state.

    Sets state.understanding_sections: dict with keys
      "system_overview", "architecture", "execution_flow",
      "file_responsibilities", "file_relationships", "key_functions"

    Each value is a Markdown string ready to embed in onboarding.md.
    """
    logger.info("[Understanding Writer] Starting")
    t0 = time.time()

    state.understanding_sections = {}

    # Gather the structured data we will pass to the LLM.
    context = _build_context(state)

    # Call 1: system overview + architecture + execution flow
    _call_overview(state, context)

    # Call 2: file responsibilities + file relationships
    _call_file_map(state, context)

    # Call 3: key functions
    _call_key_functions(state, context)

    elapsed = time.time() - t0
    logger.info(
        "[Understanding Writer] Done in %.1fs — sections: %s",
        elapsed,
        list(state.understanding_sections.keys()),
    )
    return state


# ---------------------------------------------------------------------------
# Context assembly (pure, no LLM)
# ---------------------------------------------------------------------------

def _build_context(state: ArchaeonState) -> dict:
    """
    Assemble a compact summary of the codebase from existing pipeline data.
    Everything here is deterministic (no LLM).
    """
    # Files sorted by in-degree (most imported first)
    in_deg = {}
    if state.dependency_graph:
        in_deg = dict(state.dependency_graph.in_degree())

    files_by_importance = sorted(
        state.complexity_scores.keys(),
        key=lambda p: (in_deg.get(p, 0), p),
        reverse=True,
    )[:MAX_FILES_IN_PROMPT]

    file_lines = []
    for fp in files_by_importance:
        cs = state.complexity_scores[fp]
        st = state.symbol_tables.get(fp)
        fns = []
        if st:
            fns = [f.name for f in (st.functions or []) if not getattr(f, "is_method", False)][:5]
        classes = []
        if st:
            classes = [c.name for c in (st.classes or [])][:3]

        short = _short(fp)
        risk = getattr(cs, "risk_level", "LOW")
        in_d = in_deg.get(fp, 0)
        fn_str = f"  functions: {', '.join(fns)}" if fns else ""
        cls_str = f"  classes: {', '.join(classes)}" if classes else ""
        dep_str = ""
        if state.dependency_graph:
            succs = list(state.dependency_graph.successors(fp))[:5]
            if succs:
                dep_str = f"  imports: {', '.join(_short(s) for s in succs)}"

        entry = f"- {short} [risk={risk}, in_degree={in_d}]"
        if fn_str:
            entry += f"\n{fn_str}"
        if cls_str:
            entry += f"\n{cls_str}"
        if dep_str:
            entry += f"\n{dep_str}"
        file_lines.append(entry)

    # Entry points: files with in_degree=0 and out_degree>0
    entry_points = []
    if state.dependency_graph:
        out_deg = dict(state.dependency_graph.out_degree())
        entry_points = [
            fp for fp, d in in_deg.items()
            if d == 0 and out_deg.get(fp, 0) > 0
        ]
        entry_points.sort(key=lambda p: out_deg.get(p, 0), reverse=True)
        entry_points = [_short(p) for p in entry_points[:8]]

    # Top functions by complexity
    top_fns = []
    for fp, cs in state.complexity_scores.items():
        for fn_name, cc in (getattr(cs, "function_scores", {}) or {}).items():
            top_fns.append((_short(fp), fn_name, cc))
    top_fns.sort(key=lambda x: x[2], reverse=True)
    top_fns = top_fns[:20]

    # Language summary
    lang_counts: dict = {}
    for cs in state.complexity_scores.values():
        lang = getattr(cs, "language", "Unknown") or "Unknown"
        lang_counts[lang] = lang_counts.get(lang, 0) + 1
    lang_summary = ", ".join(
        f"{l} ({c})" for l, c in sorted(lang_counts.items(), key=lambda x: -x[1])[:5]
    )

    return {
        "repo_name": state.repo_name or "unknown",
        "repo_url": state.repo_url or "",
        "lang_summary": lang_summary,
        "total_files": len(state.complexity_scores),
        "file_lines": file_lines,
        "entry_points": entry_points,
        "top_fns": top_fns,
        "readme": state.readme_content or "",
    }


def _short(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    return "/".join(parts[-3:]) if len(parts) > 3 else path


# ---------------------------------------------------------------------------
# LLM call helpers
# ---------------------------------------------------------------------------

def _llm_call(label: str, system: str, user: str) -> Optional[str]:
    """
    Wrapper around call_llm that logs tokens, latency, and outcome.
    Returns the cleaned text or None on failure.
    """
    prompt_chars = len(system) + len(user)
    t_start = time.time()
    logger.info(
        "[Understanding Writer] %s — sending prompt (%d chars)", label, prompt_chars
    )
    try:
        result = call_llm(
            system_prompt=system,
            user_prompt=user[:MAX_PROMPT_CHARS],
            temperature=TEMPERATURE,
            max_tokens=MAX_OUTPUT_TOKENS,
            raise_on_failure=False,
        )
        elapsed = time.time() - t_start
        if result:
            logger.info(
                "[Understanding Writer] %s — OK in %.1fs (%d chars out)",
                label, elapsed, len(result),
            )
        else:
            logger.warning(
                "[Understanding Writer] %s — empty response after %.1fs",
                label, elapsed,
            )
        return result
    except Exception as exc:
        elapsed = time.time() - t_start
        logger.error(
            "[Understanding Writer] %s — failed after %.1fs: %s",
            label, elapsed, exc,
        )
        return None


OVERVIEW_SYSTEM = """\
You are a senior software engineer writing onboarding documentation.
Given structured metadata about a codebase, write three sections in Markdown.
Each section must be plain prose — no nested bullets, no filler phrases.
Be specific: use actual file names, function names, and class names from the data.
Return ONLY the three sections with these exact H2 headings, nothing else.\
"""


def _call_overview(state: ArchaeonState, ctx: dict) -> None:
    """Generate: System Overview, Architecture, Execution Flow."""
    readme_block = ""
    readme_note = ""
    if ctx["readme"]:
        readme_block = f"\nREADME (excerpt):\n{ctx['readme'][:3_000]}\n"
        readme_note = " (Incorporate relevant details from the README excerpt above.)"

    file_block = "\n".join(ctx["file_lines"][:25])
    entry_block = (
        "Entry points (files imported by nothing else): "
        + (", ".join(ctx["entry_points"]) or "none detected")
    )

    user = f"""\
Repository: {ctx['repo_name']} ({ctx['repo_url']})
Languages: {ctx['lang_summary']}
Total analyzed files: {ctx['total_files']}
{readme_block}
Key files (sorted by how many other files import them):
{file_block}

{entry_block}

Write these three sections{readme_note}:

## System Overview
One paragraph. What does this repository do? What problem does it solve?
If a README was provided, use it as the primary source and say so at the end of the paragraph.

## Architecture
One paragraph. What are the main components (services, layers, modules)?
How do they connect to form a working system?

## Execution Flow
One paragraph. Where does execution start? Trace how a typical request or run
moves through the modules from entry to output.
"""
    result = _llm_call("overview+arch+flow", OVERVIEW_SYSTEM, user)
    if result:
        _split_and_store(state, result, ["system_overview", "architecture", "execution_flow"])
    else:
        state.understanding_sections["system_overview"] = _static_overview(ctx)
        state.understanding_sections["architecture"] = _static_architecture(state, ctx)
        state.understanding_sections["execution_flow"] = _static_execution_flow(ctx)


FILE_MAP_SYSTEM = """\
You are a senior software engineer writing onboarding documentation.
Given a list of files with their functions and dependencies, write two Markdown sections.
Be specific and concise. Each file responsibility must be one sentence.
Return ONLY the two sections with these exact H2 headings, nothing else.\
"""


def _call_file_map(state: ArchaeonState, ctx: dict) -> None:
    """Generate: File Responsibilities, File Relationships."""
    file_block = "\n".join(ctx["file_lines"][:MAX_FILES_IN_PROMPT])

    user = f"""\
Repository: {ctx['repo_name']}
Files (sorted by importance):
{file_block}

Write these two sections:

## File Responsibilities
For each important file above, write exactly one sentence describing what it does.
Format as a bullet list: `- filename: one sentence.`
Only cover files that have clear responsibilities (skip test files and config files).

## File Relationships
In prose, explain what depends on what. Which files are shared foundations
(imported by many)? Which files are consumers? Are there any notable dependency
chains? Focus on the architectural meaning, not raw numbers.
"""
    result = _llm_call("file-map", FILE_MAP_SYSTEM, user)
    if result:
        _split_and_store(state, result, ["file_responsibilities", "file_relationships"])
    else:
        state.understanding_sections["file_responsibilities"] = _static_file_responsibilities(state, ctx)
        state.understanding_sections["file_relationships"] = _static_file_relationships(state)


KEY_FN_SYSTEM = """\
You are a senior software engineer writing onboarding documentation.
Given a list of the most complex functions in a codebase, write one Markdown section.
Return ONLY the section with the exact H2 heading, nothing else.\
"""


def _call_key_functions(state: ArchaeonState, ctx: dict) -> None:
    """Generate: Key Functions."""
    fn_lines = "\n".join(
        f"- `{fn}` in {fp} (complexity={cc})"
        for fp, fn, cc in ctx["top_fns"]
    )
    if not fn_lines:
        state.understanding_sections["key_functions"] = _static_key_functions(ctx)
        return

    user = f"""\
Repository: {ctx['repo_name']}
Top functions by cyclomatic complexity (higher = more logic branches):
{fn_lines}

## Key Functions
For each function above, write one sentence: what it does and why it matters.
Then write one final sentence about how the most critical functions interact with each other.
"""
    result = _llm_call("key-functions", KEY_FN_SYSTEM, user)
    if result:
        _split_and_store(state, result, ["key_functions"])
    else:
        state.understanding_sections["key_functions"] = _static_key_functions(ctx)


# ---------------------------------------------------------------------------
# Section splitter
# ---------------------------------------------------------------------------

def _split_and_store(state: ArchaeonState, text: str, keys: list[str]) -> None:
    """
    Split an LLM response that contains multiple H2 sections into individual
    section strings, and store each one keyed by the corresponding label.

    If the LLM returned fewer sections than expected, the remaining keys get
    empty strings (the caller's static fallback will NOT overwrite — that only
    runs when the entire LLM call returns None).
    """
    import re
    # Split on ## headings (keep the heading with its content)
    parts = re.split(r"(?=^## )", text.strip(), flags=re.MULTILINE)
    parts = [p.strip() for p in parts if p.strip()]

    for i, key in enumerate(keys):
        if i < len(parts):
            state.understanding_sections[key] = parts[i]
        else:
            # LLM returned fewer sections than expected; use a minimal fallback
            # so the section header still appears in the report
            state.understanding_sections.setdefault(key, f"## {_key_to_heading(key)}\n\n*Section not generated.*\n")


def _key_to_heading(key: str) -> str:
    return key.replace("_", " ").title()


# ---------------------------------------------------------------------------
# Static fallbacks (no LLM required)
# ---------------------------------------------------------------------------

def _static_overview(ctx: dict) -> str:
    repo = ctx["repo_name"]
    langs = ctx["lang_summary"]
    n = ctx["total_files"]
    readme_note = ""
    if ctx["readme"]:
        # Pull the first non-empty line of the README as a hint
        first_line = next(
            (l.strip().lstrip("#").strip() for l in ctx["readme"].splitlines() if l.strip() and not l.startswith("```")),
            "",
        )
        if first_line:
            readme_note = f" According to its README: \"{first_line[:200]}\"."
    return (
        f"## System Overview\n\n"
        f"`{repo}` is a {langs} codebase comprising {n} analyzed files.{readme_note} "
        f"*(LLM-generated overview unavailable — model offline or rate-limited.)*\n"
    )


def _static_architecture(state: ArchaeonState, ctx: dict) -> str:
    in_deg = {}
    if state.dependency_graph:
        in_deg = dict(state.dependency_graph.in_degree())
    top = sorted(in_deg.items(), key=lambda x: x[1], reverse=True)[:6]
    core = ", ".join(f"`{_short(p)}`" for p, _ in top) or "unknown"
    return (
        f"## Architecture\n\n"
        f"The most-imported modules — likely the shared foundations — are: {core}. "
        f"*(LLM-generated architecture description unavailable.)*\n"
    )


def _static_execution_flow(ctx: dict) -> str:
    eps = ", ".join(f"`{e}`" for e in ctx["entry_points"][:5]) or "none detected"
    return (
        f"## Execution Flow\n\n"
        f"Execution likely begins at: {eps}. "
        f"*(LLM-generated execution flow unavailable.)*\n"
    )


def _static_file_responsibilities(state: ArchaeonState, ctx: dict) -> str:
    in_deg = {}
    if state.dependency_graph:
        in_deg = dict(state.dependency_graph.in_degree())
    lines = ["## File Responsibilities", ""]
    for fp in sorted(state.complexity_scores.keys(), key=lambda p: in_deg.get(p, 0), reverse=True)[:20]:
        st = state.symbol_tables.get(fp)
        doc = getattr(st, "module_docstring", None) if st else None
        short = _short(fp)
        if doc:
            one_line = doc.strip().splitlines()[0][:120]
            lines.append(f"- `{short}`: {one_line}")
        else:
            fn_names = []
            if st:
                fn_names = [f.name for f in (st.functions or []) if not getattr(f, "is_method", False)][:3]
            fn_hint = f" Defines: {', '.join(fn_names)}." if fn_names else ""
            lines.append(f"- `{short}`: no module docstring.{fn_hint}")
    return "\n".join(lines) + "\n"


def _static_file_relationships(state: ArchaeonState) -> str:
    if not state.dependency_graph:
        return "## File Relationships\n\n*Dependency graph not available.*\n"
    in_deg = dict(state.dependency_graph.in_degree())
    top = sorted(in_deg.items(), key=lambda x: x[1], reverse=True)[:5]
    lines = ["## File Relationships", ""]
    for fp, d in top:
        short = _short(fp)
        succs = [_short(s) for s in list(state.dependency_graph.successors(fp))[:4]]
        dep_note = f", which itself imports {', '.join(succs)}" if succs else ""
        lines.append(
            f"`{short}` is imported by {d} other file(s){dep_note}."
        )
    return "\n".join(lines) + "\n"


def _static_key_functions(ctx: dict) -> str:
    if not ctx["top_fns"]:
        return "## Key Functions\n\n*No function complexity data available.*\n"
    lines = ["## Key Functions", ""]
    for fp, fn, cc in ctx["top_fns"][:10]:
        lines.append(f"- `{fn}` in `{fp}` — cyclomatic complexity {cc}.")
    return "\n".join(lines) + "\n"
