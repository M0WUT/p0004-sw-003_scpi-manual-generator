#!/usr/bin/env python3
"""Generate an SCPI command manual (HTML + PDF) from structured comments in source files.

The source code is the only source of truth: every command is documented in a
`/** @scpi ... */` comment next to where it is registered, and every Error Code
comes from a `GTE_ERROR_CODE(...)` definition. See README.md for the formats.

Usage (run from the root of the code repo; every option has a sensible default):
    python3 generate_manual.py [--source DIR ...] [--out build] [--title T] [--version V] [--repo-url URL]

Defaults: --source . (the current repo), --out build, title from the repo README's first heading,
version from git (same scheme as the firmware), repo URL from GitHub Actions or the git remote.
Writes <out>/index.html and <out>/<pdf-name>.pdf. Exits non-zero if any block is malformed.

All the logic lives here so that code repos' workflows stay minimal and never need
editing when the generator changes.
"""
import argparse
import datetime
import html
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

SOURCE_SUFFIXES = {'.h', '.hpp', '.c', '.cpp'}
# A block must start its line (so prose that merely mentions the syntax is ignored)
BLOCK_RE = re.compile(r'^[ \t]*/\*\*\s*@scpi\b(.*?)\*/', re.S | re.M)
ERROR_RE = re.compile(r'GTE_ERROR_CODE\(\s*(\w+)\s*,\s*(-?\d+)\s*,\s*(\w+)\s*,\s*"((?:[^"\\]|\\.)*)"\s*\)')
SINGLE_KEYS = {'command', 'form', 'syntax', 'brief', 'response', 'group', 'since', 'details'}
MULTI_KEYS = {'param', 'errors', 'example'}
FORMS = {'set', 'query', 'event'}


@dataclass
class Command:
    file: str
    line: int
    command: str = ''
    form: str = 'set'
    syntax: str = ''
    brief: str = ''
    details: str = ''
    response: str = ''
    group: str = 'General'
    since: str = ''
    params: list = field(default_factory=list)   # (name, type, description)
    errors: list = field(default_factory=list)   # ints
    examples: list = field(default_factory=list)


@dataclass
class ErrorCode:
    file: str
    name: str
    code: int
    severity: str
    message: str


def short_form(command: str) -> str:
    """SCPI convention: the upper-case letters of each keyword are its short form (SYSTem -> SYST)."""
    out = []
    for part in re.split(r'([:\s?])', command):
        if re.fullmatch(r'\*?[A-Za-z]+\d*', part or '') and not part.startswith('*'):
            short = ''.join(c for c in part if c.isupper() or c.isdigit())
            out.append(short or part)
        else:
            out.append(part)
    return ''.join(out)


def parse_block(text: str, file: str, line: int, problems: list) -> Command:
    cmd = Command(file=file, line=line)
    for raw in text.splitlines():
        s = raw.strip().lstrip('*').strip()
        if not s:
            continue
        if ':' not in s or not re.match(r'^[a-z]+\s*:', s):
            # continuation of the previous free-text key (details)
            cmd.details = (cmd.details + ' ' + s).strip()
            continue
        key, _, val = s.partition(':')
        key, val = key.strip(), val.strip()
        if key in SINGLE_KEYS:
            setattr(cmd, key, val)
        elif key == 'param':
            bits = [b.strip() for b in val.split('|')]
            if len(bits) != 3:
                problems.append(f'{file}:{line}: param needs "name | type | description": {val}')
                continue
            cmd.params.append(tuple(bits))
        elif key == 'errors':
            for e in re.split(r'[,\s]+', val):
                if e:
                    try:
                        cmd.errors.append(int(e))
                    except ValueError:
                        problems.append(f'{file}:{line}: error code is not a number: {e}')
        elif key == 'example':
            cmd.examples.append(val)
        else:
            problems.append(f'{file}:{line}: unknown key "{key}"')
    if not cmd.command:
        problems.append(f'{file}:{line}: @scpi block without "command:"')
    if not cmd.brief:
        problems.append(f'{file}:{line}: {cmd.command or "?"}: missing "brief:"')
    if cmd.form not in FORMS:
        problems.append(f'{file}:{line}: {cmd.command}: form must be one of {sorted(FORMS)}')
    if cmd.form == 'query' and not cmd.response:
        problems.append(f'{file}:{line}: {cmd.command}: queries need "response:"')
    if not cmd.syntax:
        cmd.syntax = cmd.command + ('?' if cmd.form == 'query' and not cmd.command.endswith('?') else '')
    return cmd


def scan(sources):
    commands, errors, problems = [], [], []
    for src in sources:
        root = Path(src)
        for p in sorted(root.rglob('*')):
            if p.suffix not in SOURCE_SUFFIXES or any(part.startswith('.') for part in p.relative_to(root).parts):
                continue
            text = p.read_text(errors='replace')
            rel = str(p.relative_to(root))
            for m in BLOCK_RE.finditer(text):
                commands.append(parse_block(m.group(1), rel, text.count('\n', 0, m.start()) + 1, problems))
            for m in ERROR_RE.finditer(text):
                errors.append(ErrorCode(rel, m.group(1), int(m.group(2)), m.group(3), bytes(m.group(4), 'utf-8').decode('unicode_escape')))
    seen = {}
    for c in commands:
        key = (c.command.upper(), c.form)
        if key in seen:
            problems.append(f'{c.file}:{c.line}: {c.command} ({c.form}) is also documented at {seen[key]}')
        seen[key] = f'{c.file}:{c.line}'
    known = {e.code for e in errors} | set(range(-499, 0))  # negative codes are SCPI-99's
    for c in commands:
        for e in c.errors:
            if e not in known:
                problems.append(f'{c.file}:{c.line}: {c.command}: error {e} is not defined by any GTE_ERROR_CODE')
    codes = {}
    for e in errors:
        if e.code in codes:
            problems.append(f'{e.file}: error code {e.code} defined twice ({codes[e.code]} and {e.name})')
        codes[e.code] = e.name
    return commands, errors, problems


def git_version(repo: Path) -> str:
    """Same scheme as sw-001's version_numbering.py: tag, else <tag>_dev<hash>, else <hash>; _dirty if modified."""
    def git(*a):
        return subprocess.check_output(['git', '-C', str(repo), *a], text=True, stderr=subprocess.DEVNULL).strip()
    try:
        h = git('rev-parse', '--short', 'HEAD')
    except Exception:
        return 'unknown'
    try:
        tag = git('describe', '--tags', '--abbrev=0')
        n = int(git('rev-list', '--count', f'{tag}..HEAD'))
        v = tag if n == 0 else f'{tag}_dev{h}'
    except Exception:
        v = h
    try:
        if git('status', '--porcelain'):
            v += '_dirty'
    except Exception:
        pass
    return v


CSS = """
@page { size: A4; margin: 18mm 16mm 18mm 16mm;
  @bottom-left { content: string(doctitle); font: 8pt 'DejaVu Sans', sans-serif; color: #777; }
  @bottom-right { content: counter(page) " / " counter(pages); font: 8pt 'DejaVu Sans', sans-serif; color: #777; } }
:root { --accent: #b86e00; --ink: #1d1d1d; --muted: #666; --line: #ddd; --code: #f4f1ec; }
body { font: 10pt/1.45 'DejaVu Sans', 'Helvetica', sans-serif; color: var(--ink); margin: 0 auto; max-width: 900px; padding: 0 16px; }
h1 { string-set: doctitle content(); font-size: 22pt; margin: 0 0 2mm; color: var(--accent); }
h2 { font-size: 14pt; border-bottom: 2px solid var(--accent); padding-bottom: 1mm; margin-top: 8mm; break-after: avoid; }
h3 { font: 600 11pt 'DejaVu Sans Mono', monospace; margin: 5mm 0 1mm; break-after: avoid; }
.meta { color: var(--muted); font-size: 9pt; }
.cmd { break-inside: avoid; border-left: 3px solid var(--line); padding-left: 3mm; margin-bottom: 4mm; }
code, .syntax { font-family: 'DejaVu Sans Mono', monospace; font-size: 9pt; }
.syntax { background: var(--code); padding: 1.5mm 2mm; display: block; white-space: pre-wrap; }
.form { display: inline-block; font: 600 7.5pt 'DejaVu Sans', sans-serif; text-transform: uppercase; letter-spacing: .05em; color: #fff; background: var(--accent); padding: 0 1.5mm; border-radius: 2px; vertical-align: middle; }
table { border-collapse: collapse; width: 100%; margin: 1mm 0 2mm; font-size: 9pt; }
th, td { text-align: left; border-bottom: 1px solid var(--line); padding: 1mm 2mm 1mm 0; vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
.toc a { color: var(--ink); text-decoration: none; } .toc li { margin: .5mm 0; }
.pdf-link { display: inline-block; margin: 3mm 0; padding: 2mm 4mm; background: var(--accent); color: #fff; text-decoration: none; border-radius: 3px; }
@media print { .pdf-link { display: none; } }
"""


def render(commands, errors, title, version, repo_url, pdf_name):
    e = html.escape
    groups = {}
    for c in commands:  # source order: files by path, blocks as written
        groups.setdefault(c.group, []).append(c)
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    out = [f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
           f'<title>{e(title)}</title><style>{CSS}</style></head><body>',
           f'<h1>{e(title)}</h1>',
           f'<p class="meta">Version {e(version)} · generated {now} from source comments'
           + (f' in <a href="{e(repo_url)}">{e(repo_url)}</a>' if repo_url else '') + '</p>',
           f'<a class="pdf-link" href="{e(pdf_name)}">Download PDF</a>',
           '<h2>Contents</h2><ul class="toc">']
    for g, cs in groups.items():
        out.append(f'<li><a href="#{e(slug(g))}">{e(g)}</a> ({len(cs)})</li>')
    if errors:
        out.append('<li><a href="#error-codes">Error codes</a></li>')
    out.append('</ul>')
    out.append('<h2>Conventions</h2><p>Keywords are shown in long form; the upper-case letters are the short form '
               '(e.g. <code>SYSTem</code> may be sent as <code>SYST</code>). Commands are case-insensitive. '
               'Send one command per line, terminated with a line feed; every query returns one line terminated with a line feed. '
               'Negative error numbers are SCPI-99 standard errors; positive numbers are the instrument\'s own Error Codes.</p>')
    for g, cs in groups.items():
        out.append(f'<h2 id="{e(slug(g))}">{e(g)}</h2>')
        for c in cs:
            out.append(f'<div class="cmd"><h3>{e(c.command)} <span class="form">{e(c.form)}</span></h3>')
            out.append(f'<p>{e(c.brief)}</p>')
            if c.details:
                out.append(f'<p>{e(c.details)}</p>')
            out.append(f'<span class="syntax">{e(c.syntax)}</span>')
            sf = short_form(c.syntax)
            if sf != c.syntax:
                out.append(f'<p class="meta">Short form: <code>{e(sf)}</code></p>')
            if c.params:
                out.append('<table><tr><th>Parameter</th><th>Type</th><th>Description</th></tr>'
                           + ''.join(f'<tr><td><code>{e(n)}</code></td><td>{e(t)}</td><td>{e(d)}</td></tr>' for n, t, d in c.params) + '</table>')
            if c.response:
                out.append(f'<p><b>Response:</b> {e(c.response)}</p>')
            if c.errors:
                out.append('<p><b>Errors:</b> ' + ', '.join(f'<code>{x}</code>' for x in c.errors) + '</p>')
            for ex in c.examples:
                out.append(f'<p class="meta">Example: <code>{e(ex)}</code></p>')
            out.append(f'<p class="meta">Defined in {e(c.file)}:{c.line}</p></div>')
    if errors:
        out.append('<h2 id="error-codes">Error codes</h2><table><tr><th>Code</th><th>Severity</th><th>Message</th><th>Name</th></tr>')
        for x in sorted(errors, key=lambda x: x.code):
            out.append(f'<tr><td><code>{x.code}</code></td><td>{e(x.severity.title())}</td><td>{e(x.message)}</td><td><code>{e(x.name)}</code></td></tr>')
        out.append('</table>')
    out.append('</body></html>')
    return '\n'.join(out)


def default_title(root: Path) -> str:
    readme = root / 'README.md'
    if readme.exists():
        for line in readme.read_text(errors='replace').splitlines():
            if line.startswith('# '):
                return line[2:].strip() + ' SCPI Commands'
    return 'SCPI Command Reference'


def default_repo_url(root: Path) -> str:
    if os.environ.get('GITHUB_REPOSITORY'):
        return f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ['GITHUB_REPOSITORY']}"
    try:
        url = subprocess.check_output(['git', '-C', str(root), 'remote', 'get-url', 'origin'], text=True, stderr=subprocess.DEVNULL).strip()
        return re.sub(r'\.git$', '', re.sub(r'^git@github\.com:', 'https://github.com/', url))
    except Exception:
        return ''


def slug(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--source', action='append', default=None, help='directory to scan (repeatable); default: current directory')
    ap.add_argument('--out', default='build', help='output directory (default: build)')
    ap.add_argument('--title', default=None, help='default: "<README first heading> SCPI Commands"')
    ap.add_argument('--version', default=None, help='defaults to the git version of the first --source')
    ap.add_argument('--repo-url', default='')
    ap.add_argument('--pdf-name', default='scpi-manual.pdf')
    ap.add_argument('--no-pdf', action='store_true', help='HTML only (no WeasyPrint needed)')
    a = ap.parse_args(argv)

    a.source = a.source or ['.']
    root = Path(a.source[0])
    if a.title is None:
        a.title = default_title(root)
    if not a.repo_url:
        a.repo_url = default_repo_url(root)
    commands, errors, problems = scan(a.source)
    for p in problems:
        print('ERROR:', p, file=sys.stderr)
    if problems:
        print(f'{len(problems)} problem(s) in SCPI documentation comments; fix them in the source.', file=sys.stderr)
        return 1
    version = a.version or git_version(Path(a.source[0]))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    page = render(commands, errors, a.title, version, a.repo_url, a.pdf_name)
    (out / 'index.html').write_text(page, encoding='utf-8')
    if not a.no_pdf:
        from weasyprint import HTML  # imported late so --no-pdf works without it
        HTML(string=page, base_url=str(out)).write_pdf(out / a.pdf_name)
    print(f'{len(commands)} commands, {len(errors)} error codes -> {out / "index.html"}' + ('' if a.no_pdf else f', {out / a.pdf_name}'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
