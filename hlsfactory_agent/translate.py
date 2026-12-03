"""Agentic translation of a standalone HLS design from one tool dialect to another.

The first supported flow is Vitis HLS -> Catapult HLS. The translation itself is done by the
same Pi coding agent used for extraction (see ``core.py``); this module adds a target
description table, a prompt built from that table, deterministic post-checks, and a run
class that mirrors ``HLSFactoryAgentRun`` but takes a local design directory as input.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import docker
from docker.models.containers import Container

from hlsfactory_agent.tools import installation
from hlsfactory_agent.spec import PragmaRule as PragmaRule
from hlsfactory_agent.spec import SynthResult as SynthResult
from hlsfactory_agent.spec import TargetSpec
from hlsfactory_agent.targets.catapult import (
    CATAPULT,
    directive_template,
    load_directive_rules as load_directive_rules,
    render_catapult_run_tcl,
    render_directives,
)
from hlsfactory_agent.targets.bambu import BAMBU, render_bambu_driver
from hlsfactory_agent.targets.dynamatic import DYNAMATIC, render_dynamatic_driver
from hlsfactory_agent.targets.altera import ALTERA, render_altera_driver
from hlsfactory_agent.targets.xlscc import XLSCC, render_xlscc_driver
from hlsfactory_agent.utils import load_jsonl_text

DIR_CURRENT = Path(__file__).resolve().parent
DIR_VITIS_HLS_INCLUDE = DIR_CURRENT / "vitis_hls_include"
DIR_AC_TYPES_INCLUDE = DIR_CURRENT / "ac_types_include"
DIR_TARGETS = DIR_CURRENT / "targets"
DIR_XLS_EMU_INCLUDE = DIR_CURRENT / "xls_emu_include"

DOCKER_IMAGE_NAME = "hlsfactory-agent"
TB_RUN_TIMEOUT_S = 120  # one limit for the oracle, the check and the agent's own testbench run
# a line that is nothing but a FAIL verdict (`FAIL`, `*** Test FAILED ***`); `FAIL: 0` or `failures: 0` is not one
_RE_FAIL_LINE = re.compile(r"^[\s*#=!-]*(?:test\s+)?fail(?:ed|ure)?[\s*#=!.-]*$", re.IGNORECASE)


def oracle_fail_line(output: str) -> str:
    """The first bare FAIL verdict line in a testbench's output, or '' (a testbench that prints FAIL and exits 0 did not pass)."""
    return next((l.strip() for l in output.splitlines() if _RE_FAIL_LINE.match(l)), "")

CONTAINER_RUN_AREA = "/workspace/run_area"
INPUT_DIR_NAME = "input_design"
OUTPUT_DIR_NAME = "output_design"
# OpenRouter models newer than Pi's built-in list; Pi silently falls back to another model for an unknown id.
# Fields follow Pi's entry for deepseek/deepseek-v4-flash; prices are USD per million tokens from OpenRouter.
PI_EXTRA_MODELS = {
    "deepseek/deepseek-v4.1-flash": {
        "name": "DeepSeek: DeepSeek V4.1 Flash", "api": "openai-completions", "baseUrl": "https://openrouter.ai/api/v1",
        "compat": {"requiresReasoningContentOnAssistantMessages": True, "thinkingFormat": "deepseek"},
        "reasoning": True, "input": ["text"], "cost": {"input": 0.01584, "output": 0.891, "cacheRead": 0.0054, "cacheWrite": 0},
        "contextWindow": 1048576, "maxTokens": 384000,
    },
}
PI_AGENT_DIR = ".pi/agent"  # under the run area; holds models.json

SOURCE_SUFFIXES = (".cpp", ".cc", ".c", ".h", ".hpp")


# --------------------------------------------------------------------------------------
# Target descriptions
# --------------------------------------------------------------------------------------


TARGETS: dict[str, TargetSpec] = {CATAPULT.name: CATAPULT, XLSCC.name: XLSCC, BAMBU.name: BAMBU, DYNAMATIC.name: DYNAMATIC, ALTERA.name: ALTERA}


def get_target(name: str) -> TargetSpec:
    try:
        return TARGETS[name]
    except KeyError as e:
        raise ValueError(f"Unknown translation target `{name}`. Known: {sorted(TARGETS)}") from e


def feasibility(scan: dict, target: TargetSpec) -> list[dict]:
    blocked = []
    for t in scan.get("types", []):
        if t["kind"] in target.blocking_types and Path(t["file"]).name != "testbench.cpp":
            blocked.append(
                {"kind": t["kind"], "file": t["file"], "line": t["line"], "reason": f"{target.display_name} cannot represent `{t['kind']}`"}
            )
    return blocked


def untranslatable_check_data(blockers: list[dict], target: TargetSpec) -> dict:
    not_run = {"exit_code": None, "output": "not run: untranslatable"}
    return {
        "untranslatable": blockers,
        "static": {"passed": False, "checks": {}, "failures": [f"untranslatable for {target.name}: {b['reason']}" for b in blockers], "leftovers": []},
        "container": {"cpp_files": [], "syntax_check": {}, "syntax_all_ok": False, "testbench_build": not_run, "testbench_run": not_run, "testbench_ok": False},
        "attempts": [],
        "attempts_used": 0,
        "passed": False,
    }


# --------------------------------------------------------------------------------------
# Driver script rendering
# --------------------------------------------------------------------------------------


def render_driver(target: TargetSpec, top: str, sources: list[str], testbench: str | None) -> str:
    if target.name == "xlscc":
        return render_xlscc_driver(top, sources)
    if target.name == "bambu":
        return render_bambu_driver(top, sources)
    if target.name == "dynamatic":
        return render_dynamatic_driver(top, sources)
    if target.name == "altera":
        return render_altera_driver(top, sources, testbench)
    return render_catapult_run_tcl(top, sources, testbench)


def compile_commands(target: TargetSpec) -> tuple[str, str]:
    """(syntax check, testbench build) compiler prefixes. A C target is checked as C, the way its tool compiles
    the kernel, and its test program is built as C++ the way Dynamatic's co-simulation builds it. A target the
    host clang cannot compile (SYCL) names its own compiler in `check_commands`."""
    if target.check_commands:
        return target.check_commands
    if target.language == "c":
        return f"clang -std={target.cxx_std_check}", "clang++ -std=c++17 -x c++"
    return f"clang++ -std={target.cxx_std_check}", f"clang++ -std={target.cxx_std_check}"


# --------------------------------------------------------------------------------------
# Prompt
# --------------------------------------------------------------------------------------


def _format_pragma_table(target: TargetSpec) -> str:
    rows = []
    for rule in target.pragma_rules:
        tgt = rule.target if rule.target is not None else "DROP (no equivalent)"
        row = f"- `{rule.source}` -> `{tgt}`; placement: {rule.placement}"
        if rule.note:
            row += f"; note: {rule.note}"
        rows.append(row)
    return "\n".join(rows)


def _format_map(m: dict[str, str]) -> str:
    return "\n".join(f"- `{k}` -> `{v}`" for k, v in m.items())


def build_translate_prompt(design_name: str, target: TargetSpec, prepass: bool = False) -> str:
    inc = " ".join(f"-I{CONTAINER_RUN_AREA}/{name}" for name in target.include_dir_names)
    out = f"{CONTAINER_RUN_AREA}/{OUTPUT_DIR_NAME}"
    driver_example = render_driver(target, "<top_function>", ["<kernel>.cpp"], "testbench.cpp")
    syntax_cc, build_cc = compile_commands(target)
    src_glob = "*.c" if target.language == "c" else "*.cpp"
    tb_rule = (
        "- The testbench becomes `main()` in the kernel file (`<top_function>.c`); it keeps every check and returns 0 on success, 1 on failure.\n"
        if target.language == "c" else
        "- Apply the same translation to the testbench. The testbench must keep its checks and still return 0 on success and 1 on failure.\n"
    )
    required = (f"`<top_function>.c`, `{target.driver_file}`, `translation_report.md`, and `compile_log.txt`; no `testbench.cpp`"
                if target.language == "c" else
                f"at least one .cpp source, `testbench.cpp`, `{target.driver_file}`, `translation_report.md`, and `compile_log.txt`")
    if prepass:
        step2 = (
            "### Step 2: A mechanical pre-pass already ran\n"
            f"'./{OUTPUT_DIR_NAME}' already contains every input file with headers, types, and loop pragmas rewritten by a script, "
            "and `rewrite_log.json` listing what it changed, what it dropped, and a `residue` list of what it could not handle.\n"
            "- Read `rewrite_log.json` first. Fix every residue item by hand.\n"
            "- Review the moved pragmas: the script places a loop pragma on the line before the nearest loop header; correct any it placed wrongly.\n"
            "- Do not redo the mechanical work; do verify it in Step 6.\n"
            + ("- Change only the lines a residue item names and the few lines around them. Every other line of the pre-pass output is "
               "already legal: leave it exactly as it is, with no renaming, reformatting or comment edits. You may add new lines anywhere.\n"
               if target.fence else
               "- The pre-pass only swapped headers, types and loop pragmas; the output is still C++ in several files. The rest of the "
               "translation (one C file named after the top, `main()` with CALL_KERNEL, inlining, hoisted local arrays, Step 3) is yours.\n")
            + "- `synth.tcl` was intentionally not copied; the output gets its own driver script (Step 7).\n"
            + (f"- `{target.driver_file}` and `directives.json` were generated from the input's resource pragmas. "
               f"Do NOT rewrite `{target.driver_file}` from scratch. For every line in it starting with `# UNRESOLVED`, "
               f"work out the numeric value (the expression and the #defines are in `{CONTAINER_RUN_AREA}/scan.json`), "
               "replace that whole comment line with the finished directive; if the reason in parentheses says the directive does not apply "
               "(array size unknown or over the register threshold), delete the line instead. Leave every other line alone.\n"
               if target.directive_rules else "")
        )
    else:
        step2 = (
            "### Step 2: Copy everything into the output folder\n"
            f"- Copy every file from './{INPUT_DIR_NAME}' into './{OUTPUT_DIR_NAME}', including data files and README.\n"
            "- Do not copy `synth.tcl`; the output gets its own driver script (Step 7).\n"
        )
    return (
        f"Translate the Vitis HLS design in './{INPUT_DIR_NAME}' (design name: `{design_name}`) into an "
        f"equivalent {target.display_name} design in './{OUTPUT_DIR_NAME}' in the current working directory.\n"
        "\n"
        "The input is a standalone, already-extracted Vitis HLS design: sources, headers, a testbench, and a "
        "`synth.tcl` whose `set_top` line names the top-level function. The output must be the SAME design, "
        f"same algorithm, same function names, same numerics, expressed in {target.display_name} form.\n"
        "\n"
        "## Steps\n"
        "\n"
        "### Step 1: Inspect the input\n"
        f"- List './{INPUT_DIR_NAME}' and read every source, header, the testbench, and `synth.tcl`.\n"
        "- Identify the top-level function from the `set_top` line.\n"
        "- Write down every `#pragma HLS` line and every Vitis type or header you find. You will account for each one in the report.\n"
        f"- `{CONTAINER_RUN_AREA}/scan.json` lists every `#pragma HLS` kind, vendor type, and header in the input with counts. "
        "Every pragma kind listed there must appear in your report, translated or DROPPED.\n"
        "\n"
        + step2 +
        "\n"
        "### Step 3: Translate headers and types\n"
        "Headers:\n"
        f"{_format_map(target.header_map)}\n"
        "Types and operations:\n"
        f"{_format_map(target.type_map)}\n"
        "Rules:\n" + "\n".join(f"- {r}" for r in target.extra_rules) + "\n"
        + tb_rule +
        "\n"
        "### Step 4: Translate pragmas\n"
        "Placement differs between the tools. Vitis pragmas sit INSIDE the loop body; "
        f"{target.display_name} loop pragmas sit on the line BEFORE the loop. Move them.\n"
        f"{_format_pragma_table(target)}\n"
        "\n"
        "### Step 5: Mark the top-level function\n"
        + (f"- Put `{target.top_marker}` on the line directly before the top-level function definition in the source file (not the header).\n"
           if target.top_marker else
           "- No top marker: the kernel file is named after the top function and `main()` calls it through CALL_KERNEL.\n"
           if target.language == "c" else
           f"- {target.display_name} has no top marker: the driver's top name must be the function the testbench calls.\n")
        +
        "\n"
        "### Step 6: Compile-check and run the testbench\n"
        f"For every {src_glob} file in the output folder run:\n"
        "```\n"
        f"{syntax_cc} {inc} -I{out} -w -fsyntax-only <file>\n"
        "```\n"
        "Then build and run the testbench with a timeout:\n"
        "```\n"
        f"cd {out} && {build_cc} {inc} -I{out} -w {src_glob} -o testbench.out && timeout {TB_RUN_TIMEOUT_S}s ./testbench.out\n"
        "```\n"
        "- Record the commands and their results in `compile_log.txt` in the output folder.\n"
        "- If compilation or the testbench fails, fix the translation and retry, up to 3 times. Never weaken the testbench to make it pass.\n"
        "- Never run a binary without a timeout.\n"
        "\n"
        "### Step 7: Write the driver script\n"
        f"Create `{target.driver_file}` in the output folder. Use exactly this structure, filling in the top function and the "
        "source file names (for Catapult: one `solution file add` line per source file and the testbench with `-exclude true`; "
        "for xlscc: the kernel sources only, never the testbench, and make the script executable; "
        "for Dynamatic: only the `set-src` line changes, to `/work/<top_function>.c`; "
        "for Altera: every .cpp file including `testbench.cpp`, which submits the kernel):\n"
        "```\n"
        f"{driver_example}"
        "```\n"
        "\n"
        "### Step 8: Write the translation report\n"
        "Create `translation_report.md` in the output folder with three tables:\n"
        "1. Every original `#pragma HLS` line: file, original text, what it became, or DROPPED with the reason.\n"
        "2. Every type or header change: original, replacement.\n"
        "3. Anything that could change behavior or performance, for example rounding modes, dropped partitions, dropped dependence pragmas.\n"
        "State at the end whether the testbench passed.\n"
        "\n"
        "## Hard Rules\n"
        "- Do not change the algorithm, loop structure, bit widths, signedness, or rounding behavior.\n"
        + ("- Do not rename functions or reorder function arguments. Only their types change; hoisted local arrays are appended after them.\n"
           if target.language == "c" else
           "- Do not rename functions or reorder function arguments. Only their types change.\n") +
        "- No Vitis identifiers may remain in the output: no `ap_int`, `ap_uint`, `ap_fixed`, `hls::stream`, no `#pragma HLS`, no Vitis headers.\n"
        "- Do not delete testbench checks or replace them with placeholders.\n"
        "- Do not change the testbench's printed text: every string literal in the testbench stays byte for byte, even one that "
        "names a Vitis type; its output is compared line by line with the original's.\n"
        "- Start immediately. Do not only describe the steps.\n"
        "\n"
        "## Pre-Ending Checklist (MANDATORY)\n"
        f"1. `grep -rnE 'ap_int|ap_uint|ap_fixed|hls::stream|pragma HLS' {out}` prints nothing.\n"
        f"2. `{out}` contains {required}.\n"
        f"3. The syntax check passed for every {src_glob} file and the testbench ran and exited 0, or the report explains exactly why not.\n"
        "Do NOT terminate until all checks pass or are explained in the report.\n"
    )


# --------------------------------------------------------------------------------------
# Deterministic post-checks
# --------------------------------------------------------------------------------------


def _iter_source_files(dir_design: Path) -> list[Path]:
    return sorted(
        p for p in dir_design.rglob("*") if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES
    )


def find_top_from_synth_tcl(dir_design: Path) -> str | None:
    tcl = dir_design / "synth.tcl"
    if not tcl.exists():
        return None
    m = re.search(r"^\s*set_top\s+(\S+)", tcl.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    return m.group(1) if m else None


def repair_top(dir_design: Path) -> dict:
    """Extraction sometimes writes `set_top <folder name>` for a function that does not exist, which fails Vitis,
    the top marker and the scan. When exactly one function defined in the DUT sources is called from the
    testbench, `set_top` is rewritten to it. Returns what was found and whether anything changed."""
    from hlsfactory_agent.scan import SOURCE_SUFFIXES as _sfx  # noqa: F401  (same suffix set)

    top = find_top_from_synth_tcl(dir_design)
    dut = [p for p in Path(dir_design).rglob("*") if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES and p.name != "testbench.cpp"]
    defined: set[str] = set()
    for p in dut:
        defined |= {m.group(1) for m in re.finditer(r"(?m)^[ \t]*(?:template\s*<[^>]*>\s*)?[A-Za-z_][\w:<>,\s\*&]*?\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", p.read_text(encoding="utf-8", errors="replace"))}
    defined -= {"if", "for", "while", "switch", "main"}
    tb = dir_design / "testbench.cpp"
    if top in defined or not tb.exists():
        return {"top": top, "repaired": False}
    called = [f for f in defined if re.search(r"\b" + re.escape(f) + r"\s*\(", tb.read_text(encoding="utf-8", errors="replace"))]
    if len(called) != 1:  # a stub testbench calls nothing: fall back to the one function named after the design
        called = [f for f in defined if f.startswith(top or "") or f.startswith(Path(dir_design).name)]
    if len(called) != 1:
        return {"top": top, "repaired": False, "candidates": sorted(called)}
    tcl = dir_design / "synth.tcl"
    tcl.write_text(re.sub(r"(?m)^(\s*set_top\s+)\S+", lambda m: m.group(1) + called[0], tcl.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
    return {"top": called[0], "repaired": True, "was": top}


# options the extraction copies from older Vitis versions that 2024.1 rejects as unknown
VITIS_REMOVED_OPTIONS = (r"config_interface\s+-trim_dangling_width\b",)


def _include_dirs_needed(d: Path) -> list[str]:
    """Folders (relative to the design, "." for its root) that resolve a quoted include no includer finds
    next to itself; an include found in several folders is ambiguous and left alone."""
    files = [p for p in d.rglob("*") if p.is_file()]
    found: set[str] = set()
    for p in files:
        if p.suffix.lower() not in SOURCE_SUFFIXES:
            continue
        for inc in re.findall(r'(?m)^\s*#\s*include\s*"([^"]+)"', p.read_text(encoding="utf-8", errors="replace")):
            if (p.parent / inc).exists():
                continue
            hits = {str(q.relative_to(d))[: -len(inc)].rstrip("/") or "." for q in files if str(q.relative_to(d)).endswith(inc) and (str(q.relative_to(d)) == inc or str(q.relative_to(d)).endswith("/" + inc))}
            if len(hits) == 1:
                found |= hits
    return sorted(found)


def normalize_vitis_script(dir_design: Path) -> dict:
    """Extraction writes scripts that do not run as-is: a project name built from Tcl variables it never sets,
    headers in subfolders that are not on the include path, options 2024.1 no longer has. Each is repaired in
    `synth.tcl`; returns what was changed."""
    tcl = Path(dir_design) / "synth.tcl"
    if not tcl.exists():
        return {}
    text = tcl.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    changes: dict = {}
    defined = set(re.findall(r"(?m)^\s*set\s+([A-Za-z_]\w*)\b", text))
    used = sorted(set(re.findall(r"\$\{?([A-Za-z_]\w*)\}?", text)) - defined - {"env", "argv", "argc"})
    if used:
        lines = [f"set {v} {Path(dir_design).name}" for v in used] + lines
        changes["variables_set"] = used
    flags = [("-I[pwd]" if d == "." else f"-I[pwd]/{d}") for d in _include_dirs_needed(Path(dir_design))]
    if (Path(dir_design) / "hlslib").is_dir():
        flags.append("-DHLSLIB_SYNTHESIS")  # hlslib's own switch: without it the headers keep host-only code (throw)
    for i, l in enumerate(lines if flags else []):
        if re.match(r"\s*add_files\b", l) and "-tb" not in l.split() and not any(f in l for f in flags):
            m = re.search(r'-cflags\s+"([^"]*)"', l)
            lines[i] = l[: m.start(1)] + " ".join(flags) + " " + m.group(1) + l[m.end(1):] if m else f'{l} -cflags "{" ".join(flags)}"'
            changes["cflags"] = " ".join(flags)
    kept = [l for l in lines if not any(re.match(r"\s*" + rx, l) for rx in VITIS_REMOVED_OPTIONS)]
    if len(kept) != len(lines):
        changes["options_dropped"] = [l.strip() for l in lines if l not in kept]
    tops = [m.group(1) for l in kept if (m := re.match(r"\s*set_top\s+(\S+)", l))]
    if len(tops) > 1:  # two kernels in one script (ThunderGP): Vitis keeps the last set_top, and the other kernel's
        # unit, which shares the headers' function bodies, becomes a -tb file so llvm-link sees it once; every
        # solution's set_top names the kept top (a solution without one synthesizes 'dut' and fails)
        kept = [re.sub(r"^(\s*set_top\s+)\S+", lambda m: m.group(1) + tops[-1], l) if re.match(r"\s*set_top\s+", l) else l for l in kept]
        dropped = sorted({t for t in tops[:-1] if t != tops[-1]})
        for i, l in enumerate(kept):
            m = re.match(r"\s*add_files\s+(?!-tb)(?:\{([^}]*)\}|\"([^\"]*)\"|(\S+))", l)
            f = m and next(g for g in m.groups() if g)
            p = Path(dir_design) / f if f else None
            if p and p.suffix.lower() in (".cpp", ".cc", ".c") and p.exists() and any(
                re.search(r"\b" + re.escape(t) + r"\s*\([^;{}]*\)\s*\{", p.read_text(encoding="utf-8", errors="replace")) for t in dropped
            ):
                kept[i] = l.replace("add_files", "add_files -tb", 1)
        changes["tops_dropped"] = dropped
    # a design unit another design unit already #includes (CHStone's `#include "aes_key.c"`) would be compiled a
    # second time on its own, without its includer's types; the oracle drops the same files
    units = {}
    for i, l in enumerate(kept):
        m = re.match(r"\s*add_files\s+(?!-tb\b)(?:\{([^}]*)\}|\"([^\"]*)\"|(\S+))", l)
        f = m and next(g for g in m.groups() if g)
        if f and f.lower().endswith((".cpp", ".cc", ".c")) and (Path(dir_design) / f).is_file():
            units[i] = f
    code = {f: re.sub(r"//[^\n]*|/\*.*?\*/", "", (Path(dir_design) / f).read_text(encoding="utf-8", errors="replace"), flags=re.S) for f in units.values()}
    included = {Path(inc).name for text_f in code.values() for inc in re.findall(r'(?m)^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"', text_f)}
    drop = {i: f for i, f in units.items() if Path(f).name in included}
    if drop and len(drop) < len(units):
        kept = [l for i, l in enumerate(kept) if i not in drop]
        changes["included_units_dropped"] = sorted(drop.values())
    if any(re.match(r"\s*open_solution\b", l) for l in kept) and not any(re.match(r"\s*csynth_design\b", l) for l in kept):
        end = next((i for i in range(len(kept) - 1, -1, -1) if re.match(r"\s*(exit|quit)\b", kept[i])), len(kept))
        kept.insert(end, "csynth_design")  # the extraction wrote a script that sets the project up and never synthesizes
        changes["csynth_added"] = True
    new = "\n".join(kept) + "\n"
    if new != text:
        tcl.write_text(new, encoding="utf-8")
    return changes


PREPASS_DIR_NAME = "prepass_design"
FENCE_LINES = 3  # a residue item also licenses edits this many lines either side of it
FENCE_REPAIR_ROUNDS = 12  # single-hunk check rounds the fence repair spends after the whole-file pass
# a pre-pass line the agent may change on its own merits: comment or blank, or itself a residue trigger
RE_FENCE_FREE = (
    r"^\s*(//.*)?$",
    r"^\s*[A-Za-z_]\w*\s*:\s*$",  # a loop label on its own line names the loop and nothing else
    r"#pragma\s+hls_(unroll|pipeline_init_interval)\s+[A-Za-z_]",  # non-literal factor or II
    r"\b(cos|sin|tan|exp|log|sqrt|pow|atan2?)f?\s*\(",
    r"\.(range|reverse|length|set_bit|get_bit|bit|test|invert|rrotate|lrotate|concat)\s*\(",
)


def _licensed(lines: list[str], patterns: tuple[str, ...]) -> bool:
    return all(any(re.search(pat, l) for pat in patterns) for l in lines)


def _include_closure(d: Path) -> tuple[dict[str, Path], Callable[[list[str]], set[str]]]:
    files = {str(p.relative_to(d)): p for p in _iter_source_files(d)}

    def reach(roots: list[str]) -> set[str]:
        seen, todo = set(), list(roots)
        while todo:
            rel = todo.pop()
            if rel in seen or rel not in files:
                continue
            seen.add(rel)
            for inc in re.findall(r'(?m)^\s*#\s*include\s*"([^"]+)"', files[rel].read_text(encoding="utf-8", errors="replace")):
                near = str(Path(rel).parent / inc) if Path(rel).parent != Path(".") else inc
                hits = [near] if near in files else [inc] if inc in files else [f for f in files if f.endswith("/" + inc)]
                todo += hits[:1] if len(hits) == 1 else []
        return seen

    return files, reach


def _dut_roots(files: dict[str, Path]) -> list[str]:
    return [r for r in files if Path(r).suffix.lower() in (".cpp", ".cc", ".c") and r != "testbench.cpp"]


def testbench_files(d: Path) -> set[str]:
    """`testbench.cpp` and every header only it reaches through quoted includes: compiled, never synthesized,
    so the DUT-only rules and the fence do not apply to them."""
    files, reach = _include_closure(d)
    if "testbench.cpp" not in files:
        return set()
    return reach(["testbench.cpp"]) - reach(_dut_roots(files))


def dut_files(d: Path, target: TargetSpec | None = None) -> set[str]:
    """The files the target's DUT-only rules apply to. By default the kernel sources and every header they reach
    through quoted includes: what the tool synthesizes. A shipped library file nothing includes (fpgaconvnet's
    hlslib OpenCL host code) is neither DUT nor testbench and only the dialect rules apply to it. For a
    whole-program target (SYCL) only the files holding device code count: a host-only helper a kernel header
    drags in (hlslib's `SetEnvironmentVariable(std::string)`) is legal there and the tool rejects any real use
    from device code itself."""
    files, reach = _include_closure(d)
    dut = reach(_dut_roots(files))
    if target is not None and target.dut_scope:
        rx = re.compile(target.dut_scope)
        dut = {r for r in dut if rx.search(files[r].read_text(encoding="utf-8", errors="replace"))}
    return dut


def _fenced_hunks(dir_output: Path, dir_prepass: Path, target: TargetSpec):
    """(rel, prepass lines, output lines, opcode) for every changed or deleted pre-pass hunk no residue item
    licenses; opcode is None when the agent deleted the whole file."""
    log_path = dir_prepass / "rewrite_log.json"
    if not log_path.exists():
        return
    log = json.loads(log_path.read_text(encoding="utf-8", errors="replace"))
    windows: dict[str, list[int]] = {}
    for r in log.get("residue", []):
        windows.setdefault(r["file"], []).append(int(r.get("line", 0)))
    free = RE_FENCE_FREE + target.forbidden_patterns + target.dut_forbidden_patterns
    tb = testbench_files(dir_prepass)
    for p in _iter_source_files(dir_prepass):
        rel = str(p.relative_to(dir_prepass))
        if rel in tb:
            continue
        q = dir_output / rel
        a = p.read_text(encoding="utf-8", errors="replace").splitlines()
        if not q.exists():
            if 0 not in windows.get(rel, []):  # a line-0 residue item licenses removing the file
                yield rel, a, [], None
            continue
        b = q.read_text(encoding="utf-8", errors="replace").splitlines()
        for op in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            tag, i1, i2, j1, j2 = op
            if tag not in ("replace", "delete"):
                continue
            # a replace that maps line for line is judged line by line, so a licensed line in it stays the agent's
            subs = [("replace", i1 + k, i1 + k + 1, j1 + k, j1 + k + 1) for k in range(i2 - i1)] if tag == "replace" and i2 - i1 == j2 - j1 else [op]
            for sub in subs:
                if any(sub[1] - FENCE_LINES <= ln - 1 < sub[2] + FENCE_LINES for ln in windows.get(rel, [])):
                    continue
                if _licensed(a[sub[1]:sub[2]], free):
                    continue
                yield rel, a, b, sub


def fenced_edits(dir_output: Path, dir_prepass: Path, target: TargetSpec) -> list[dict]:
    """Lines of the pre-pass output the agent changed or deleted that no residue item licenses.
    Insertions are free (new structs, includes); the testbench is not fenced."""
    out: list[dict] = []
    for rel, a, _, op in _fenced_hunks(dir_output, dir_prepass, target):
        if op is None:
            out.append({"file": rel, "line": 1, "kind": "file deleted", "prepass": ""})
        else:
            out.append({"file": rel, "line": op[1] + 1, "kind": op[0], "prepass": "\n".join(a[op[1]:op[2]])[:400]})
    return out


def _hunk_key(rel: str, op) -> tuple:
    """A fenced hunk named in pre-pass coordinates, which do not move as the output is edited."""
    return (rel, None, None) if op is None else (rel, op[1], op[2])


def restore_fenced(dir_output: Path, dir_prepass: Path, target: TargetSpec, only: set | None = None) -> dict[str, str | None]:
    """Fence repair: put the pre-pass text back on every hunk `fenced_edits` flags (or only the hunks whose
    `_hunk_key` is in `only`), leaving the agent's licensed edits and insertions in place. Returns each
    touched file's previous text (None if it was deleted) so the caller can undo the repair."""
    by_file: dict[str, list] = {}
    for rel, a, b, op in _fenced_hunks(dir_output, dir_prepass, target):
        if only is None or _hunk_key(rel, op) in only:
            by_file.setdefault(rel, []).append((a, b, op))
    undo: dict[str, str | None] = {}
    for rel, hunks in by_file.items():
        q = dir_output / rel
        undo[rel] = q.read_text(encoding="utf-8", errors="replace") if q.exists() else None
        a, b = hunks[0][0], list(hunks[0][1])
        if hunks[0][2] is None:
            b = a
        else:
            for _, _, (_, i1, i2, j1, j2) in sorted(hunks, key=lambda h: h[2][3], reverse=True):
                b[j1:j2] = a[i1:i2]
        q.parent.mkdir(parents=True, exist_ok=True)  # the agent may have deleted the whole folder
        q.write_text("\n".join(b) + "\n", encoding="utf-8")
    return undo


RE_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def _first_branch_mask(lines: list[str]) -> list[bool]:
    """Lines outside `#else`/`#elif` branches: alternative branches often repeat a function head, which would
    unbalance a brace count taken across both."""
    keep, stack = [], []  # per open #if: whether we are past its first branch
    for line in lines:
        d = re.match(r"\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b", line)
        if d and d.group(1).startswith("if"):
            stack.append(False)
        elif d and d.group(1) in ("elif", "else") and stack:
            stack[-1] = True
        elif d and d.group(1) == "endif" and stack:
            stack.pop()
        keep.append(not any(stack))
    return keep


def in_class_body(lines: list[str], idx: int) -> bool:
    """Whether line `idx` sits directly in a struct/class/union body (a member, not a local)."""
    depth = 0
    keep = _first_branch_mask(lines[:idx])
    for j in range(idx - 1, -1, -1):
        if not keep[j]:
            continue
        code = lines[j].split("//", 1)[0]
        depth += code.count("}") - code.count("{")
        if depth < 0:
            head = " ".join(l.split("//", 1)[0] for l in lines[max(0, j - 2):j + 1])
            return re.search(r"\b(struct|class|union)\b[^;(){}]*\{[^{}]*$", head) is not None
    return False


def _missing_includes(name: str, text: str, target: TargetSpec) -> list[str]:
    code = RE_COMMENT.sub("", text)
    return [
        inc for needed, inc in target.required_includes
        if name not in inc  # the header that provides the construct does not include itself
        and re.search(needed, code) and inc not in text and inc.replace("<stdint.h>", "<cstdint>") not in text
    ]


def insert_required_includes(dir_output: Path, target: TargetSpec) -> list[str]:
    """A file the agent wrote or edited that uses a construct without its header gets the include on top,
    the same rule the pre-pass applies; shims an include needs are written as the pre-pass would."""
    from hlsfactory_agent.rewrite import SHIM_HEADERS

    added: list[str] = []
    tb = testbench_files(dir_output)
    for p in _iter_source_files(dir_output):
        if str(p.relative_to(dir_output)) in tb:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        missing = _missing_includes(p.name, text, target)
        if not missing:
            continue
        p.write_text("\n".join(missing) + "\n" + text, encoding="utf-8")
        for inc in missing:
            shim = re.search(r'"([^"]+)"', inc)
            body = SHIM_HEADERS.get(target.name, {}).get(shim.group(1)) if shim else None
            if body is not None and not (dir_output / shim.group(1)).exists():
                (dir_output / shim.group(1)).write_text(body, encoding="utf-8")
            added.append(f"{p.relative_to(dir_output)}: {inc}")
    return added


_RE_STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\\n])*"')


def _string_literals(path: Path) -> list[str]:
    """Contents of the string literals in a source file, comments and #include lines left out."""
    code = RE_COMMENT.sub("", path.read_text(encoding="utf-8", errors="replace"))
    code = "\n".join(l for l in code.splitlines() if not re.match(r"\s*#\s*include\b", l))
    return [m.group(1) for m in re.finditer(r'"((?:\\.|[^"\\\n])*)"', code)]


def _testbench_files(dir_design: Path) -> list[Path]:
    from hlsfactory_agent.extraction_repair import tcl_files

    marked = [dir_design / e["file"] for e in tcl_files(dir_design) if e["tb"] and (dir_design / e["file"]).suffix.lower() in SOURCE_SUFFIXES]
    if marked:
        return [p for p in marked if p.exists()]
    return [p for p in _iter_source_files(dir_design) if re.search(r"\bint\s+main\s*\(", p.read_text(encoding="utf-8", errors="replace"))]


def testbench_strings_kept(dir_input: Path, dir_output: Path) -> list[str]:
    """Literals of the input testbench that no literal of the output testbench contains: printed text the
    translation changed (a Vitis type name in a message, a 'fixed' escape), which breaks the line comparison."""
    wanted = {s for p in _testbench_files(dir_input) for s in _string_literals(p)}
    tb_out = [dir_output / "testbench.cpp"] if (dir_output / "testbench.cpp").exists() else _testbench_files(dir_output)
    have = "\x00".join(s for p in tb_out for s in _string_literals(p))
    return sorted(s for s in wanted if s not in have)


def check_translated_design(
    dir_output: Path, target: TargetSpec, scan: dict | None = None, dir_prepass: Path | None = None, dir_input: Path | None = None
) -> dict:
    """Static checks on the agent's output. Pure Python, no tools, no container.

    When ``scan`` (the scanner inventory of the input) is given, the translation report must mention
    every pragma kind in it, translated or dropped, or the check fails. When ``dir_prepass`` (the
    pre-pass output the agent started from) is given, edits outside the residue list fail the check.
    When ``dir_input`` is given, the output testbench must keep every string literal of the input's.
    """
    result: dict = {"target": target.name, "checks": {}, "failures": []}
    checks = result["checks"]

    if not dir_output.exists():
        result["failures"].append("output directory does not exist")
        checks["output_exists"] = False
        return result
    checks["output_exists"] = True

    sources = _iter_source_files(dir_output)
    cpp_sources = [p for p in sources if p.suffix.lower() in (".cpp", ".cc", ".c")]
    checks["has_source"] = len(cpp_sources) > 0
    if not checks["has_source"]:
        result["failures"].append("no .cpp/.c source file in output")

    for fname in target.required_files:
        ok = (dir_output / fname).exists()
        checks[f"has_{fname}"] = ok
        if not ok:
            result["failures"].append(f"missing required file {fname}")

    leftovers: list[dict] = []
    commented: list[dict] = []
    tb = testbench_files(dir_output)
    dut = dut_files(dir_output, target)
    for p in sources:
        text = p.read_text(encoding="utf-8", errors="replace")
        rel = str(p.relative_to(dir_output))
        is_tb = rel in tb
        if not is_tb:
            leftovers += [{"file": rel, "line": 1, "text": f"missing {inc}"} for inc in _missing_includes(p.name, text, target)]
        patterns = target.forbidden_patterns + (target.dut_forbidden_patterns if rel in dut else ())
        lines = text.splitlines()
        for i, line in enumerate(lines, start=1):
            # printed text may name a Vitis type ("Data type: ap_fixed<32, 4>"); only an #include line keeps its literal
            probe = line if line.lstrip().startswith("#") else _RE_STRING_LITERAL.sub('""', line)
            for pat in patterns:
                if re.search(pat, probe):
                    if "ac_channel" in pat and in_class_body(lines, i - 1):
                        continue  # a channel member of a struct is not a local channel
                    entry = {"file": str(p.relative_to(dir_output)), "line": i, "text": line.strip()}
                    # A line that is entirely a // comment is inert for the target tool; record it separately.
                    (commented if line.lstrip().startswith("//") else leftovers).append(entry)
                    break
    checks["no_source_tool_leftovers"] = len(leftovers) == 0
    result["leftovers"] = leftovers
    result["commented_leftovers"] = commented
    if leftovers:
        result["failures"].append(f"{len(leftovers)} line(s) still use the source tool's dialect")

    target_failures = [msg for chk in target.extra_checks for msg in chk(dir_output)]
    checks["target_checks"] = not target_failures
    result["target_check_failures"] = target_failures
    result["failures"] += target_failures

    has_top_marker = not target.top_marker or any(target.top_marker in p.read_text(encoding="utf-8", errors="replace") for p in cpp_sources)
    checks["has_top_marker"] = has_top_marker
    if not has_top_marker:
        result["failures"].append(f"top marker `{target.top_marker}` not found in any source")

    driver = dir_output / target.driver_file
    if driver.exists():
        driver_text = driver.read_text(encoding="utf-8", errors="replace")
        missing_tokens = [t for t in target.driver_required_tokens if t not in driver_text]
        checks["driver_complete"] = not missing_tokens
        if missing_tokens:
            result["failures"].append(f"{target.driver_file} missing: {missing_tokens}")
    else:
        checks["driver_complete"] = False

    if scan is not None:
        report = dir_output / "translation_report.md"
        report_text = report.read_text(encoding="utf-8", errors="replace").lower() if report.exists() else ""
        kinds = sorted(scan.get("counts", {}).get("pragmas", {}).keys())
        unaccounted = [
            k
            for k in kinds
            if not re.search(rf"#\s*pragma\s+hls\s+{re.escape(k)}\b", report_text)
            and not re.search(rf"\b{re.escape(k)}\b", report_text)
        ]
        checks["report_covers_all_pragma_kinds"] = not unaccounted
        result["unaccounted_pragma_kinds"] = unaccounted
        if unaccounted:
            result["failures"].append(f"report does not account for pragma kinds: {unaccounted}")

    if dir_prepass is not None and dir_prepass.exists():
        result["fenced_edits"] = fenced_edits(dir_output, dir_prepass, target)
        checks["edits_within_residue"] = not result["fenced_edits"]
        if result["fenced_edits"]:
            result["failures"].append(
                f"{len(result['fenced_edits'])} edit(s) outside the residue list; the pre-pass output is {target.display_name}-legal, restore those lines"
            )

    dfile = dir_output / "directives.json"
    if dfile.exists():
        d = json.loads(dfile.read_text(encoding="utf-8", errors="replace"))
        script_text = driver.read_text(encoding="utf-8", errors="replace") if driver.exists() else ""
        missing = [ln for ln in d.get("rendered", []) if ln not in script_text]
        leftover = [ln for ln in script_text.splitlines() if ln.startswith("# UNRESOLVED")]
        result["directive_failures"] = [f"missing: {m}" for m in missing] + [f"unresolved: {ln}" for ln in leftover]
        checks["directives_in_script"] = not result["directive_failures"]
        if result["directive_failures"]:
            result["failures"].append(
                f"{len(result['directive_failures'])} directive(s) missing or unresolved in {target.driver_file}"
            )

    if dir_input is not None and dir_input.exists():
        result["changed_strings"] = testbench_strings_kept(dir_input, dir_output)
        checks["testbench_strings_kept"] = not result["changed_strings"]
        if result["changed_strings"]:
            shown = ", ".join(repr(s)[:60] for s in result["changed_strings"][:5])
            result["failures"].append(f"testbench printed text changed; restore these literals: {shown}")

    result["passed"] = not result["failures"]
    return result


def _container_exec(container: Container, cmd: str, workdir: str) -> tuple[int, str]:
    exit_code, output = container.exec_run(["sh", "-lc", cmd], workdir=workdir)
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
    return (exit_code if exit_code is not None else -1), text


FIXED_SEED = 20261101
_RE_RANDOM_DEVICE_DECL = re.compile(r"\bstd::random_device\s+(\w+)\s*;")
_RE_RANDOM_DEVICE_TEMP = re.compile(r"\bstd::random_device\s*(?:\(\)|\{\})\s*\(\)")
_RE_SRAND_TIME = re.compile(r"\bsrand\s*\(\s*(?:\((?:unsigned|unsigned int|int)\)\s*)?time\s*\(\s*(?:NULL|0|nullptr)\s*\)\s*\)")


def seed_random_sources(dir_design: Path) -> list[str]:
    """Pin the testbench's entropy in a copy of the design: `std::random_device` and `srand(time(...))` become a
    fixed seed, so the original and the translation draw the same inputs and print comparable lines. Returns
    the files changed (relative paths)."""
    changed: list[str] = []
    for p in _iter_source_files(dir_design):
        text = p.read_text(encoding="utf-8", errors="replace")
        new = _RE_RANDOM_DEVICE_DECL.sub(rf"std::mt19937 \1({FIXED_SEED}); /* hlsfactory: fixed seed, was std::random_device */", text)
        new = _RE_RANDOM_DEVICE_TEMP.sub(f"{FIXED_SEED}u /* hlsfactory: fixed seed, was std::random_device */", new)
        new = _RE_SRAND_TIME.sub(f"srand({FIXED_SEED}) /* hlsfactory: fixed seed, was time() */", new)
        if new != text:
            p.write_text(new, encoding="utf-8")
            changed.append(p.relative_to(dir_design).as_posix())
    return changed


_RE_NEG_ZERO = re.compile(r"-(0\.0+)\b")
_RE_SIM_NOISE = re.compile(r"^(INFO|WARNING|ERROR) \[(HLS SIM|SIM)\]:|^WARNING: Bitsize mismatch for ap_", re.IGNORECASE)


def _normalize_output(text: str) -> list[str]:
    """Whitespace-collapsed, negative-zero-free, non-empty lines of a testbench's stdout."""
    lines: list[str] = []
    for raw in text.splitlines():
        s = " ".join(raw.split())
        s = _RE_NEG_ZERO.sub(r"\1", s)
        if s and not _RE_SIM_NOISE.match(s):
            lines.append(s)
    return lines


_RE_NUMBER = re.compile(r"-?\d+\.\d+(?:[eE][-+]?\d+)?")
NUMERIC_TOLERANCE = 1e-4  # relative and absolute; a target's float math (CORDIC trig) differs from libm in low bits


def _close(x: str, y: str) -> float | None:
    """Max relative difference when x and y differ only in printed numbers within tolerance, else None."""
    if _RE_NUMBER.sub("#", x) != _RE_NUMBER.sub("#", y):
        return None
    worst = 0.0
    for u, v in zip(_RE_NUMBER.findall(x), _RE_NUMBER.findall(y)):
        fu, fv = float(u), float(v)
        d = abs(fu - fv)
        if d > NUMERIC_TOLERANCE and d > NUMERIC_TOLERANCE * max(abs(fu), abs(fv)):
            return None
        worst = max(worst, d / max(abs(fu), abs(fv), 1e-30))
    return worst


def compare_outputs(original: str, translated: str) -> dict:
    """Line-by-line comparison of the original testbench's stdout with the translated one's.

    The original design is the oracle, so any printed value that differs is a translation concern,
    even when both testbenches report PASS. Numbers within NUMERIC_TOLERANCE count as matching and are
    reported separately.
    """
    a, b = _normalize_output(original), _normalize_output(translated)
    n = max(len(a), len(b))
    differing = 0
    close = 0
    max_rel = 0.0
    sample: list[str] = []
    for i in range(n):
        x = a[i] if i < len(a) else ""
        y = b[i] if i < len(b) else ""
        if x == y:
            continue
        rel = _close(x, y)
        if rel is not None:
            close += 1
            max_rel = max(max_rel, rel)
            continue
        differing += 1
        if len(sample) < 5:
            sample.append(f"{x} | {y}")
    return {
        "identical": differing == 0,
        "original_lines": len(a),
        "translated_lines": len(b),
        "differing": differing,
        "close_within_tolerance": close,
        "max_relative_difference": max_rel,
        "sample": sample,
    }


ORACLE_HLS_MATH = "oracle_hls_math.cpp"  # harness file in vitis_hls_include: float and double hls:: math over libm
RE_HLS_MATH_UNDEFINED = re.compile(r"undefined (?:reference to `|symbol: )hls::")


def run_oracle_check(
    dir_design: Path,
    docker_image_name: str = DOCKER_IMAGE_NAME,
    timeout_s: int = TB_RUN_TIMEOUT_S,
    dir_scratch: Path | None = None,
) -> dict:
    """Compile and run a Vitis design's own testbench against its own sources with clang.

    This is the pre-filter: a design whose testbench does not pass on the original code has no
    oracle for translation. The sources are the ones `synth.tcl` declares (see `oracle_sources`), built with
    the script's `-I`/`-D` flags; when separate compilation fails on duplicate symbols (a header with
    non-inline functions shared by two kernels) the units are built again as one translation unit. When the link
    fails on a float or double `hls::` math function (`hls_math.h` only declares them; Vitis links its own
    simulation library) the build is repeated with `vitis_hls_include/oracle_hls_math.cpp`, libm behind the same
    names, and the result records `hls_math: libm`. The design
    is copied into a scratch folder (`dir_scratch`, else the system temp dir) so the testbench may write files.
    """
    import tempfile

    from hlsfactory_agent.extraction_repair import oracle_sources

    dir_design = Path(dir_design).resolve()
    if dir_scratch is not None:
        Path(dir_scratch).mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix="oracle_", dir=dir_scratch))
    dir_copy = tmp_root / "input_design"
    shutil.copytree(dir_design, dir_copy)
    seeded = seed_random_sources(dir_copy)
    os.chmod(dir_copy, 0o777)

    client = docker.from_env()
    container: Container = client.containers.run(
        image=docker_image_name,
        command="sleep 30m",
        detach=True,
        volumes={
            str(dir_copy): {"bind": f"{CONTAINER_RUN_AREA}/{INPUT_DIR_NAME}", "mode": "rw"},
            str(DIR_VITIS_HLS_INCLUDE.resolve()): {"bind": f"{CONTAINER_RUN_AREA}/vitis_hls_include", "mode": "ro"},
        },
    )
    inp = f"{CONTAINER_RUN_AREA}/{INPUT_DIR_NAME}"
    inc = f"{CONTAINER_RUN_AREA}/vitis_hls_include"
    sel = oracle_sources(dir_design)
    result: dict[str, Any] = {
        "design": dir_design.name, "top": find_top_from_synth_tcl(dir_design), "cpp_files": sel["sources"],
        "dropped": sel["dropped"], "cflags": sel["cflags"], "build_mode": "separate", "seeded": seeded,
    }
    flags = " ".join(shlex.quote(f.replace("[pwd]", inp)) for f in sel["cflags"])
    try:
        if not sel["sources"]:
            result["build"] = {"exit_code": None, "output": "no sources"}
            result["run"] = {"exit_code": None, "output": "no sources"}
        else:
            cc = f"clang++ -std=c++17 -I{inc} -I{inp} {flags} -w"
            build = cc + " " + " ".join(shlex.quote(f"{inp}/{s}") for s in sel["sources"])
            code, output = _container_exec(container, f"{build} -o /tmp/oracle.out", inp)
            if code != 0 and "multiple definition" in output and len(sel["sources"]) > 1:
                unity = dir_copy / "_oracle_unity.cpp"  # every unit in one, the testbench last
                unity.write_text("".join(f'#include "{s}"\n' for s in sel["sources"]), encoding="utf-8")
                result["build_mode"] = "unity"
                result["separate_build"] = {"exit_code": code, "output": output[-2000:]}
                build = f"{cc} {inp}/_oracle_unity.cpp"
                code, output = _container_exec(container, f"{build} -o /tmp/oracle.out", inp)
            if code != 0 and RE_HLS_MATH_UNDEFINED.search(output):
                result["hls_math"] = "libm"
                result["link_without_hls_math"] = {"exit_code": code, "output": output[-2000:]}
                code, output = _container_exec(container, f"{build} {inc}/{ORACLE_HLS_MATH} -o /tmp/oracle.out", inp)
            result["build"] = {"exit_code": code, "output": output[-4000:]}
            if code == 0:
                code, output = _container_exec(container, f"timeout {timeout_s}s /tmp/oracle.out", inp)
                result["run"] = {"exit_code": code, "output": output[-4000:]}
            else:
                result["run"] = {"exit_code": None, "output": "not run: build failed"}
    finally:
        container.stop()
        container.remove(force=True)
        shutil.rmtree(tmp_root, ignore_errors=True)

    result["fail_line"] = oracle_fail_line(result["run"].get("output") or "")
    result["passed"] = result["run"]["exit_code"] == 0 and not result["fail_line"]
    return result


def run_checks_standalone(
    dir_output: Path,
    target: TargetSpec,
    docker_image_name: str = DOCKER_IMAGE_NAME,
) -> dict:
    """Run the in-container compile and testbench checks on an already-translated design folder.

    Useful for hand-translated designs and for validating the check path without an LLM.
    """
    dir_output = Path(dir_output).resolve()
    client = docker.from_env()
    container: Container = client.containers.run(
        image=docker_image_name,
        command="sleep 30m",
        detach=True,
        volumes={
            str(dir_output): {"bind": f"{CONTAINER_RUN_AREA}/{OUTPUT_DIR_NAME}", "mode": "ro"},
            str(target.include_dir.resolve()): {"bind": f"{CONTAINER_RUN_AREA}/{target.include_dir_name}", "mode": "ro"},
            **{
                str(src.resolve()): {"bind": f"{CONTAINER_RUN_AREA}/{name}", "mode": "ro"}
                for src, name in target.extra_include_dirs
            },
        },
    )
    try:
        return {
            "static": check_translated_design(dir_output, target),
            "container": run_container_checks(container, target),
        }
    finally:
        container.stop()
        container.remove(force=True)


RE_COMPILE_ERROR = re.compile(r"(?m)^(?:[^\s:]*/)?([^\s:/]+):(\d+):\d+: (?:fatal )?error: (.*)$")  # a missing header is a fatal error


def parse_compile_errors(output: str) -> list[dict]:
    seen: set[tuple[str, int]] = set()
    out = []
    for f, line, msg in RE_COMPILE_ERROR.findall(output):
        if (f, int(line)) not in seen:
            seen.add((f, int(line)))
            out.append({"file": f, "line": int(line), "reason": f"the pre-pass output does not compile here: {msg.strip()}"})
    return out


def license_compile_errors(container: Container, dir_run_area: Path, target: TargetSpec) -> int:
    """The fence assumes the pre-pass output is legal. Where the compiler disagrees, the rejected lines become
    residue (in both rewrite logs) so the agent may edit them and the fence licenses the edit."""
    inc = " ".join(f"-I{CONTAINER_RUN_AREA}/{name}" for name in target.include_dir_names)
    out = f"{CONTAINER_RUN_AREA}/{OUTPUT_DIR_NAME}"
    entries: list[dict] = []
    for p in sorted((dir_run_area / OUTPUT_DIR_NAME).iterdir()):
        if p.suffix.lower() not in (".cpp", ".cc", ".c") or p.name == "testbench.cpp":
            continue
        _, output = _container_exec(container, f"{compile_commands(target)[0]} {inc} -I{out} -w -ferror-limit=0 -fsyntax-only {shlex.quote(p.name)}", out)
        entries += parse_compile_errors(output)
    if entries:
        add_residue((dir_run_area / OUTPUT_DIR_NAME, dir_run_area / PREPASS_DIR_NAME), entries)
    return len(entries)


def add_residue(dirs, entries: list[dict]) -> None:
    """Append residue items to the rewrite logs in `dirs`; the fence licenses edits at those lines."""
    for d in dirs:
        f = Path(d) / "rewrite_log.json"
        if f.exists():
            log = json.loads(f.read_text(encoding="utf-8"))
            log.setdefault("residue", []).extend(entries)
            f.write_text(json.dumps(log, indent=2), encoding="utf-8")


def run_container_checks(container: Container, target: TargetSpec) -> dict:
    """Independent compile and testbench checks, run inside the container after the agent exits."""
    inc = " ".join(f"-I{CONTAINER_RUN_AREA}/{name}" for name in target.include_dir_names)
    out = f"{CONTAINER_RUN_AREA}/{OUTPUT_DIR_NAME}"
    syntax_cc, build_cc = compile_commands(target)
    results: dict = {}

    code, listing = _container_exec(container, f"ls -1 {out}/*.cpp {out}/*.cc {out}/*.c 2>/dev/null", out)
    cpp_files = [ln.strip() for ln in listing.splitlines() if ln.strip()]
    results["cpp_files"] = [Path(f).name for f in cpp_files]

    syntax: dict[str, dict] = {}
    for f in cpp_files:
        code, output = _container_exec(
            container, f"{syntax_cc} {inc} -I{out} -w -fsyntax-only {shlex.quote(f)}", out
        )
        syntax[Path(f).name] = {"exit_code": code, "output": output[-4000:]}
    results["syntax_check"] = syntax
    results["syntax_all_ok"] = bool(cpp_files) and all(v["exit_code"] == 0 for v in syntax.values())

    if cpp_files:
        build_cmd = f"{build_cc} {inc} -I{out} -w " + " ".join(shlex.quote(f) for f in cpp_files) + " -o /tmp/tb_check.out"
        code, output = _container_exec(container, build_cmd, out)
        results["testbench_build"] = {"exit_code": code, "output": output[-4000:]}
        if code == 0:
            code, output = _container_exec(container, f"timeout {TB_RUN_TIMEOUT_S}s /tmp/tb_check.out", out)
            results["testbench_run"] = {"exit_code": code, "output": output[-4000:]}
        else:
            results["testbench_run"] = {"exit_code": None, "output": "not run: build failed"}
    else:
        results["testbench_build"] = {"exit_code": None, "output": "no sources"}
        results["testbench_run"] = {"exit_code": None, "output": "no sources"}

    results["testbench_ok"] = results["testbench_run"]["exit_code"] == 0
    return results


def build_retry_prompt(base_prompt: str, check_data: dict) -> str:
    """The base prompt plus what the harness found wrong with the previous attempt."""
    static = check_data.get("static", {})
    cont = check_data.get("container", {})
    lines = [
        "",
        "## Previous attempt failed",
        "The harness checked your previous output and found these problems. Fix them in place in "
        f"'./{OUTPUT_DIR_NAME}'. Do not start over. Then rerun Step 6 and the checklist.",
        "",
    ]
    for f in static.get("failures", []):
        lines.append(f"- static check: {f}")
    for l in static.get("leftovers", [])[:20]:
        lines.append(f"  - {l['file']}:{l['line']}: `{l['text']}`")
    if static.get("fenced_edits"):
        lines += [
            "",
            "The pre-pass output you started from is already legal for the target tool. You changed or removed these lines "
            "outside the residue list; put back the pre-pass version of each (you may still add lines anywhere):",
        ]
        for e in static["fenced_edits"][:20]:
            lines.append(f"  - {e['file']}:{e['line']} ({e['kind']}), pre-pass had:\n```\n{e['prepass']}\n```")
    for k in static.get("unaccounted_pragma_kinds", []):
        lines.append(f"- report does not mention pragma kind `{k}`")
    for name, v in (cont.get("syntax_check") or {}).items():
        if v.get("exit_code") not in (0, None):
            tail = "\n".join((v.get("output") or "").splitlines()[-40:])
            lines += [f"- syntax check failed for {name}:", "```", tail, "```"]
    for key in ("testbench_build", "testbench_run"):
        v = cont.get(key) or {}
        if v.get("exit_code") not in (0, None):
            tail = "\n".join((v.get("output") or "").splitlines()[-40:])
            lines += [f"- {key.replace('_', ' ')} failed:", "```", tail, "```"]
    return base_prompt + "\n".join(lines) + "\n"


def _rmtree_robust(path: Path, attempts: int = 5, delay_s: float = 1.0) -> None:
    """rmtree that survives Windows read-only bits and transient file locks (OneDrive, antivirus)."""
    import stat
    import sys
    import time

    def _retry_writable(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    last: Exception | None = None
    for i in range(attempts):
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_retry_writable)
            else:
                shutil.rmtree(path, onerror=_retry_writable)  # pragma: no cover
            return
        except Exception as e:  # PermissionError, OSError from locks
            last = e
            time.sleep(delay_s * (i + 1))
    raise RuntimeError(f"Could not remove {path} after {attempts} attempts: {last!r}")


# --------------------------------------------------------------------------------------
# Run class
# --------------------------------------------------------------------------------------


class HLSTranslationRun:
    """Translate one standalone design directory into a target tool's dialect using the Pi agent.

    Mirrors ``HLSFactoryAgentRun``: same Docker image, same Pi settings, same session capture.
    Differences: the input is a local design folder, and deterministic checks run after the agent.
    """

    def __init__(
        self,
        run_id: str,
        dir_design: Path,
        dir_work: Path,
        model_name: str,
        api_key: str,
        target: TargetSpec | str = CATAPULT,
        docker_image_name: str = DOCKER_IMAGE_NAME,
        agent_timeout_s: int = 60 * 30,
        prepass: bool = True,
        attempts: int = 1,
        agent_tools: bool = False,
    ):
        self.run_id = run_id
        self.dir_design = Path(dir_design).resolve()
        self.dir_work = Path(dir_work)
        self.model_name = model_name
        self.api_key = api_key
        self.target = get_target(target) if isinstance(target, str) else target
        self.docker_image_name = docker_image_name
        self.agent_timeout_s = agent_timeout_s
        self.prepass = prepass
        self.attempts = max(1, int(attempts))
        self.agent_tools = agent_tools  # mount the vendor tools into the agent's container; off by default

    # ---- workspace -------------------------------------------------------------------

    def prepare_run_area(self) -> Path:
        if not self.dir_design.is_dir():
            raise FileNotFoundError(f"Design directory not found: {self.dir_design}")
        if self.dir_work.exists():
            _rmtree_robust(self.dir_work)
        self.dir_work.mkdir(parents=True, exist_ok=True)

        dir_run_area = self.dir_work / "run_area"
        dir_run_area.mkdir(parents=True, exist_ok=True)

        dir_pi = dir_run_area / ".pi"
        dir_pi.mkdir(parents=True, exist_ok=True)
        (dir_pi / "settings.json").write_text(
            encoding="utf-8",
            data=json.dumps(
                {"defaultProvider": "openrouter", "defaultModel": self.model_name, "sessionDir": ".pi/sessions"},
                indent=4,
            )
        )
        dir_agent = dir_run_area / PI_AGENT_DIR
        dir_agent.mkdir(parents=True, exist_ok=True)
        models = [{"id": k, **v} for k, v in PI_EXTRA_MODELS.items()]
        (dir_agent / "models.json").write_text(json.dumps({"providers": {"openrouter": {"models": models}}}, indent=4), encoding="utf-8")
        dir_sessions = dir_pi / "sessions"
        dir_sessions.mkdir(parents=True, exist_ok=True)
        os.chmod(dir_pi, 0o777)
        os.chmod(dir_sessions, 0o777)

        shutil.copytree(self.dir_design, dir_run_area / INPUT_DIR_NAME)
        seed_random_sources(dir_run_area / INPUT_DIR_NAME)  # the same fixed seed the oracle ran with
        shutil.copytree(self.target.include_dir, dir_run_area / self.target.include_dir_name)
        for src, name in self.target.extra_include_dirs:
            shutil.copytree(src, dir_run_area / name)
        shutil.copytree(DIR_VITIS_HLS_INCLUDE, dir_run_area / "vitis_hls_include")
        from hlsfactory_agent.scan import write_scan

        write_scan(dir_run_area / INPUT_DIR_NAME, dir_run_area, top=find_top_from_synth_tcl(self.dir_design))
        dir_output = dir_run_area / OUTPUT_DIR_NAME
        if self.prepass:
            from hlsfactory_agent.rewrite import rewrite_design

            top = find_top_from_synth_tcl(self.dir_design)
            rewrite_design(dir_run_area / INPUT_DIR_NAME, dir_output, self.target, top)
            if self.target.directive_rules:
                self._write_directives(dir_run_area, dir_output, top or "top")
            shutil.copytree(dir_output, dir_run_area / PREPASS_DIR_NAME)
        else:
            dir_output.mkdir(parents=True, exist_ok=True)
        os.chmod(dir_output, 0o777)
        return dir_run_area

    def _write_directives(self, dir_run_area: Path, dir_output: Path, top: str) -> None:
        scan = json.loads((dir_run_area / "scan.json").read_text(encoding="utf-8"))
        rendered, unrendered = render_directives(scan.get("resources", []), top, self.target.directive_rules, scan.get("arrays", []))
        (dir_output / "directives.json").write_text(
            json.dumps({"rendered": rendered, "unrendered": unrendered}, indent=2), encoding="utf-8"
        )
        comments = []
        for u in unrendered:
            r = u["resource"]
            template = directive_template(r, self.target.directive_rules)
            if template is None:
                continue
            hint = template.replace("{top}", top).replace("{var}", r["args"].get("variable", "?")).replace("{factor}", "<factor>")
            comments.append(f"# UNRESOLVED ({u['reason']}) finish this directive only if that is settled, otherwise delete the line: {hint}")
        sources = [  # relative paths: a source in a subfolder (device/k.cpp) is added where it is
            f.relative_to(dir_output).as_posix() for f in _iter_source_files(dir_output)
            if f.suffix.lower() in (".cpp", ".cc", ".c") and f.name != "testbench.cpp"
        ]
        tb = "testbench.cpp" if (dir_output / "testbench.cpp").exists() else None
        (dir_output / self.target.driver_file).write_text(
            render_catapult_run_tcl(top, sources, tb, directives=rendered + comments), encoding="utf-8"
        )

    # ---- main ------------------------------------------------------------------------

    def run(self) -> dict:
        design_name = self.dir_design.name
        print(f"Translating design `{design_name}` -> {self.target.display_name} (run `{self.run_id}`)")

        run_data: dict = {
            "run_id": self.run_id,
            "design_name": design_name,
            "design_dir": str(self.dir_design),
            "target": self.target.name,
            "model_name": self.model_name,
            "docker_image_name": self.docker_image_name,
        }

        dir_run_area = self.prepare_run_area()
        prompt = build_translate_prompt(design_name, self.target, prepass=self.prepass)
        run_data["prompt_task"] = prompt
        run_data["prepass"] = self.prepass
        scan_path = dir_run_area / "scan.json"
        scan = json.loads(scan_path.read_text(encoding="utf-8")) if scan_path.exists() else {}
        blockers = feasibility(scan, self.target)
        if blockers:
            check_data = untranslatable_check_data(blockers, self.target)
            run_data["untranslatable"] = blockers
            (self.dir_work / "run_data.json").write_text(json.dumps(run_data, indent=4), encoding="utf-8")
            (self.dir_work / "check_data.json").write_text(json.dumps(check_data, indent=4), encoding="utf-8")
            print(f"Translation `{self.run_id}`: untranslatable for {self.target.name}: {blockers[0]['reason']}")
            return check_data

        client = docker.from_env()
        tools = [t for t in (installation(self.target.tool), installation("vitis")) if t] if self.agent_tools else []
        if self.target.check_commands and not self.agent_tools:  # the checks compile with the target's own compiler
            tools = [t for t in (installation(self.target.tool),) if t]
        container: Container = client.containers.run(
            image=self.docker_image_name,
            command="sleep infinity",  # the attempts and their checks outlast a fixed budget on large designs
            detach=True,
            volumes={**{k: v for t in tools for k, v in t.volumes.items()}, str(dir_run_area.resolve()): {"bind": CONTAINER_RUN_AREA, "mode": "rw"}},
            environment={k: v for t in tools for k, v in t.environment.items()},
        )
        try:
            scan_path = dir_run_area / "scan.json"
            scan = json.loads(scan_path.read_text(encoding="utf-8")) if scan_path.exists() else None
            dir_output = dir_run_area / OUTPUT_DIR_NAME
            run_data["prepass_compile_errors"] = license_compile_errors(container, dir_run_area, self.target)
            attempts_log: list[dict] = []
            run_data["sessions"] = []
            prompt_this = prompt
            check_data: dict[str, Any] = {}
            for attempt in range(1, self.attempts + 1):
                t0 = time.monotonic()
                self._run_agent_once(container, prompt_this, dir_run_area, run_data, attempt)
                t1 = time.monotonic()
                if not (dir_output / self.target.driver_file).exists():
                    self._render_missing_driver(dir_output)
                includes_added = insert_required_includes(dir_output, self.target)
                check_data = {
                    "static": check_translated_design(dir_output, self.target, scan=scan, dir_prepass=(dir_run_area / PREPASS_DIR_NAME) if self.target.fence else None,
                                                      dir_input=dir_run_area / INPUT_DIR_NAME),
                    "container": run_container_checks(container, self.target),
                }
                passed = bool(check_data["static"]["passed"] and check_data["container"]["testbench_ok"])
                entry = {"attempt": attempt, "passed": passed, "failures": list(check_data["static"]["failures"])}
                if includes_added:
                    entry["includes_added"] = includes_added
                if not passed and check_data["static"].get("fenced_edits"):
                    check_data, entry["fence_repair"] = self._repair_fence(container, dir_output, dir_run_area / PREPASS_DIR_NAME, scan, check_data)
                    passed = bool(check_data["static"]["passed"] and check_data["container"]["testbench_ok"])
                    entry["passed"] = passed
                attempts_log.append({**entry, "agent_s": round(t1 - t0), "check_s": round(time.monotonic() - t1)})
                if passed:
                    break
                prompt_this = build_retry_prompt(prompt, check_data)
            check_data["attempts"] = attempts_log
            check_data["attempts_used"] = len(attempts_log)
        finally:
            container.stop()
            container.remove(force=True)

        check_data["passed"] = bool(check_data["static"]["passed"] and check_data["container"]["testbench_ok"])
        (self.dir_work / "run_data.json").write_text(json.dumps(run_data, indent=4), encoding="utf-8")
        (self.dir_work / "check_data.json").write_text(json.dumps(check_data, indent=4), encoding="utf-8")
        print(f"Translation `{self.run_id}`: passed={check_data['passed']} failures={check_data['static']['failures']}")
        return check_data

    def _repair_fence(self, container: Container, dir_output: Path, dir_prepass: Path, scan: dict | None, check_data: dict) -> tuple[dict, dict]:
        """Restore the fenced hunks mechanically before any agent attempt is spent on them: all at once, then
        file by file, then hunk by hunk, keeping each restore whose compile and testbench results are no worse.
        A hunk whose restore makes them worse shows the pre-pass text is not legal in this design (census3:
        a shim that overflowed, an include the checks resolved but Catapult could not), so it is licensed as
        residue the way a pre-pass compile error is, and the agent's edit stands."""
        best, rounds = check_data, 0
        rank = lambda c: (bool(c["container"]["syntax_all_ok"]), bool(c["container"]["testbench_ok"]))
        keys = lambda: [_hunk_key(rel, op) for rel, _, _, op in _fenced_hunks(dir_output, dir_prepass, self.target)]

        def attempt(only: set | None) -> bool:
            nonlocal best, rounds
            undo = restore_fenced(dir_output, dir_prepass, self.target, only=only)
            if not undo:
                return False
            rounds += 1
            new = {
                "static": check_translated_design(dir_output, self.target, scan=scan, dir_prepass=dir_prepass, dir_input=dir_prepass.parent / INPUT_DIR_NAME),
                "container": run_container_checks(container, self.target),
            }
            if all(x >= y for x, y in zip(rank(new), rank(best))):
                best = new
                return True
            for rel, text in undo.items():
                q = dir_output / rel
                if text is None:
                    q.unlink(missing_ok=True)
                else:
                    q.write_text(text, encoding="utf-8")
            return False

        before, rejected = keys(), []
        if attempt(None):
            pass
        elif len(before) == 1:
            rejected = list(before)
        else:
            files = sorted({k[0] for k in before})
            if len(files) > 1:
                for f in files:
                    group = {k for k in before if k[0] == f}
                    if len(group) > 1:
                        attempt(group)
            for k in keys()[:FENCE_REPAIR_ROUNDS]:
                if not attempt({k}):
                    rejected.append(k)
        if rejected:
            entries = []
            for rel, i1, i2 in rejected:
                why = "restoring the pre-pass text here breaks the build or the testbench: the agent's edit stands (fence repair)"
                entries += [{"file": rel, "line": ln, "reason": why} for ln in ([0] if i1 is None else range(i1 + 1, i2 + 1))]
            add_residue((dir_output, dir_prepass), entries)
            best = {**best, "static": check_translated_design(dir_output, self.target, scan=scan, dir_prepass=dir_prepass, dir_input=dir_prepass.parent / INPUT_DIR_NAME)}
        remaining = keys()
        info = {
            "files": sorted({k[0] for k in before}), "hunks": len(before), "restored": len([k for k in before if k not in remaining and k not in rejected]),
            "licensed": len(rejected), "rounds": rounds, "kept": best is not check_data,
            "passed": bool(best["static"]["passed"] and best["container"]["testbench_ok"]),
        }
        return best, info

    def _run_agent_once(self, container: Container, prompt_text: str, dir_run_area: Path, run_data: dict, attempt: int) -> None:
        """Run Pi once with the given prompt and capture the session it produced."""
        cmd = f"umask 000 && timeout {self.agent_timeout_s}s pi -p {shlex.quote(prompt_text)}"
        exit_code, output_agent = container.exec_run(
            ["sh", "-lc", cmd],
            environment={"OPENROUTER_API_KEY": self.api_key, "PI_CODING_AGENT_DIR": f"{CONTAINER_RUN_AREA}/{PI_AGENT_DIR}"},
            workdir=CONTAINER_RUN_AREA,
        )
        tail = output_agent.decode("utf-8", errors="replace")[-8000:] if isinstance(output_agent, bytes) else str(output_agent)[-8000:]
        run_data["agent_exit_code"] = exit_code
        run_data["agent_stdout_tail"] = tail
        # the agent runs as root and may copy files in with their own modes; the host rewrites the output next
        # (include insertion, fence repair), so make it writable
        container.exec_run(["chmod", "-R", "a+rwX", f"{CONTAINER_RUN_AREA}/{OUTPUT_DIR_NAME}"])

        dir_sessions = dir_run_area / ".pi" / "sessions"
        seen = {s["file"] for s in run_data["sessions"] if s.get("file")}
        candidates = (
            sorted((p for p in dir_sessions.glob("*.jsonl") if p.name not in seen), key=lambda p: p.stat().st_mtime)
            if dir_sessions.exists()
            else []
        )
        session_file = candidates[-1] if candidates else None
        if session_file is None:
            run_data["session_data"] = None
            run_data["sessions"].append({"attempt": attempt, "file": None, "exit_code": exit_code, "events": 0})
            return
        events = load_jsonl_text(session_file.read_text(encoding="utf-8", errors="replace"))
        used = {(e.get("message") or {}).get("model") for e in events} - {None}
        if used and used != {self.model_name}:  # Pi falls back to another model for an id it does not know
            raise RuntimeError(f"agent ran on {sorted(used)}, not {self.model_name}")
        run_data["session_data"] = events  # the latest attempt; session_stats in run_repo reads this
        run_data["sessions"].append({"attempt": attempt, "file": session_file.name, "exit_code": exit_code, "events": len(events)})
        container.exec_run(
            [
                "sh",
                "-lc",
                f"umask 000 && pi --export {CONTAINER_RUN_AREA}/.pi/sessions/{session_file.name} "
                f"{CONTAINER_RUN_AREA}/.pi/sessions/{session_file.name.replace('.jsonl', '.html')}",
            ],
            workdir=CONTAINER_RUN_AREA,
        )

    def _render_missing_driver(self, dir_output: Path) -> None:
        top = find_top_from_synth_tcl(self.dir_design) or "top"
        sources = [p.relative_to(dir_output).as_posix() for p in _iter_source_files(dir_output) if p.suffix.lower() in (".cpp", ".cc", ".c") and p.name != "testbench.cpp"]
        tb = "testbench.cpp" if (dir_output / "testbench.cpp").exists() else None
        (dir_output / self.target.driver_file).write_text(render_driver(self.target, top, sources, tb), encoding="utf-8")
