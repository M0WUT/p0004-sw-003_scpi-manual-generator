#!/usr/bin/env python3
"""Generate an SCPI command manual (HTML + PDF) from structured comments in source
files.

The source code is the only source of truth: every command is documented in a
`/** @scpi ... */` comment next to where it is registered, every Error Code
comes from a `GTE_ERROR_CODE(...)` definition, and every SCPI-99 error the firmware
raises from a `GTE_SCPI_ERROR(...)` definition. See README.md for the formats.

Usage (run from the root of the code repo; every option has a sensible default):
    python3 generate_manual.py [--source DIR ...] [--out build] [--title T] [--version
    V] [--repo-url URL]

Defaults: --source . (the current repo), --out build, title from the repo README's first
heading,
version from git (same scheme as the firmware), repo URL from GitHub Actions or the git
remote.
Writes <out>/index.html and <out>/<pdf-name>.pdf. Exits non-zero if any block is
malformed.

All the logic lives here so that code repos' workflows stay minimal and never need
editing when the generator changes.
"""

import argparse
import datetime
import html
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

SOURCE_SUFFIXES = {".h", ".hpp", ".c", ".cc", ".cpp"}
# A block must start its line (so prose that merely mentions the syntax is ignored)
BLOCK_RE = re.compile(r"^[ \t]*/\*\*\s*@scpi\b(.*?)\*/", re.S | re.M)
# GTE_ERROR_CODE(NAME, code, SEVERITY, "message") - may span lines, and the message may
# be split into adjacent string literals (as clang-format wraps long ones). SEVERITY is
# WARNING/FATAL or the Google-style kWarning/kFatal.
ERROR_RE = re.compile(
    r"GTE_ERROR_CODE\(\s*(\w+)\s*,\s*(-?\d+)\s*,\s*(\w+)\s*,"
    r'\s*((?:"(?:[^"\\]|\\.)*"\s*)+)\)'
)
# GTE_SCPI_ERROR(NAME, code, "message", "when it happens") - a SCPI-99 error the
# firmware raises. Same layout rules as GTE_ERROR_CODE.
SCPI_ERROR_RE = re.compile(
    r"GTE_SCPI_ERROR\(\s*(\w+)\s*,\s*(-?\d+)\s*,"
    r'\s*((?:"(?:[^"\\]|\\.)*"\s*)+),'
    r'\s*((?:"(?:[^"\\]|\\.)*"\s*)+)\)'
)
# SCPI-99 Vol 1, 21.8: the class of a standard error, by its hundreds.
SCPI_CLASSES = {
    -100: "Command",
    -200: "Execution",
    -300: "Device-specific",
    -400: "Query",
}
LITERAL_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
SEVERITIES = {
    "WARNING": "WARNING",
    "kWarning": "WARNING",
    "FATAL": "FATAL",
    "kFatal": "FATAL",
}
IGNORE_FILE = ".scpi-ignore"
SINGLE_KEYS = {
    "command",
    "form",
    "syntax",
    "brief",
    "response",
    "group",
    "since",
    "details",
}
MULTI_KEYS = {"param", "errors", "example"}
FORMS = {"set", "query", "event"}
# Every Instrument's Application Service keeps all of its SCPI commands under this
# root, the same keyword GTE Core uses for the Application in SYSTem:GTE:APPLication.
APP_ROOT = "APPLication"


@dataclass
class Command:
    file: str
    line: int
    command: str = ""
    form: str = "set"
    syntax: str = ""
    brief: str = ""
    details: str = ""
    response: str = ""
    group: str = "General"
    since: str = ""
    params: list = field(default_factory=list)  # (name, type, description)
    errors: list = field(default_factory=list)  # ints
    examples: list = field(default_factory=list)  # (command, [response,] text)


@dataclass
class ErrorCode:
    file: str
    name: str
    code: int
    severity: str
    message: str


@dataclass
class ScpiError:
    file: str
    name: str
    code: int
    message: str
    when: str

    @property
    def cls(self) -> str:
        return SCPI_CLASSES[-((-self.code) // 100 * 100)]


def literal(text: str) -> str:
    """The value of one or more adjacent C string literals."""
    joined = "".join(LITERAL_RE.findall(text))
    return bytes(joined, "utf-8").decode("unicode_escape")


def parse_block(text: str, file: str, line: int, problems: list) -> Command:
    cmd = Command(file=file, line=line)
    for raw in text.splitlines():
        s = raw.strip().lstrip("*").strip()
        if not s:
            continue
        if ":" not in s or not re.match(r"^[a-z]+\s*:", s):
            # continuation of the previous free-text key (details)
            cmd.details = (cmd.details + " " + s).strip()
            continue
        key, _, val = s.partition(":")
        key, val = key.strip(), val.strip()
        if key in SINGLE_KEYS:
            setattr(cmd, key, val)
        elif key == "param":
            bits = [b.strip() for b in val.split("|")]
            if len(bits) != 3:
                problems.append(
                    f'{file}:{line}: param needs "name | type | description": {val}'
                )
                continue
            cmd.params.append(tuple(bits))
        elif key == "errors":
            for e in re.split(r"[,\s]+", val):
                if e:
                    try:
                        cmd.errors.append(int(e))
                    except ValueError:
                        problems.append(
                            f"{file}:{line}: error code is not a number: {e}"
                        )
        elif key == "example":
            # "<command> | <explanation>", or for a query
            # "<query> | <response> | <explanation>"
            bits = tuple(b.strip() for b in val.split("|"))
            want = 3 if "?" in bits[0] else 2
            if len(bits) != want or not all(bits):
                shape = (
                    "query | response | explanation"
                    if want == 3
                    else "command | explanation"
                )
                problems.append(f'{file}:{line}: example needs "{shape}": {val}')
                continue
            cmd.examples.append(bits)
        else:
            problems.append(f'{file}:{line}: unknown key "{key}"')
    if not cmd.command:
        problems.append(f'{file}:{line}: @scpi block without "command:"')
    if not cmd.brief:
        problems.append(f'{file}:{line}: {cmd.command or "?"}: missing "brief:"')
    if cmd.form not in FORMS:
        problems.append(
            f"{file}:{line}: {cmd.command}: form must be one of {sorted(FORMS)}"
        )
    if cmd.form == "query" and not cmd.response:
        problems.append(f'{file}:{line}: {cmd.command}: queries need "response:"')
    if not cmd.syntax:
        cmd.syntax = cmd.command + (
            "?" if cmd.form == "query" and not cmd.command.endswith("?") else ""
        )
    return cmd


def scan(sources):
    commands, errors, scpi_errors, problems = [], [], [], []
    for src in sources:
        root = Path(src)
        # Folders holding a .scpi-ignore file (e.g. test-only code) are skipped, as are
        # dot-folders.
        ignored = [i.parent for i in root.rglob(IGNORE_FILE)]
        for p in sorted(root.rglob("*")):
            if (
                p.suffix not in SOURCE_SUFFIXES
                or any(part.startswith(".") for part in p.relative_to(root).parts)
                or any(d in p.parents for d in ignored)
            ):
                continue
            text = p.read_text(errors="replace")
            rel = str(p.relative_to(root))
            for m in BLOCK_RE.finditer(text):
                commands.append(
                    parse_block(
                        m.group(1), rel, text.count("\n", 0, m.start()) + 1, problems
                    )
                )
            for m in ERROR_RE.finditer(text):
                message = "".join(LITERAL_RE.findall(m.group(4)))
                severity = SEVERITIES.get(m.group(3))
                if severity is None:
                    problems.append(
                        f"{rel}: {m.group(1)}: unknown severity {m.group(3)}"
                    )
                    continue
                errors.append(
                    ErrorCode(
                        rel,
                        m.group(1),
                        int(m.group(2)),
                        severity,
                        bytes(message, "utf-8").decode("unicode_escape"),
                    )
                )
            for m in SCPI_ERROR_RE.finditer(text):
                code = int(m.group(2))
                if not -499 <= code <= -100:
                    problems.append(
                        f"{rel}: {m.group(1)}: SCPI-99 error {code} is not in "
                        "-100 to -499"
                    )
                    continue
                scpi_errors.append(
                    ScpiError(
                        rel,
                        m.group(1),
                        code,
                        literal(m.group(3)),
                        literal(m.group(4)),
                    )
                )
    seen = {}
    for c in commands:
        key = (c.command.upper(), c.form)
        if key in seen:
            problems.append(
                f"{c.file}:{c.line}: {c.command} ({c.form}) is also documented at "
                f"{seen[key]}"
            )
        seen[key] = f"{c.file}:{c.line}"
    # The APPLication root belongs to the Instrument's one Application Service. GTE
    # Core (the sources that define the SCPI-99 errors, GTE_SCPI_ERROR) must not use
    # it; an Instrument repo (no GTE_SCPI_ERROR) must put every command under it.
    for c in commands:
        under_app = c.command.startswith(APP_ROOT + ":")
        if scpi_errors and c.command.split(":")[0].upper().startswith("APPL"):
            problems.append(
                f"{c.file}:{c.line}: {c.command}: the {APP_ROOT} root is reserved "
                "for an Instrument's Application commands"
            )
        elif not scpi_errors and not under_app:
            problems.append(
                f"{c.file}:{c.line}: {c.command}: an Application's commands must "
                f"all be under {APP_ROOT}: (spelled exactly so, short form APPL)"
            )
    # Negative codes are SCPI-99's. Once the sources define the ones they raise
    # (GTE_SCPI_ERROR), a command may only list those; sources without any (an
    # Instrument repo, whose Core is a dependency outside --source) may list any.
    known = {e.code for e in errors}
    known |= {e.code for e in scpi_errors} if scpi_errors else set(range(-499, 0))
    for c in commands:
        for e in c.errors:
            if e not in known:
                macro = "GTE_SCPI_ERROR" if e < 0 else "GTE_ERROR_CODE"
                problems.append(
                    f"{c.file}:{c.line}: {c.command}: error {e} is not defined by "
                    f"any {macro}"
                )
    codes = {}
    for e in errors + scpi_errors:
        if e.code in codes:
            problems.append(
                f"{e.file}: error code {e.code} defined twice "
                f"({codes[e.code]} and {e.name})"
            )
        codes[e.code] = e.name
    scpi_errors.sort(key=lambda x: -x.code)
    return commands, errors, scpi_errors, problems


def git_rev(repo: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--short=8", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return ""


def git_version(repo: Path) -> str:
    """Same scheme as sw-001's version_numbering.py: tag, else <tag>_dev<hash>, else
    <hash>; _dirty if modified."""

    def git(*a):
        return subprocess.check_output(
            ["git", "-C", str(repo), *a], text=True, stderr=subprocess.DEVNULL
        ).strip()

    try:
        h = git("rev-parse", "--short", "HEAD")
    except Exception:
        return "unknown"
    try:
        tag = git("describe", "--tags", "--abbrev=0")
        n = int(git("rev-list", "--count", f"{tag}..HEAD"))
        v = tag if n == 0 else f"{tag}_dev{h}"
    except Exception:
        v = h
    try:
        if git("status", "--porcelain"):
            v += "_dirty"
    except Exception:
        pass
    return v


TEMPLATE = Path(__file__).resolve().parent / "webpage_template"


CONVENTIONS = (
    "Keywords are shown in long form; the upper-case letters are the short form "
    "(e.g. <b>SYSTem</b> may be sent as <b>SYST</b>). Commands are "
    "case-insensitive. Send one command per line, terminated with a line feed; "
    "every query returns one line terminated with a line feed. Negative error "
    "numbers are SCPI-99 standard errors; positive numbers are the instrument's "
    "own Error Codes."
)
USAGE = {"set": "Setting only", "query": "Query only", "event": "Event"}


def cmd_id(c: Command) -> str:
    return "cmd-" + slug(c.command.replace("*", "star-")) + "-" + c.form


def group_commands(commands):
    groups = {}
    for c in commands:  # source order: files by path, blocks as written
        groups.setdefault(c.group, []).append(c)
    return groups


def command_block(c: Command, by_key: dict, codes: set, e=html.escape) -> str:
    """One command in the R&S layout: a ruled header (the full syntax), the
    description, then hanging labels (Parameters, Return values, Example, Usage)."""
    rows = []

    def row(label, value):
        rows.append(f"<tr><th>{label}</th><td>{value}</td></tr>")

    if c.params:
        rows.append('<tr><th colspan="2">Parameters:</th></tr>')
        for n, t, d in c.params:
            rows.append(
                f'<tr><td class="param">&lt;{e(n)}&gt;</td><td>{e(d)}'
                f'<span class="type">Type: {e(t)}</span></td></tr>'
            )
    if c.response:
        row("Return values:", e(c.response))
    if c.examples:
        row(
            "Example:",
            "".join(
                f'<div class="example"><span class="ex-cmd">{e(x[0])}</span>'
                + (
                    f'<span class="ex-resp">Response: {e(x[1])}</span>'
                    if len(x) == 3
                    else ""
                )
                + f'<span class="ex-text">{e(x[-1])}</span></div>'
                for x in c.examples
            ),
        )
    if c.errors:
        row(
            "Errors:",
            ", ".join(
                f'<a href="#err-{x}">{x}</a>' if x in codes else str(x)
                for x in c.errors
            ),
        )
    other = {"set": "query", "query": "set"}.get(c.form, "")
    twin = by_key.get((c.command.upper(), other))
    if twin:
        usage = (
            ("Setting" if c.form == "set" else "Query")
            + f'; see also <a class="xref" href="#{cmd_id(twin)}">'
            + f"{e(twin.syntax)}</a>"
        )
    else:
        usage = USAGE[c.form]
    row("Usage:", usage)
    out = [
        f'<div class="cmd" id="{cmd_id(c)}">',
        f'<h3 class="cmd-head">{e(c.syntax)}</h3>',
        f'<p class="brief">{e(c.brief)}</p>',
    ]
    if c.details:
        out.append(f"<p>{e(c.details)}</p>")
    out.append(f'<table class="fields">{"".join(rows)}</table>')
    out.append(f'<p class="source">Defined in {e(c.file)}:{c.line}</p></div>')
    return "\n".join(out)


def error_table(errors, e=html.escape) -> str:
    out = [
        '<table class="errors"><thead><tr><th>Code</th><th>Severity</th>'
        "<th>Message</th><th>Name</th></tr></thead><tbody>"
    ]
    for x in sorted(errors, key=lambda x: x.code):
        out.append(
            f'<tr id="err-{x.code}"><td>{x.code}</td>'
            f"<td>{e(x.severity.title())}</td><td>{e(x.message)}</td>"
            f'<td class="name">{e(x.name)}</td></tr>'
        )
    out.append("</tbody></table>")
    return "\n".join(out)


def scpi_error_table(scpi_errors, e=html.escape) -> str:
    out = [
        '<table class="errors"><thead><tr><th>Code</th><th>Class</th>'
        "<th>Message</th><th>When it happens</th></tr></thead><tbody>"
    ]
    for x in scpi_errors:
        out.append(
            f'<tr id="err-{x.code}"><td>{x.code}</td><td>{e(x.cls)}</td>'
            f"<td>{e(x.message)}</td><td>{e(x.when)}</td></tr>"
        )
    out.append("</tbody></table>")
    return "\n".join(out)


SCPI_ERRORS_INTRO = (
    "SCPI-99 standard errors the instrument raises. The class sets a bit in the "
    "Standard Event Status Register: Command errors bit 5, Execution errors bit 4, "
    "Device-specific errors bit 3, Query errors bit 2. Each entry in the error queue "
    "may carry extra text after the message, saying what was wrong."
)
OWN_ERRORS_INTRO = (
    "The instrument's own Error Codes, raised as Warnings or Fatal Errors and "
    "shown on the display. Each Warning raised is also added to the SCPI error "
    "queue, with any supplementary text after a colon."
)


def reference(commands, errors, scpi_errors, e=html.escape):
    """The command reference for the web page."""
    groups = group_commands(commands)
    by_key = {(c.command.upper(), c.form): c for c in commands}
    codes = {x.code for x in errors + scpi_errors}
    out = ['<h2>Contents</h2><ul class="toc">']
    for g, cs in groups.items():
        out.append(f'<li><a href="#{e(slug(g))}">{e(g)}</a> ({len(cs)})</li>')
    if scpi_errors:
        out.append('<li><a href="#scpi-errors">SCPI errors</a></li>')
    if errors:
        out.append('<li><a href="#error-codes">Error codes</a></li>')
    out.append("</ul>")
    out.append(f"<h2>Conventions</h2><p>{CONVENTIONS}</p>")
    for g, cs in groups.items():
        out.append(f'<h2 id="{e(slug(g))}">{e(g)}</h2>')
        out.extend(command_block(c, by_key, codes) for c in cs)
    if scpi_errors:
        out.append(
            f'<h2 id="scpi-errors">SCPI errors</h2><p>{SCPI_ERRORS_INTRO}</p>'
            + scpi_error_table(scpi_errors)
        )
    if errors:
        out.append(
            f'<h2 id="error-codes">Error codes</h2><p>{OWN_ERRORS_INTRO}</p>'
            + error_table(errors)
        )
    return "\n".join(out)


def render_web(
    commands,
    errors,
    scpi_errors,
    name,
    blurb,
    version,
    rev,
    repo_url,
    pdf_name,
    report_link=False,
):
    """index.html in the same layout and style.css as the PCB repos' pages
    (p0002-sw-001_kicad-releaser)."""
    e = html.escape
    now = datetime.datetime.now().strftime("%d. %m. %Y %H:%M")
    revlink = (
        f'<a href="{e(repo_url)}/tree/{e(rev)}">{e(rev)}</a>'
        if repo_url and rev
        else e(rev)
    )
    me = "https://github.com/M0WUT/p0004-sw-003_scpi-manual-generator"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="stylesheet" href="style.css">
    <link rel="stylesheet" href="scpi.css">
    <title>{e(name)}</title>
</head>
<body>
    <div class="container mx-auto px-3">
        <div class="w-full my-3 text-sm text-right bg-gray px-3 py-1">
            Last update: {now}{f" (git revision {revlink})" if rev else ""}
        </div>

        <h1>{e(name)}</h1>
        {f"<p>{e(blurb)}</p>" if blurb else ""}

        <h1>SCPI Commands</h1>
        <p>Version {e(version)}</p>

        <h2>Downloads</h2>
        <div class="w-full md:w-1/3 px-4">
            <ul>
                <li><a href="{e(pdf_name)}">Download PDF manual</a></li>{
                    REPORT_LI if report_link else ""}
            </ul>
        </div>

{reference(commands, errors, scpi_errors)}

        <div class="w-full mt-16 mb-1 p-2 bg-gray text-center txt-xs rounded">
            Generated by <a href="{me}">p0004-sw-003_scpi-manual-generator</a>
            from source comments
        </div>
    </div>
</body>
</html>
"""


# The repo's hardware test report: an HTML page now, Markdown in older commits.
REPORT_NAMES = ("hardware_tests/REPORT.html", "hardware_tests/REPORT.md")
REPORT_LI = (
    '\n                <li><a href="report.html">Latest hardware test report</a></li>'
)


def find_report(root):
    """The repo's hardware test report, or None."""
    return next((root / n for n in REPORT_NAMES if (root / n).exists()), None)


def render_html_report(page, rev, repo_url):
    """report.html from a report that is already a page in the manual's style: as it
    is, with the manual's update line and a link back to the manual at the top."""
    e = html.escape
    now = datetime.datetime.now().strftime("%d. %m. %Y %H:%M")
    revlink = (
        f'<a href="{e(repo_url)}/tree/{e(rev)}">{e(rev)}</a>'
        if repo_url and rev
        else e(rev)
    )
    bar = (
        '\n<p style="text-align: right; font-size: .875rem; margin: .75rem 0">'
        f'Last update: {now}{f" (git revision {revlink})" if rev else ""}'
        ' &middot; <a href="index.html" style="color: #63b3ed">SCPI manual</a></p>'
    )
    anchor = (
        '<div class="container">' if '<div class="container">' in page else "<body>"
    )
    return page.replace(anchor, anchor + bar, 1)


def render_report(md_text, name, rev, repo_url):
    """report.html: the repo's committed hardware test report, in the same page
    style."""
    import markdown  # imported late: only needed when the repo has a report

    e = html.escape
    now = datetime.datetime.now().strftime("%d. %m. %Y %H:%M")
    revlink = (
        f'<a href="{e(repo_url)}/tree/{e(rev)}">{e(rev)}</a>'
        if repo_url and rev
        else e(rev)
    )
    body = markdown.markdown(md_text, extensions=["tables"])
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="stylesheet" href="style.css">
    <link rel="stylesheet" href="scpi.css">
    <title>{e(name)} hardware test report</title>
</head>
<body>
    <div class="container mx-auto px-3">
        <div class="w-full my-3 text-sm text-right bg-gray px-3 py-1">
            Last update: {now}{f" (git revision {revlink})" if rev else ""}
            &middot; <a href="index.html">SCPI manual</a>
        </div>
        <div class="report">
{body}
        </div>
    </div>
</body>
</html>
"""


def render_pdf(commands, errors, scpi_errors, title, version, repo_url, product=""):
    """The PDF manual, laid out like an R&S SCPI Programmers Manual: cover,
    contents, numbered chapters with running header and footer, the command
    reference by group, Error Codes, and an alphabetical list of commands."""
    e = html.escape
    product = product or title
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%d %B %Y")
    css = (TEMPLATE / "print.css").read_text()
    groups = group_commands(commands)
    by_key = {(c.command.upper(), c.form): c for c in commands}
    codes = {x.code for x in errors + scpi_errors}

    chapters = [
        ("ch-conventions", "Conventions"),
        ("ch-reference", "Command Reference"),
    ]
    if errors or scpi_errors:
        chapters.append(("ch-errors", "Error Codes"))
    chapters.append(("ch-list", "List of Commands"))
    num = {cid: str(i) for i, (cid, _) in enumerate(chapters, 1)}

    def h1(cid, text, sub=""):
        return (
            f'<h1 id="{cid}" data-title="{e(text)}"><span class="num">{num[cid]}'
            f"</span>{e(text)}</h1>" + (f'<p class="subtitle">{sub}</p>' if sub else "")
        )

    def toc_li(level, href, number, text):
        return (
            f'<li class="l{level}"><a href="#{href}"><span class="num">{number}</span>'
            f"{e(text)}</a></li>"
        )

    def cmd_list(cs):
        return (
            '<ul class="cmd-list">'
            + "".join(f'<li><a href="#{cmd_id(c)}">{e(c.syntax)}</a></li>' for c in cs)
            + "</ul>"
        )

    gnum = {g: f'{num["ch-reference"]}.{i}' for i, g in enumerate(groups, 1)}
    err_sections = []
    if scpi_errors:
        err_sections.append(("err-scpi", "SCPI Errors"))
    if errors:
        err_sections.append(("err-own", "Instrument Error Codes"))
    enum = {
        sid: f'{num.get("ch-errors", "")}.{i}'
        for i, (sid, _) in enumerate(err_sections, 1)
    }
    toc = ['<ul class="toc">']
    for cid, text in chapters:
        toc.append(toc_li(1, cid, num[cid], text))
        if cid == "ch-reference":
            toc.extend(toc_li(2, "grp-" + slug(g), gnum[g], g) for g in groups)
        if cid == "ch-errors":
            toc.extend(toc_li(2, sid, enum[sid], t) for sid, t in err_sections)
    toc.append("</ul>")

    body = [
        '<section class="cover">',
        f'<div class="product">{e(product)}</div>',
        '<div class="doctype">SCPI Programmers Manual</div>',
        '<div class="band"><div class="brand">M0WUT</div><div class="facts">',
        f"<div>SCPI Programmers Manual</div><div>Version {e(version)}</div>",
        f"<div>{today}</div></div></div></section>",
        '<section class="contents"><h1 class="plain" data-title="Contents">'
        "Contents</h1>" + "".join(toc) + "</section>",
        '<section class="chapter">' + h1("ch-conventions", "Conventions"),
        f"<p>{CONVENTIONS}</p>",
        "<p>This manual is generated from the documentation comments in the "
        f"firmware source, version {e(version)}"
        + (f', <a href="{e(repo_url)}">{e(repo_url)}</a>' if repo_url else "")
        + ". Each command shows where it is defined.</p></section>",
        '<section class="chapter">' + h1("ch-reference", "Command Reference"),
        "<p>This chapter describes every remote command, grouped by function. "
        'Chapter <a class="chref" href="#ch-list">'
        f'{num["ch-list"]}</a> lists them in alphabetical order.</p>',
    ]
    for g, cs in groups.items():
        body.append(
            f'<h2 id="grp-{slug(g)}"><span class="num">{gnum[g]}</span>{e(g)}</h2>'
            "<p>Available commands:</p>" + cmd_list(cs)
        )
        body.extend(command_block(c, by_key, codes) for c in cs)
    body.append("</section>")
    if err_sections:

        def h2(sid):
            t = dict(err_sections)[sid]
            return f'<h2 id="{sid}"><span class="num">{enum[sid]}</span>{e(t)}</h2>'

        body.append(
            '<section class="chapter">'
            + h1("ch-errors", "Error Codes")
            + "<p>Errors are reported in the SCPI error queue (read with "
            "<b>SYSTem:ERRor?</b>). Negative numbers are the SCPI-99 standard "
            "errors; positive numbers are the instrument's own Error Codes.</p>"
            + (
                h2("err-scpi")
                + f"<p>{SCPI_ERRORS_INTRO}</p>"
                + scpi_error_table(scpi_errors)
                if scpi_errors
                else ""
            )
            + (
                h2("err-own") + f"<p>{OWN_ERRORS_INTRO}</p>" + error_table(errors)
                if errors
                else ""
            )
            + "</section>"
        )
    alpha = sorted(commands, key=lambda c: (c.syntax.lstrip("*").upper(), c.form))
    lists, letter = [], None
    for c in alpha:
        first = c.syntax.lstrip("*")[:1].upper()
        if first != letter:
            if letter is not None:
                lists.append("</ul>")
            lists.append('<ul class="cmd-list alpha">')
            letter = first
        lists.append(f'<li><a href="#{cmd_id(c)}">{e(c.syntax)}</a></li>')
    lists.append("</ul>")
    body.append(
        '<section class="chapter">'
        + h1("ch-list", "List of Commands", "in alphabetical order")
        + "".join(lists)
        + "</section>"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{e(title)}</title><style>{css}</style></head><body>"
        + "\n".join(body)
        + "</body></html>"
    )


def readme_heading(root: Path):
    """(first '# ' heading, first paragraph after it) of the repo README, as the PCB
    pages show it."""
    readme = root / "README.md"
    if not readme.exists():
        return "", ""
    name, para = "", []
    for line in readme.read_text(errors="replace").splitlines():
        if not name:
            if line.startswith("# "):
                name = line[2:].strip()
            continue
        if line.startswith("#") or (not line.strip() and para):
            break
        if line.strip():
            para.append(line.strip())
    return name, " ".join(para)


def default_title(root: Path) -> str:
    name, _ = readme_heading(root)
    return f"{name} SCPI Commands" if name else "SCPI Command Reference"


def default_repo_url(root: Path) -> str:
    if os.environ.get("GITHUB_REPOSITORY"):
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        return f"{server}/{os.environ['GITHUB_REPOSITORY']}"
    try:
        url = subprocess.check_output(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return re.sub(
            r"\.git$", "", re.sub(r"^git@github\.com:", "https://github.com/", url)
        )
    except Exception:
        return ""


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--source",
        action="append",
        default=None,
        help="directory to scan (repeatable); default: current directory",
    )
    ap.add_argument("--out", default="build", help="output directory (default: build)")
    ap.add_argument(
        "--title", default=None, help='default: "<README first heading> SCPI Commands"'
    )
    ap.add_argument(
        "--version",
        default=None,
        help="defaults to the git version of the first --source",
    )
    ap.add_argument("--repo-url", default="")
    ap.add_argument("--pdf-name", default="scpi-manual.pdf")
    ap.add_argument(
        "--no-pdf", action="store_true", help="HTML only (no WeasyPrint needed)"
    )
    a = ap.parse_args(argv)

    a.source = a.source or ["."]
    root = Path(a.source[0])
    if a.title is None:
        a.title = default_title(root)
    if not a.repo_url:
        a.repo_url = default_repo_url(root)
    commands, errors, scpi_errors, problems = scan(a.source)
    for p in problems:
        print("ERROR:", p, file=sys.stderr)
    if problems:
        print(
            f"{len(problems)} problem(s) in SCPI documentation comments; "
            "fix them in the source.",
            file=sys.stderr,
        )
        return 1
    version = a.version or git_version(Path(a.source[0]))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    name, blurb = readme_heading(root)
    rev = git_rev(root)
    report = find_report(root)
    if report:
        text = report.read_text(errors="replace")
        page = (
            render_html_report(text, rev, a.repo_url)
            if report.suffix == ".html"
            else render_report(text, name or a.title, rev, a.repo_url)
        )
        (out / "report.html").write_text(page, encoding="utf-8")
    (out / "index.html").write_text(
        render_web(
            commands,
            errors,
            scpi_errors,
            name or a.title,
            blurb,
            version,
            rev,
            a.repo_url,
            a.pdf_name,
            report_link=report is not None,
        ),
        encoding="utf-8",
    )
    for f in ("style.css", "scpi.css"):
        shutil.copyfile(TEMPLATE / f, out / f)
    if not a.no_pdf:
        from weasyprint import HTML  # imported late so --no-pdf works without it

        HTML(
            string=render_pdf(
                commands, errors, scpi_errors, a.title, version, a.repo_url, name
            ),
            base_url=str(out),
        ).write_pdf(out / a.pdf_name)
    print(
        f"{len(commands)} commands, {len(errors)} error codes, "
        f'{len(scpi_errors)} SCPI errors -> {out / "index.html"}'
        + ("" if a.no_pdf else f", {out / a.pdf_name}")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
