# P0004-SW-003 - SCPI Manual Generator
Automatically generates PDF documentation for supported SCPI commands from comments in header files.

The source code is the only source of truth. Each SCPI command is documented in a structured comment next to where it is registered, each Error Code comes from its `GTE_ERROR_CODE(...)` definition, and each SCPI-99 error the firmware raises comes from its `GTE_SCPI_ERROR(...)` definition. None of this text is compiled into the firmware, so it uses no code space.

Used by GTE Core ([p0004-sw-002](https://github.com/M0WUT/p0004-sw-002_claude-firmware)) for the core commands, and by each Instrument repo, in the same format, for its Application commands.

## Running it

```sh
pip install -r requirements.txt
cd path/to/firmware-repo
python3 path/to/generate_manual.py
```

Every argument is optional. By default it scans the current folder (`--source`), writes to `build/` (`--out`), takes the title from the repo README's first heading plus " SCPI Commands" (`--title`), and takes the repo link from the GitHub Actions environment or the `origin` remote (`--repo-url`).

This writes `build/index.html` and `build/scpi-manual.pdf`. Pass `--source` more than once to scan several folders. `--no-pdf` produces HTML only, without WeasyPrint. The version defaults to the git version of the first `--source`, using the same scheme as the firmware: tag, `tag_dev<hash>`, or `<hash>`, plus `_dirty` if there are uncommitted changes.

Folders containing a `.scpi-ignore` file (for example test-only code) are not scanned, nor are dot-folders.

**The generator fails (non-zero exit) on any malformed block, duplicate command, duplicate Error Code, or reference to an Error Code or SCPI error that isn't defined**, so mistakes break the CI build rather than producing a wrong manual.

## Documenting a command

Put a `/** @scpi ... */` block in any `.h`, `.hpp`, `.c`, `.cc` or `.cpp` file, normally right above the command's registration. Write one `key: value` per line:

```cpp
/** @scpi
 * command: SYSTem:GTE:PARameter
 * form: set
 * syntax: SYSTem:GTE:PARameter "<service>","<parameter>",<value>|MIN|MAX|DEF
 * brief: Set a Config Parameter of a Service.
 * details: Runs the same checks as the web page; Reset-mode parameters take effect after a restart.
 * param: service | string | Service name, as listed by SYSTem:GTE:CATalog?
 * param: parameter | string | Config Parameter id, as listed by SYSTem:GTE:PARameter:CATalog?
 * param: value | number, boolean or string | New value; MIN, MAX or DEF where the parameter has them
 * errors: -224, -221
 * group: Generic settings
 * example: SYST:GTE:PAR "CORE","logLevel",DEBUG | Sets the CORE Service's Log level to DEBUG.
 */
```

| Key | Required | Meaning |
|---|---|---|
| `command` | yes | Header in long form; the upper-case letters are the short form (`SYSTem` → `SYST`). |
| `form` | no (default `set`) | `set`, `query` or `event` (a command with no parameters, such as `*RST`). Document a set and its query as two blocks. |
| `syntax` | no | Full syntax line; defaults to the command (plus `?` for queries). |
| `brief` | yes | One sentence. |
| `details` | no | More text; continuation lines without a `key:` are appended here. |
| `param` | repeatable | `name \| type \| description` |
| `response` | queries only | What a query returns. |
| `errors` | no | Comma-separated Error Codes. Negative codes are SCPI-99's and must be defined by a `GTE_SCPI_ERROR` (any -100 to -499 is accepted if the sources define none, as in an Instrument repo); positive codes must be defined by a `GTE_ERROR_CODE`. |
| `group` | no (default `General`) | Section heading in the manual. |
| `example` | repeatable | A worked example with real values: `command \| explanation`, or for a query (the command contains `?`) `query \| response \| explanation`. The explanation says what is being set, or what the response means. |

### The `APPLication` root

Every Instrument has exactly one Application Service, and **all of its SCPI commands sit under `APPLication:`** (short form `APPL`), the same keyword GTE Core uses for the Application in `SYSTem:GTE:APPLication:…`. For example: `APPLication:GNSS:FIX`, `APPLication:FETCh#:FREQuency`. The root is reserved for that: GTE Core never uses it.

The generator enforces this. Sources that define `GTE_SCPI_ERROR`s are GTE Core, where any command under `APPL…` fails the run. Sources without any are an Instrument repo, where every command must start with exactly `APPLication:`, and anything else (including IEEE 488.2 `*` commands, which are Core's) fails the run.

## Defining an Error Code

In a Service's (or Helper's) error header:

```cpp
GTE_ERROR_CODE(kEepromCrcFailed, 101, kWarning, "CRC EEPROM read failed");
```

The arguments are name, code, severity (`kWarning`/`kFatal`, or `WARNING`/`FATAL`), and default message. The firmware defines the macro; the generator only reads these lines. A definition may span lines, and the message may be split into adjacent string literals (as clang-format wraps long ones). Codes are 100 × (ServiceId + 1) + n, with 0 = "No error" and 1–99 for Helpers.

## Defining a SCPI error

Each SCPI-99 standard error the firmware raises is defined once, with the text the manual gives for when it happens:

```cpp
GTE_SCPI_ERROR(kUndefinedHeader, -113, "Undefined header",
               "The command header is not one the instrument knows.")
```

The arguments are name, code (-100 to -499), the standard message, and when it happens. The firmware defines the macro (and drops the last argument, so it uses no code space); the generator only reads these lines, with the same layout rules as `GTE_ERROR_CODE`. The manual lists them in a "SCPI errors" table, with the class (Command, Execution, Device-specific or Query) taken from the code.

## Styling

`webpage_template/style.css` is a verbatim copy of the PCB repos' page style (p0002-sw-001_kicad-releaser); `scpi.css` adds the command reference. `print.css` styles the PDF, laid out like the Rohde & Schwarz SCPI Programmers Manuals (cover, contents with page numbers, numbered chapters, running header and footer, ruled command entries with hanging *Parameters / Return values / Usage* labels, and an alphabetical list of commands) in the M0WUT colours. The web page uses the same command layout.

## Installation

To publish a repo's SCPI manual to GitHub Pages on every push to `main`:

* Enable GitHub Actions as the source for GitHub Pages
1) Open the repo on GitHub
2) Settings, Pages, Build and deployment
3) Set Source to "GitHub Actions"

* Copy the `github` folder into the code repo as `.github`, so that `scpi-manual.yml` ends up at `<top level git repo>/.github/workflows/scpi-manual.yml`. It isn't stored as `.github` here, because then the workflow would run on this repo.

* Don't worry about the rest of the source code: the workflow clones this repo fresh on every run, so changes to the generator take effect without touching the code repos.

The web page uses the same layout and `webpage_template/style.css` as the PCB repos' pages ([p0002-sw-001_kicad-releaser](https://github.com/M0WUT/p0002-sw-001_kicad-releaser)). `scpi.css` adds the styles for the command reference.
