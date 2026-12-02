"""
Tests for the Understanding Writer (new understanding sections generator).

All tests are offline — no LLM calls, no network, no file I/O.
Tests verify:
  - Static fallbacks are correct and complete when LLM is unavailable
  - Context assembly (_build_context) produces expected keys and structure
  - Section splitting works for well-formed and malformed LLM responses
  - The agent stores all 6 required section keys
  - README content is included in the system overview fallback
  - The agent survives empty state without crashing
"""
import pytest
import networkx as nx

from src.agents.understanding_writer import (
    run,
    _build_context,
    _split_and_store,
    _static_overview,
    _static_architecture,
    _static_execution_flow,
    _static_file_responsibilities,
    _static_file_relationships,
    _static_key_functions,
)
from src.parsers.base import (
    ComplexityScore, SymbolTable, FunctionInfo, ClassInfo
)
from src.state import ArchaeonState, FileMetadata


REQUIRED_SECTIONS = [
    "system_overview",
    "architecture",
    "execution_flow",
    "file_responsibilities",
    "file_relationships",
    "key_functions",
]


# -----------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------

def make_file_meta(path: str, language: str = "Python") -> FileMetadata:
    return FileMetadata(path=path, language=language, line_count=50, size_bytes=1000, sha="abc")


def make_score(file_path: str, risk: str = "LOW", language: str = "Python",
               fn_scores: dict = None) -> ComplexityScore:
    return ComplexityScore(
        file_path=file_path,
        language=language,
        function_scores=fn_scores or {"main_fn": 3},
        avg_complexity=2.5,
        max_complexity=5.0,
        max_complexity_function="main_fn",
        function_count=2,
        avg_function_lines=15.0,
        coupling_score=1,
        undocumented_count=0,
        undocumented_ratio=0.0,
        parse_error=False,
        is_in_circular_dep=False,
        line_count=50,
        risk_level=risk,
        risk_reasons=[],
    )


def make_symbol_table(path: str, docstring: str = None,
                      functions: list = None) -> SymbolTable:
    fns = functions or [
        FunctionInfo(name="do_work", params=[], line_start=1, line_end=10,
                     docstring=None, is_async=False, is_method=False)
    ]
    return SymbolTable(
        file_path=path, language="Python",
        module_docstring=docstring,
        functions=fns, classes=[], imports=[],
    )


def make_full_state(num_files: int = 4, with_readme: bool = False) -> ArchaeonState:
    paths = [f"src/module_{i}.py" for i in range(num_files)]
    state = ArchaeonState(
        repo_url="https://github.com/testowner/testrepo",
        owner="testowner",
        repo_name="testrepo",
        default_branch="main",
    )
    state.file_manifest = [make_file_meta(p) for p in paths]
    state.complexity_scores = {
        p: make_score(p, fn_scores={f"fn_{i}": i + 2})
        for i, p in enumerate(paths)
    }
    state.symbol_tables = {
        p: make_symbol_table(p, docstring=f"Module {i} handles ingestion.")
        for i, p in enumerate(paths)
    }

    G = nx.DiGraph()
    for p in paths:
        G.add_node(p)
    for i in range(num_files - 1):
        G.add_edge(paths[i + 1], paths[i])  # i+1 imports i
    state.dependency_graph = G

    state.graph_stats = {
        p: {
            "in_degree": num_files - i,
            "out_degree": i,
            "pagerank": 0.1,
            "is_in_circular_dep": False,
            "dependents": paths[:i],
            "dependencies": paths[i + 1:] if i + 1 < num_files else [],
        }
        for i, p in enumerate(paths)
    }

    state.circular_deps = []
    state.circular_nodes = set()
    state.topological_order = list(reversed(paths))

    if with_readme:
        state.readme_content = "# TestRepo\n\nA tool for testing Gnosis."

    return state


def make_empty_state() -> ArchaeonState:
    state = ArchaeonState(
        repo_url="https://github.com/t/r",
        owner="t",
        repo_name="r",
        default_branch="main",
    )
    state.file_manifest = []
    state.complexity_scores = {}
    state.symbol_tables = {}
    state.dependency_graph = None
    state.graph_stats = {}
    state.circular_deps = []
    state.circular_nodes = set()
    state.topological_order = []
    return state


# -----------------------------------------------------------------------
# TestBuildContext
# -----------------------------------------------------------------------

class TestBuildContext:

    def test_returns_required_keys(self):
        state = make_full_state()
        ctx = _build_context(state)
        for key in ("repo_name", "repo_url", "lang_summary", "total_files",
                    "file_lines", "entry_points", "top_fns", "readme"):
            assert key in ctx, f"Missing key: {key}"

    def test_total_files_matches_scores(self):
        state = make_full_state(num_files=5)
        ctx = _build_context(state)
        assert ctx["total_files"] == 5

    def test_repo_name_correct(self):
        state = make_full_state()
        ctx = _build_context(state)
        assert ctx["repo_name"] == "testrepo"

    def test_entry_points_detected(self):
        state = make_full_state(num_files=4)
        ctx = _build_context(state)
        # module_3 has in_degree=0 and out_degree>0 → entry point
        assert any("module_3" in ep for ep in ctx["entry_points"])

    def test_file_lines_not_empty(self):
        state = make_full_state(num_files=3)
        ctx = _build_context(state)
        assert len(ctx["file_lines"]) > 0

    def test_top_fns_sorted_by_complexity(self):
        state = make_full_state(num_files=3)
        # Give one file a very high-complexity function
        state.complexity_scores["src/module_2.py"].function_scores = {"huge_fn": 50}
        ctx = _build_context(state)
        if ctx["top_fns"]:
            # Highest complexity should be first
            assert ctx["top_fns"][0][2] >= ctx["top_fns"][-1][2]

    def test_readme_empty_when_not_set(self):
        state = make_full_state(with_readme=False)
        ctx = _build_context(state)
        assert ctx["readme"] == ""

    def test_readme_included_when_set(self):
        state = make_full_state(with_readme=True)
        ctx = _build_context(state)
        assert "TestRepo" in ctx["readme"]

    def test_empty_state_does_not_crash(self):
        state = make_empty_state()
        ctx = _build_context(state)
        assert ctx["total_files"] == 0
        assert ctx["file_lines"] == []


# -----------------------------------------------------------------------
# TestStaticFallbacks
# -----------------------------------------------------------------------

class TestStaticFallbacks:

    def test_static_overview_contains_repo_name(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_overview(ctx)
        assert "testrepo" in result

    def test_static_overview_contains_fallback_note(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_overview(ctx)
        assert "unavailable" in result.lower() or "LLM" in result

    def test_static_overview_includes_readme_first_line(self):
        state = make_full_state(with_readme=True)
        ctx = _build_context(state)
        result = _static_overview(ctx)
        assert "TestRepo" in result or "testing Gnosis" in result

    def test_static_overview_has_h2_heading(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_overview(ctx)
        assert result.startswith("## System Overview")

    def test_static_architecture_has_h2_heading(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_architecture(state, ctx)
        assert result.startswith("## Architecture")

    def test_static_architecture_names_core_files(self):
        state = make_full_state(num_files=4)
        ctx = _build_context(state)
        result = _static_architecture(state, ctx)
        # module_0 has the highest in_degree
        assert "module_0" in result

    def test_static_execution_flow_has_h2_heading(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_execution_flow(ctx)
        assert result.startswith("## Execution Flow")

    def test_static_execution_flow_names_entry_points(self):
        state = make_full_state(num_files=4)
        ctx = _build_context(state)
        result = _static_execution_flow(ctx)
        assert "module_3" in result

    def test_static_file_responsibilities_has_h2_heading(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_file_responsibilities(state, ctx)
        assert result.startswith("## File Responsibilities")

    def test_static_file_responsibilities_uses_docstring(self):
        state = make_full_state(num_files=2)
        ctx = _build_context(state)
        result = _static_file_responsibilities(state, ctx)
        assert "ingestion" in result.lower() or "module" in result.lower()

    def test_static_file_relationships_has_h2_heading(self):
        state = make_full_state()
        result = _static_file_relationships(state)
        assert result.startswith("## File Relationships")

    def test_static_file_relationships_mentions_imports(self):
        state = make_full_state(num_files=4)
        result = _static_file_relationships(state)
        assert "imported by" in result

    def test_static_key_functions_has_h2_heading(self):
        state = make_full_state()
        ctx = _build_context(state)
        result = _static_key_functions(ctx)
        assert result.startswith("## Key Functions")

    def test_static_key_functions_lists_top_functions(self):
        state = make_full_state(num_files=3)
        state.complexity_scores["src/module_2.py"].function_scores = {"process_all": 12}
        ctx = _build_context(state)
        result = _static_key_functions(ctx)
        assert "process_all" in result

    def test_static_key_functions_handles_empty(self):
        ctx = {"top_fns": []}
        result = _static_key_functions(ctx)
        assert "## Key Functions" in result
        assert "not available" in result.lower() or "No function" in result


# -----------------------------------------------------------------------
# TestSectionSplitter
# -----------------------------------------------------------------------

class TestSectionSplitter:

    def _empty_state(self) -> ArchaeonState:
        state = ArchaeonState(repo_url="https://github.com/t/r")
        state.understanding_sections = {}
        return state

    def test_splits_two_sections(self):
        state = self._empty_state()
        text = "## System Overview\n\nThis is an overview.\n\n## Architecture\n\nThis is architecture."
        _split_and_store(state, text, ["system_overview", "architecture"])
        assert "system_overview" in state.understanding_sections
        assert "architecture" in state.understanding_sections
        assert "overview" in state.understanding_sections["system_overview"].lower()
        assert "architecture" in state.understanding_sections["architecture"].lower()

    def test_stores_heading_in_section(self):
        state = self._empty_state()
        text = "## Key Functions\n\nSome functions here."
        _split_and_store(state, text, ["key_functions"])
        assert state.understanding_sections["key_functions"].startswith("## Key Functions")

    def test_handles_fewer_sections_than_keys(self):
        state = self._empty_state()
        # LLM returned only one section but we expected two
        text = "## System Overview\n\nOnly one section."
        _split_and_store(state, text, ["system_overview", "architecture"])
        assert "system_overview" in state.understanding_sections
        assert "architecture" in state.understanding_sections
        # Missing section should have a placeholder
        assert state.understanding_sections["architecture"] != ""

    def test_does_not_overwrite_existing_key(self):
        state = self._empty_state()
        state.understanding_sections["system_overview"] = "EXISTING"
        # setdefault only: if key already there, do not overwrite
        text = "## Extra Section\n\nSomething."
        _split_and_store(state, text, ["other_key", "system_overview"])
        # system_overview should use setdefault — not changed since it's already set
        # (setdefault only sets if missing)
        assert state.understanding_sections["system_overview"] == "EXISTING"


# -----------------------------------------------------------------------
# TestRunWithStaticFallback (mocking LLM to return None)
# -----------------------------------------------------------------------

class TestRunWithStaticFallback:
    """
    Tests for the full run() function when call_llm returns None (offline).
    All sections should be populated via static fallbacks.
    """

    def test_all_six_sections_present(self, monkeypatch):
        monkeypatch.setattr("src.agents.understanding_writer.call_llm", lambda **kw: None)
        state = make_full_state()
        result = run(state)
        for key in REQUIRED_SECTIONS:
            assert key in result.understanding_sections, f"Missing: {key}"

    def test_all_sections_non_empty(self, monkeypatch):
        monkeypatch.setattr("src.agents.understanding_writer.call_llm", lambda **kw: None)
        state = make_full_state()
        result = run(state)
        for key in REQUIRED_SECTIONS:
            assert result.understanding_sections[key].strip(), f"Empty: {key}"

    def test_all_sections_have_h2_headings(self, monkeypatch):
        monkeypatch.setattr("src.agents.understanding_writer.call_llm", lambda **kw: None)
        state = make_full_state()
        result = run(state)
        for key in REQUIRED_SECTIONS:
            section = result.understanding_sections[key]
            assert section.startswith("## "), (
                f"Section '{key}' does not start with '## ': {section[:50]!r}"
            )

    def test_survives_empty_state(self, monkeypatch):
        monkeypatch.setattr("src.agents.understanding_writer.call_llm", lambda **kw: None)
        state = make_empty_state()
        result = run(state)
        assert isinstance(result.understanding_sections, dict)
        for key in REQUIRED_SECTIONS:
            assert key in result.understanding_sections

    def test_readme_note_in_overview_when_readme_present(self, monkeypatch):
        monkeypatch.setattr("src.agents.understanding_writer.call_llm", lambda **kw: None)
        state = make_full_state(with_readme=True)
        result = run(state)
        overview = result.understanding_sections.get("system_overview", "")
        # Static fallback should extract first line of README
        assert "TestRepo" in overview or "testing Gnosis" in overview


class TestRunWithLLMResponse:
    """
    Tests for run() when call_llm returns a valid multi-section response.
    """

    def test_llm_response_stored(self, monkeypatch):
        llm_response = (
            "## System Overview\n\nThis repo does stuff.\n\n"
            "## Architecture\n\nMain components are A and B.\n\n"
            "## Execution Flow\n\nStarts at main.py."
        )
        monkeypatch.setattr(
            "src.agents.understanding_writer.call_llm",
            lambda **kw: llm_response,
        )
        state = make_full_state()
        result = run(state)
        assert "does stuff" in result.understanding_sections.get("system_overview", "")
        assert "components" in result.understanding_sections.get("architecture", "")

    def test_partial_llm_response_fallback_fills_gaps(self, monkeypatch):
        """If LLM returns only some sections, missing ones use static fallbacks."""
        call_count = [0]

        def mock_llm(**kw):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call: overview/arch/flow — only return one section
                return "## System Overview\n\nOnly overview."
            elif call_count[0] == 2:
                # Second call: file map — return nothing
                return None
            else:
                # Third call: key functions
                return "## Key Functions\n\nFunctions here."

        monkeypatch.setattr("src.agents.understanding_writer.call_llm", mock_llm)
        state = make_full_state()
        result = run(state)

        # system_overview: from LLM
        assert "Only overview" in result.understanding_sections.get("system_overview", "")
        # architecture: static fallback (LLM only returned 1 of 3 expected sections)
        assert "## Architecture" in result.understanding_sections.get("architecture", "")
        # file_responsibilities: static (LLM returned None)
        assert "## File Responsibilities" in result.understanding_sections.get("file_responsibilities", "")
        # key_functions: from LLM
        assert "Functions here" in result.understanding_sections.get("key_functions", "")
