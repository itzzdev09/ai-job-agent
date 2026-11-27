"""
Tests for local LaTeX compilation.

Actual compilation needs a LaTeX engine installed, so those tests skip when
one is absent. Everything that does NOT need an engine — engine discovery,
log parsing, the missing-engine error path — is tested unconditionally,
because those are what a user hits first on a fresh machine.
"""

import pytest

from agents.compile_agent import (
    INSTALL_HINT,
    CompileError,
    build,
    compile_tex,
    extract_errors,
    find_engine,
)

engine_required = pytest.mark.skipif(
    find_engine() is None, reason="No LaTeX engine installed (install MiKTeX)"
)

MINIMAL_TEX = r"""
\documentclass[letterpaper,10pt]{article}
\begin{document}
Hello, resume.
\end{document}
"""

TWO_PAGE_TEX = r"""
\documentclass[letterpaper,10pt]{article}
\begin{document}
Page one.
\newpage
Page two.
\end{document}
"""


# ---------- no engine needed ----------

def test_extract_errors_finds_latex_errors():
    log = (
        "This is pdfTeX\n"
        "! Undefined control sequence.\n"
        "l.42 \\badcommand\n"
        "some noise\n"
        "! LaTeX Error: File `missing.sty' not found.\n"
        "l.7 \\usepackage{missing}\n"
    )
    errors = extract_errors(log)
    assert len(errors) == 2
    assert "Undefined control sequence" in errors[0]
    assert "l.42" in errors[0]
    assert "missing.sty" in errors[1]


def test_extract_errors_returns_empty_on_clean_log():
    assert extract_errors("This is pdfTeX\nOutput written to resume.pdf (1 page).\n") == []


def test_install_hint_names_miktex_and_verification():
    """A fresh machine hits this first — the message must be actionable."""
    assert "miktex.org" in INSTALL_HINT
    assert "NEW terminal" in INSTALL_HINT
    assert "pdflatex --version" in INSTALL_HINT


def test_missing_engine_raises_with_install_hint(monkeypatch):
    import agents.compile_agent as module

    monkeypatch.setattr(module, "find_engine", lambda: None)
    with pytest.raises(CompileError, match="miktex.org"):
        module.compile_tex(MINIMAL_TEX, module.Path("unused.pdf"))


# ---------- engine required ----------

@engine_required
def test_compiles_minimal_document(tmp_path):
    result = compile_tex(MINIMAL_TEX, tmp_path / "out.pdf")
    assert result.pdf_path.exists()
    assert result.pdf_path.stat().st_size > 0


@engine_required
def test_compiles_the_real_resume(tmp_path):
    """The actual main.tex must compile — this is the end-to-end check."""
    from config.settings import get_settings
    from agents.pdf_check import count_pages

    result = compile_tex(get_settings().paths.resume_source, tmp_path / "resume.pdf")
    assert count_pages(result.pdf_path) == 1


@engine_required
def test_broken_latex_raises_with_errors(tmp_path):
    broken = r"\documentclass{article}\begin{document}\undefinedcmd\end{document}"
    with pytest.raises(CompileError) as exc:
        compile_tex(broken, tmp_path / "broken.pdf")
    assert "Undefined control sequence" in str(exc.value)


@engine_required
def test_build_enforces_page_limit(tmp_path, monkeypatch):
    """
    A two-page resume must be rejected, not written out for use.

    downloads/ is redirected to a temp dir so the test never leaves artifacts
    in the real folder the application agent reads resumes from.
    """
    import dataclasses

    import config.settings as settings_module
    from agents.pdf_check import PageLimitExceeded

    base = settings_module.get_settings()
    monkeypatch.setattr(
        settings_module,
        "_settings",
        dataclasses.replace(base, paths=dataclasses.replace(base.paths, downloads=tmp_path)),
    )

    with pytest.raises(PageLimitExceeded):
        build(TWO_PAGE_TEX, "two_page")

    # The rejected PDF stays in the temp dir, never in real downloads/.
    assert not (base.paths.downloads / "resume_two_page.pdf").exists()
