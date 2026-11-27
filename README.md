# P0004-SW-003 - SCPI Manual Generator
Automatically generates PDF documentation for supported SCPI commands from comments in header files.

The source code is the only source of truth. Each SCPI command is documented in a structured comment next to where it is registered, and each Error Code comes from its `GTE_ERROR_CODE(...)` definition. None of this text is compiled into the firmware, so it uses no code space.

Used by GTE Core ([p0004-sw-002](https://github.com/M0WUT/p0004-sw-002_claude-firmware)) for the core commands, and by each Instrument repo, in the same format, for its Application commands.

## Running it

```sh
pip install -r requirements.txt
cd path/to/firmware-repo
python3 path/to/generate_manual.py
```

Every argument is optional. By default it scans the current folder (`--source`), writes to `build/` (`--out`), takes the title from the repo README's first heading plus " SCPI Commands" (`--title`), and takes the repo link from the GitHub Actions environment or the `origin` remote (`--repo-url`).

This writes `build/index.html` and `build/scpi-manual.pdf`. Pass `--source` more than once to scan several folders. `--no-pdf` produces HTML only, without WeasyPrint. The version defaults to the git version of the first `--source`, using the same scheme as the firmware: tag, `tag_dev<hash>`, or `<hash>`, plus `_dirty` if there are uncommitted changes.

**The generator fails (non-zero exit) on any malformed block, duplicate command, duplicate Error Code, or reference to an Error Code that isn't defined**, so mistakes break the CI build rather than producing a wrong manual.

## Documenting a command

Put a `/** @scpi ... */` block in any `.h`, `.hpp`, `.c` or `.cpp` file, normally right above the command's registration. Write one `key: value` per line:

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
 * example: SYST:GTE:PAR "Thermal","warn",62.5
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
| `errors` | no | Comma-separated Error Codes. Negative codes are SCPI-99's; positive codes must be defined by a `GTE_ERROR_CODE`. |
| `group` | no (default `General`) | Section heading in the manual. |
| `example` | repeatable | An example command line. |

## Defining an Error Code

In a Service's (or Helper's) error header:

```cpp
GTE_ERROR_CODE(EEPROM_CRC_FAILED, 101, WARNING, "CRC EEPROM read failed")
```

The arguments are name, code, severity (`WARNING` or `FATAL`), and default message. The firmware defines the macro; the generator only reads these lines. Codes are 100 × (ServiceId + 1) + n, with 0 = "No error" and 1–99 for Helpers.

## GitHub Actions

The code repo's workflow holds no logic. It checks out the repo (with tags, for the version), clones this repo, installs `requirements.txt`, runs `generate_manual.py` with no arguments, and deploys `build/` to GitHub Pages. Changes to the generator take effect on the next run, with no change to the code repos. [p0004-sw-002's `.github/workflows/scpi-manual.yml`](https://github.com/M0WUT/p0004-sw-002_claude-firmware/blob/main/.github/workflows/scpi-manual.yml) is the reference copy; in the repo settings, Pages must be set to deploy from GitHub Actions.
