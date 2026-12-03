"""Mechanical repair of an extracted design so its original testbench builds and runs.

The extraction agent flattens a repository folder into one design directory and writes a `synth.tcl`.
Three things go wrong often enough to fix by rule rather than by hand:
- the script's source set is the truth about which files form the program, yet the oracle used to compile
  every source in the folder (testbenches that `#include` the kernel file, leftover host programs, second
  `main`s): `oracle_sources` picks the script's set and drops what another unit already includes;
- `#include "../../include/x.h"` paths escape the flattened folder although the file was copied next to the
  includer, or was not copied at all: `repair_includes` points them at the local copy, or recovers the file
  from a clone of the repository;
- an include names an absolute path on the author's machine (`"/tools/Xilinx/Vitis_HLS/2020.2/include/gmp.h"`):
  `repair_includes` points it at the design's copy, the tool header, or a file recovered from the clone;
- data files the testbench opens were not copied: `repair_data_files` recovers them from the clone.
Everything is logged to `<design>/extraction_repair.json`."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
from pathlib import Path

SOURCE_SUFFIXES = (".cpp", ".cc", ".c")
HEADER_SUFFIXES = (".h", ".hpp", ".hh", ".inc", ".tpp")
DATA_SUFFIXES = ("dat", "txt", "csv", "bin", "hex", "mem", "json")
DIR_VITIS_HLS_INCLUDE = Path(__file__).resolve().parent / "vitis_hls_include"
SYSTEM_INCLUDE_DIRS = (Path("/usr/include"), Path("/usr/local/include"))  # `#include "stdio.h"` is a system header too
REPAIR_LOG = "extraction_repair.json"
MAX_ROUNDS = 8  # a recovered header may include more missing headers

RE_ADD_FILES = re.compile(r"^[ \t]*add_files[ \t]+(.*?)[ \t]*$", re.M)
RE_INCLUDE = re.compile(r'(?m)^[ \t]*#[ \t]*include[ \t]*"([^"\n]+)"')
RE_INCLUDE_ABSOLUTE = re.compile(r'(?m)^[ \t]*#[ \t]*include[ \t]*["<]((?:/|[A-Za-z]:[\\/])[^">\n]+)[">]')
RE_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
RE_MAIN = re.compile(r"(?m)^[ \t]*(?:int|void)[ \t]+main[ \t]*\(")
RE_DATA_LITERAL = re.compile(r'"([^"\n\\]*\.(?:' + "|".join(DATA_SUFFIXES) + r'))"')
RE_DATA_DIR = re.compile(r'#[ \t]*define[ \t]+DATA_DIR[ \t]+"([^"\n]*)"')
KEPT_FLAGS = ("-I", "-D", "-U", "-std=")


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _defines_main(p: Path) -> bool:
    return bool(RE_MAIN.search(RE_COMMENT.sub("", _read(p))))


def tcl_files(dir_design: Path) -> list[dict]:
    """The `add_files` entries of synth.tcl in script order: {"file", "tb", "cflags"} each. Quoted and braced
    file arguments are accepted; `-cflags` and `-csimflags` both apply to the C simulation build."""
    tcl = Path(dir_design) / "synth.tcl"
    if not tcl.exists():
        return []
    out: list[dict] = []
    for m in RE_ADD_FILES.finditer(_read(tcl)):
        try:
            toks = shlex.split(m.group(1).replace("{", '"').replace("}", '"'))
        except ValueError:
            continue
        tb, cflags, files = False, [], []
        i = 0
        while i < len(toks):
            t = toks[i]
            if t == "-tb":
                tb = True
            elif t in ("-cflags", "-csimflags") and i + 1 < len(toks):
                cflags += toks[i + 1].split()
                i += 1
            elif not t.startswith("-"):
                files.append(t)
            i += 1
        out += [{"file": f, "tb": tb, "cflags": " ".join(cflags)} for f in files]
    return out


def oracle_sources(dir_design: Path) -> dict:
    """The translation units the oracle compiles, the unit that defines `main` last, with the script's compile
    flags (`[pwd]` left for the caller to substitute). Returns {"sources", "cflags", "dropped": {file: why}}."""
    d = Path(dir_design)
    top_level = sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES)
    entries = tcl_files(d)
    listed = [e for e in entries if e["file"].lower().endswith(SOURCE_SUFFIXES)]
    dropped = {e["file"]: "listed in synth.tcl but missing" for e in listed if not (d / e["file"]).is_file()}
    sources = list(dict.fromkeys(e["file"] for e in listed if (d / e["file"]).is_file())) or list(top_level)
    tb_marked = {e["file"] for e in entries if e["tb"]}
    if not any(_defines_main(d / s) for s in sources):  # the script omits the testbench: take the top-level one
        extra = [s for s in top_level if s not in sources and _defines_main(d / s)]
        sources += [s for s in extra if s == "testbench.cpp"] or extra[:1]
    included = {Path(inc).name for s in sources for inc in RE_INCLUDE.findall(RE_COMMENT.sub("", _read(d / s)))}
    for s in list(sources):
        if Path(s).name in included and len(sources) > 1:
            sources.remove(s)
            dropped[s] = "included by another source"
    mains = [s for s in sources if _defines_main(d / s)]
    if len(mains) > 1:
        keep = ([m for m in mains if m in tb_marked] or [m for m in mains if Path(m).name == "testbench.cpp"]
                or [m for m in mains if re.search(r"test|_tb\b|bench", m, re.I)] or mains)[0]
        for m in mains:
            if m != keep:
                sources.remove(m)
                dropped[m] = f"defines main alongside {keep}"
        mains = [keep]
    if mains:
        sources = [s for s in sources if s != mains[0]] + [mains[0]]
    flags: list[str] = []
    for e in entries:
        if not (d / e["file"]).exists():
            continue
        for f in e["cflags"].split():
            if f.startswith(KEPT_FLAGS) and f not in flags:
                flags.append(f)
    return {"sources": sources, "cflags": flags, "dropped": dropped}


def _strip_dots(inc: str) -> str:
    parts = [x for x in Path(inc).parts if x not in ("..", ".")]
    return "/".join(parts)


class CloneIndex:
    """Files of a repository clone by path suffix, for recovering what the extraction left behind."""

    def __init__(self, dir_clone: Path):
        self.root = Path(dir_clone)
        self.files = [p for p in self.root.rglob("*") if p.is_file() and ".git" not in p.parts]

    def find(self, rel: str, hint: str = "") -> tuple[Path | None, str]:
        """The clone file whose path ends with `rel`; several hits are resolved by content, then by `hint`
        (the design name) in the path, then by path length. Returns (path, note)."""
        suffix = _strip_dots(rel)
        hits = [p for p in self.files if p.as_posix() == suffix or p.as_posix().endswith("/" + suffix)]
        if not hits:
            return None, "not in repo"
        if len(hits) == 1 or len({p.read_bytes() for p in hits}) == 1:
            return hits[0], ""
        named = [p for p in hits if hint and hint.lower() in p.as_posix().lower()]
        pick = sorted(named or hits, key=lambda p: (len(p.parts), p.as_posix()))[0]
        return pick, f"ambiguous: {len(hits)} candidates, took {pick.relative_to(self.root).as_posix()}"


def _absolute_tails(inc: str) -> list[str]:
    """The path suffixes of an absolute include, longest first, the bare file name last."""
    parts = [x for x in inc.replace("\\", "/").split("/") if x and not x.endswith(":")]
    return ["/".join(parts[k:]) for k in range(len(parts))]


def _design_files(d: Path) -> list[Path]:
    return [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES + HEADER_SUFFIXES]


def repair_includes(dir_design: Path, clone: CloneIndex | None = None, include_dirs: tuple[Path, ...] = (DIR_VITIS_HLS_INCLUDE,)) -> dict:
    """Make every quoted include resolve: a path that escapes the design (`../`) is pointed at the copy the
    extraction placed in the design when one exists, otherwise the file is recovered from the clone and placed
    under the design at its path without the `..` segments; a plain missing include is recovered next to the
    includer. A file the design already holds under its bare name wins over the clone (the extraction placed it
    there on purpose); tool and system headers are left to the include path. An absolute path (the author's
    machine, quoted or in angle brackets) never resolves the same way twice, so it is always rewritten: to the
    design's own copy of that file name, else `<tail>` for the longest path tail a tool or system include
    directory holds (SA4's `"/tools/Xilinx/Vitis_HLS/2020.2/include/gmp.h"` becomes `<gmp.h>`), else a copy
    recovered from the clone next to the includer."""
    d = Path(dir_design).resolve()
    log: dict = {"rewritten": {}, "copied": {}, "unresolved": []}
    for _ in range(MAX_ROUNDS):
        copied = False
        files = _design_files(d)
        for p in files:
            text = _read(p)
            new = text
            for inc in dict.fromkeys(RE_INCLUDE_ABSOLUTE.findall(RE_COMMENT.sub("", text))):
                key = f"{p.relative_to(d).as_posix()}: {inc}"
                tails = _absolute_tails(inc)
                local = [q for q in files if q != p and q.name == tails[-1]]
                tool = next((t for t in tails if any((i / t).is_file() for i in include_dirs + SYSTEM_INCLUDE_DIRS)), None)
                found = next(((s, n) for t in tails for s, n in [clone.find(t, d.name)] if s is not None), None) if clone is not None else None
                if local and len({q.read_bytes() for q in local}) == 1:
                    repl = '"' + Path(os.path.relpath(local[0], p.parent)).as_posix() + '"'
                elif tool is not None:
                    repl = f"<{tool}>"
                elif found is not None:
                    shutil.copy2(found[0], p.parent / tails[-1])
                    copied = True
                    log["copied"][(p.parent / tails[-1]).relative_to(d).as_posix()] = found[0].relative_to(clone.root).as_posix() + (f" ({found[1]})" if found[1] else "")
                    repl = f'"{tails[-1]}"'
                else:
                    log["unresolved"].append(key)
                    continue
                new = re.sub(r'(#[ \t]*include[ \t]*)["<]' + re.escape(inc) + '[">]', lambda m: m.group(1) + repl, new)
                log["rewritten"][key] = repl
            for inc in dict.fromkeys(RE_INCLUDE.findall(RE_COMMENT.sub("", text))):
                if RE_INCLUDE_ABSOLUTE.fullmatch(f'#include "{inc}"'):
                    continue  # handled above
                if (p.parent / inc).exists() or (d / inc).exists() or any((i / inc).exists() for i in include_dirs + SYSTEM_INCLUDE_DIRS):
                    continue  # resolves next to the includer, from the design root, or from a tool or system header
                key = f"{p.relative_to(d).as_posix()}: {inc}"
                target: Path | None = None
                local = [q for q in files if q.name == Path(inc).name]
                if local and len({q.read_bytes() for q in local}) == 1:
                    target = local[0]  # the extraction copied the file next to the includer, under its bare name
                elif clone is not None:
                    src, note = clone.find(inc, d.name)
                    if src is not None:
                        target = d / _strip_dots(inc) if inc.startswith(".") else p.parent / inc
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, target)
                        copied = True
                        log["copied"][target.relative_to(d).as_posix()] = (src.relative_to(clone.root).as_posix() + (f" ({note})" if note else ""))
                if target is None:
                    log["unresolved"].append(key)
                    continue
                rel = Path(os.path.relpath(target, p.parent)).as_posix()
                if rel != inc:
                    new = re.sub(r'(#[ \t]*include[ \t]*)"' + re.escape(inc) + '"', lambda m: m.group(1) + f'"{rel}"', new)
                    log["rewritten"][key] = rel
            if new != text:
                p.write_text(new, encoding="utf-8")
        if not copied:
            break
    log["unresolved"] = sorted(set(log["unresolved"]))
    return log


def repair_data_files(dir_design: Path, clone: CloneIndex) -> dict:
    """Copy from the clone every data file a source names in a string literal and the design does not hold.
    A literal starting with `/` is joined to the design's `DATA_DIR` define when there is one."""
    d = Path(dir_design).resolve()
    log: dict = {"copied": {}, "missing": []}
    texts = {p: _read(p) for p in _design_files(d)}
    data_dir = next((m.group(1) for t in texts.values() for m in [RE_DATA_DIR.search(t)] if m), "")
    for p, text in texts.items():
        for lit in dict.fromkeys(RE_DATA_LITERAL.findall(RE_COMMENT.sub("", text))):
            rel = lit.lstrip("/")
            if not rel or (d / rel).exists() or (data_dir and (d / data_dir / rel).exists()) or (p.parent / rel).exists():
                continue
            src, note = clone.find(rel, d.name)
            if src is None:
                log["missing"].append(lit)
                continue
            dst = d / data_dir / rel if lit.startswith("/") and data_dir else d / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            log["copied"][dst.relative_to(d).as_posix()] = src.relative_to(clone.root).as_posix() + (f" ({note})" if note else "")
    log["missing"] = sorted(set(log["missing"]))
    return log


STD_INCLUDES = (  # names Vitis's front end will not find unless the header is included (the original got it transitively)
    (re.compile(r"\bu?int(?:8|16|32|64)_t\b"), re.compile(r"#\s*include\s*<(?:stdint\.h|cstdint)>"), "#include <stdint.h>"),
    (re.compile(r"\b(?:INT|UINT|LONG|ULONG|SHRT|USHRT|CHAR|UCHAR)_(?:MAX|MIN)\b"), re.compile(r"#\s*include\s*<(?:limits\.h|climits)>"), "#include <limits.h>"),
    (re.compile(r"\bstd::(?:i|o)?stringstream\b"), re.compile(r"#\s*include\s*<sstream>"), "#include <sstream>"),
    (re.compile(r"\bstd::vector\b"), re.compile(r"#\s*include\s*<vector>"), "#include <vector>"),
)


def repair_std_includes(dir_design: Path) -> dict[str, list[str]]:
    """Add the standard header a file's own names need when it lacks the include (BitBlender's MurmurHash3.h
    uses uint32_t, ThunderGP's l2.h INT_MAX); Vitis compiles each unit on its own. Returns {file: [includes]}."""
    out: dict[str, list[str]] = {}
    for p in sorted(Path(dir_design).rglob("*")):
        if not p.is_file() or p.suffix.lower() not in SOURCE_SUFFIXES + (".h", ".hpp"):
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        code = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
        add = [inc for use, has, inc in STD_INCLUDES if use.search(code) and not has.search(code)]
        if add:
            p.write_text("".join(f"{inc}  // hlsfactory: extraction repair\n" for inc in add) + text, encoding="utf-8")
            out[p.relative_to(dir_design).as_posix()] = add
    return out


RE_GMP_INCLUDE = re.compile(r'(?m)^(?<!#ifndef __SYNTHESIS__\n)([ \t]*#[ \t]*include[ \t]*[<"]gmp\.h[>"][^\n]*)$')


def repair_gmp_include(dir_design: Path) -> list[str]:
    """`#include <gmp.h>` before ap_int.h is an old co-simulation workaround; Vitis 2024.1 keeps gmp.h off the
    synthesis include path (`'gmp.h' file not found`: SA4, ViT_compute, Spector template_matching). The include is
    fenced with `#ifndef __SYNTHESIS__`, so the C build is unchanged. Returns the files edited."""
    out: list[str] = []
    for p in sorted(Path(dir_design).rglob("*")):
        if not p.is_file() or p.suffix.lower() not in SOURCE_SUFFIXES + HEADER_SUFFIXES:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        new = RE_GMP_INCLUDE.sub(lambda m: f"#ifndef __SYNTHESIS__\n{m.group(1)}\n#endif  // hlsfactory: extraction repair", text)
        if new != text:
            p.write_text(new, encoding="utf-8")
            out.append(p.relative_to(dir_design).as_posix())
    return out


AP_CINT_STANDIN = Path(__file__).resolve().parent / "vitis_hls_include" / "ap_cint.h"


def repair_ap_cint(dir_design: Path) -> dict:
    """Vitis 2024.1 has no `ap_cint.h` (C arbitrary-precision integers): a design that includes it gets the
    harness stand-in (intN as ap_int<N>, C++ only), and its `.c` units become `.cpp` in place, in `synth.tcl`
    and in any `#include` of them (CLINK). Returns what moved."""
    dir_design = Path(dir_design)
    files = [p for p in sorted(dir_design.rglob("*")) if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES + (".h", ".hpp")]
    users = [p for p in files if re.search(r'#\s*include\s*["<]ap_cint\.h[">]', p.read_text(encoding="utf-8", errors="replace"))]
    if not users or (dir_design / "ap_cint.h").exists():
        return {}
    shutil.copy2(AP_CINT_STANDIN, dir_design / "ap_cint.h")
    renamed: dict[str, str] = {}
    for p in files:
        if p.suffix.lower() == ".c" and not p.with_suffix(".cpp").exists():
            p.rename(p.with_suffix(".cpp"))
            renamed[p.relative_to(dir_design).as_posix()] = p.with_suffix(".cpp").relative_to(dir_design).as_posix()
    for p in [dir_design / "synth.tcl"] + [q if q.suffix.lower() != ".c" else q.with_suffix(".cpp") for q in files]:
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        new = text
        for old, nw in renamed.items():
            new = re.sub(r"(?<![\w/])" + re.escape(old) + r"(?![\w.])", nw, new)
            new = re.sub(r"(?<![\w/])" + re.escape(Path(old).name) + r"(?![\w.])", Path(nw).name, new)
        if new != text:
            p.write_text(new, encoding="utf-8")
    return {"standin": "ap_cint.h", "renamed": renamed}


def repair_extraction(dir_design: Path, dir_clone: Path | None = None) -> dict:
    """Run every repair on a design in place and write the log next to it."""
    clone = CloneIndex(dir_clone) if dir_clone and Path(dir_clone).is_dir() else None
    log = {"clone": str(dir_clone) if clone else None, "includes": repair_includes(dir_design, clone)}
    if clone is not None:
        log["data"] = repair_data_files(dir_design, clone)
    log["std_includes"] = repair_std_includes(dir_design)
    log["ap_cint"] = repair_ap_cint(dir_design)
    log["gmp"] = repair_gmp_include(dir_design)
    log["sources"] = oracle_sources(dir_design)
    (Path(dir_design) / REPAIR_LOG).write_text(json.dumps(log, indent=2), encoding="utf-8")
    return log
