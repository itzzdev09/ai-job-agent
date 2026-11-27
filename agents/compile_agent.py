"""
Local LaTeX compilation. Replaces the Overleaf dependency entirely.

Why local beats browser automation
----------------------------------
The Overleaf path required driving a logged-in browser session against a DOM
that is not a public API: unverifiable selectors, a live project that could be
left in a bad state, and a page check that could only run *after* the push.
Compiling locally removes all of it. main.tex stays the single source of truth,
the same engine Overleaf runs produces the same PDF, and the one-page gate runs
before anything is ever sent anywhere.

Compilation happens in a temp directory so .aux/.log/.out droppings never land
in the project; only the finished PDF is copied out.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from config.logger import get_logger
from config.settings import get_settings

from .pdf_check import PdfReport, enforce

logger = get_logger(__name__)

# pdflatex ships with MiKTeX and TeX Live; the others are drop-in alternatives.
ENGINE_NAMES = ("pdflatex", "xelatex", "lualatex", "tectonic")

# Common MiKTeX install locations, checked when PATH hasn't picked it up yet
# (a fresh install often needs a new terminal before PATH refreshes).
FALLBACK_DIRS = (
    Path(r"C:\Program Files\MiKTeX\miktex\bin\x64"),
    Path(r"C:\Program Files (x86)\MiKTeX\miktex\bin"),
    Path.home() / r"AppData\Local\Programs\MiKTeX\miktex\bin\x64",
)

INSTALL_HINT = (
    "No LaTeX engine found. Install MiKTeX from https://miktex.org/download "
    "(Windows installer), then open a NEW terminal so PATH picks it up. "
    "Verify with: pdflatex --version"
)


class CompileError(Exception):
    """Raised when LaTeX fails to produce a PDF."""


@dataclass
class CompileResult:
    pdf_path: Path
    engine: str
    report: PdfReport | None = None


def find_engine() -> Path | None:
    """Locate a LaTeX engine on PATH, falling back to standard MiKTeX paths."""
    for name in ENGINE_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    for directory in FALLBACK_DIRS:
        for name in ENGINE_NAMES:
            candidate = directory / f"{name}.exe"
            if candidate.exists():
                return candidate
    return None


def extract_errors(log_text: str) -> list[str]:
    """
    Pull the useful lines out of a LaTeX log.

    LaTeX logs are enormous and mostly noise; errors start with '!' and the
    line after usually names the offending line number.
    """
    errors: list[str] = []
    lines = log_text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("!"):
            context = lines[index + 1] if index + 1 < len(lines) else ""
            errors.append(f"{line.strip()} {context.strip()}".strip())
    return errors


def compile_tex(
    tex_source: str | Path,
    output_pdf: Path,
    passes: int = 1,
) -> CompileResult:
    """
    Compile LaTeX source to `output_pdf`.

    `tex_source` may be a path to a .tex file or the LaTeX source itself.
    Raises CompileError with the actual LaTeX errors if compilation fails.
    """
    engine = find_engine()
    if engine is None:
        raise CompileError(INSTALL_HINT)

    source = (
        Path(tex_source).read_text(encoding="utf-8")
        if isinstance(tex_source, Path) or Path(str(tex_source)).suffix == ".tex"
        else str(tex_source)
    )

    with tempfile.TemporaryDirectory(prefix="job_agent_tex_") as tmp:
        workdir = Path(tmp)
        tex_file = workdir / "resume.tex"
        tex_file.write_text(source, encoding="utf-8")

        command = [str(engine)]
        if engine.stem != "tectonic":
            command += ["-interaction=nonstopmode", "-halt-on-error", f"-output-directory={workdir}"]
        command.append(str(tex_file))

        for attempt in range(passes):
            process = subprocess.run(
                command, cwd=workdir, capture_output=True, text=True, timeout=180
            )
            logger.debug("LaTeX pass %d exit code %d", attempt + 1, process.returncode)

        produced = workdir / "resume.pdf"
        if not produced.exists():
            log_file = workdir / "resume.log"
            log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
            errors = extract_errors(log_text) or [process.stdout[-1500:]]
            raise CompileError(
                "LaTeX compilation produced no PDF:\n  " + "\n  ".join(errors[:10])
            )

        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(produced, output_pdf)

    logger.info("Compiled %s with %s", output_pdf.name, engine.stem)
    return CompileResult(pdf_path=output_pdf, engine=engine.stem)


def build(tex_source: str | Path, slug: str, enforce_pages: bool = True) -> CompileResult:
    """
    Compile a resume and enforce the page limit.

    This is the gate the whole pipeline hangs off: a resume that compiles to
    more than the configured page count raises rather than being written into
    downloads/ for an application to pick up.
    """
    settings = get_settings()
    output_pdf = settings.paths.downloads / f"resume_{slug}.pdf"
    result = compile_tex(tex_source, output_pdf)
    if enforce_pages:
        result.report = enforce(output_pdf)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile a resume .tex to PDF locally.")
    parser.add_argument("--tex", type=str, default=None, help="Path to .tex (default: resumes/main.tex)")
    parser.add_argument("--slug", type=str, default="main", help="Output name: downloads/resume_<slug>.pdf")
    parser.add_argument("--no-page-check", action="store_true", help="Skip the page-limit gate.")
    args = parser.parse_args()

    settings = get_settings()
    tex_path = Path(args.tex) if args.tex else settings.paths.resume_source

    engine = find_engine()
    if engine is None:
        raise SystemExit(f"\n{INSTALL_HINT}\n")
    print(f"Using LaTeX engine: {engine}")

    try:
        result = build(tex_path, args.slug, enforce_pages=not args.no_page_check)
    except CompileError as exc:
        raise SystemExit(f"\n{exc}\n")

    pages = result.report.pages if result.report else "?"
    print(f"\nPDF written to {result.pdf_path} ({pages} page)")


if __name__ == "__main__":
    main()
