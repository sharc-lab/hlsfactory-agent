"""Altera HLS IP Gen (beta 2026.1, `ahls`): the SYCL successor of the discontinued Intel HLS Compiler (i++).

A kernel is a functor submitted with `single_task`. The top function keeps its name and body and is called from
the functor, so the testbench changes only where it allocates the arrays the kernel touches (USM) and where it
calls the top (`HLS_RUN`, from the harness's `hls_sycl_tb.hpp`). Loop pragmas become attributes on the line
before the loop. The host clang cannot compile SYCL, so the compile checks and the testbench run use the
tool's own compiler in emulation mode; the synthesis gate is the Agilex 7 early-link report, which schedules
the design and writes its RTL without a Quartus licence.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from hlsfactory_agent.spec import PragmaRule, SynthResult, TargetSpec
from hlsfactory_agent.tools import AHLS, ALTERA_HLS_MOUNT

DIR_PKG = Path(__file__).resolve().parent.parent
DIR_ALTERA_INCLUDE = DIR_PKG / "altera_include"
TB_SHIM = "hls_sycl_tb.hpp"  # host-side queue, USM allocation and HLS_RUN for the translated testbench

TARGET_DEVICE = "Agilex7"
CLOCK = "100MHz"  # the 10 ns period the other targets use
EMU_FLAGS = ("-DFPGA_EMULATOR", "-Xsemulator")
HW_FLAGS = ("-DFPGA_HARDWARE", "-Xshardware", "-fsycl-link=early", f"-Xstarget={TARGET_DEVICE}", f"-Xsclock={CLOCK}")
OUTPUT = "design.a"
PROJECT = "design.prj"  # named after the output
REPORT_JSON = f"{PROJECT}/reports/resources/json"
SYNTH_OUTPUTS = (PROJECT, OUTPUT, "synth_stdout.log", "synth_result.json")


def render_altera_driver(top: str, sources: list[str], testbench: str | None) -> str:
    """Every source compiles, the testbench included: it is the host program that submits the kernel, and
    without a submission there is no kernel to report on."""
    files = list(sources) + ([testbench] if testbench and testbench not in sources else [])
    return (
        "#!/bin/sh\n"
        f"# HLS IP Gen early-link report for top `{top}`; the harness mounts the install at {ALTERA_HLS_MOUNT}\n"
        "# and sets the environment of its fpgavars.sh. The report lands in design.prj/reports.\n"
        "# The hardware flow rejects a source whose name does not begin with a letter (2mm.cpp): it compiles a copy.\n"
        "set -e\nsrcs=\"\"\n"
        f"for f in {' '.join(files)}; do\n"
        "  case \"$(basename \"$f\")\" in [A-Za-z]*) ;; *) cp -f \"$f\" \"$(dirname \"$f\")/src_$(basename \"$f\")\"; f=\"$(dirname \"$f\")/src_$(basename \"$f\")\";; esac\n"
        "  srcs=\"$srcs $f\"\ndone\n"
        f"exec {AHLS} {' '.join(HW_FLAGS)} -I. $srcs -o {OUTPUT}\n"
    )


# first match wins; keys are fragments of the compiler's messages
FAILURE_CLASSES = (
    ("Couldn't achieve user-specified II", "ii-unachievable"),
    ("Couldn't achieve user specified pragma ii", "ii-unachievable"),
    ("SYCL kernel cannot call an undefined function", "device-code-visibility"),
    ("SYCL kernel cannot call a recursive function", "recursion"),
    ("SYCL kernel cannot call through a function pointer", "function-pointer"),
    ("SYCL kernel cannot", "unsupported-in-kernel"),
    ("not supported on the device", "unsupported-in-kernel"),
    ("Verilog generator FAILED", "hls-backend"),
    ("error:", "compile-error"),
    ("Segmentation fault", "tool-crash"),
)
RE_ERROR = re.compile(r"^(?:.*: error: .*|.*Compiler Error: .*|Error: .*)$", re.M)
# two wordings: "user-specified II for loop" and "user specified pragma ii directive as the loop could not be pipelined"
RE_II_ERROR = re.compile(r"^(\S+?):(\d+): Compiler Error: Couldn't achieve user[- ]specified (?:II|pragma ii)", re.M)
RE_II_ATTR = re.compile(r"\[\[intel::initiation_interval\(\d+\)\]\]")


def classify_altera_error(log: str) -> str:
    return next((name for key, name in FAILURE_CLASSES if key in log), "other")


def _first_error(log: str) -> str:
    m = RE_ERROR.search(log)
    return m.group(0).strip()[:300] if m else ""


def _ndjson(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]


def _num(x) -> int | None:
    s = str(x).replace(",", "").strip().lstrip("~")
    return int(s) if s.isdigit() else None


def parse_altera_report(dir_run: Path) -> SynthResult:
    """PASS when the compiler reported no error and wrote the resource summary. Resources are the estimated
    Agilex 7 totals of the early-link report; `max_II` is the largest loop initiation interval it scheduled.
    No latency: the report stage runs no simulation."""
    f_log = dir_run / "synth_stdout.log"
    log = f_log.read_text(encoding="utf-8", errors="replace") if f_log.exists() else ""
    summary = dir_run / REPORT_JSON / "summary.ndjson"
    if RE_ERROR.search(log) or not summary.exists():
        cls = classify_altera_error(log)
        return SynthResult("FAILED", first_error=_first_error(log), failure_class=cls if cls != "other" or log.strip() else "no-report")
    rows = _ndjson(summary)
    header = next((r for r in rows if r.get("summary_type") == "estimatedResources"), None)
    total = next((r for r in rows if r.get("parent") == "estimatedResources" and r.get("name") == "Total"), None)
    if not header or not total:
        return SynthResult("FAILED", first_error="summary.ndjson has no estimatedResources table", failure_class="no-report")
    counts = {c.strip(): v for c, v in zip(header["columns"][1:], total["data"])}
    resources: dict[str, int | None] = {k: _num(counts.get(c)) for k, c in (("LUT", "ALUTs"), ("FF", "FFs"), ("RAM", "RAMs"), ("DSP", "DSPs"), ("MLAB", "MLABs"))}
    loops = dir_run / REPORT_JSON / "loops.ndjson"
    iis = [_num(r["data"][1]) for r in _ndjson(loops) if r.get("depth", 0) >= 2 and len(r.get("data", [])) > 1] if loops.exists() else []
    resources["max_II"] = max((v for v in iis if v is not None), default=None)
    return SynthResult("PASS", resources=resources)


def altera_degrade_step(dir_failed: Path, dir_next: Path) -> str | None:
    """One knob: a loop whose requested II the scheduler cannot meet is a compile error here, not a warning as
    in Vitis. The attribute on each loop the log names (the line before it, or its own line) is removed so the
    compiler picks the II itself; the sources are otherwise copied as they are."""
    f_log = dir_failed / "synth_stdout.log"
    log = f_log.read_text(encoding="utf-8", errors="replace") if f_log.exists() else ""
    hits = sorted({(Path(f).name, int(n)) for f, n in RE_II_ERROR.findall(log)})
    # the driver compiles a `src_<name>` copy of a source whose name does not start with a letter and re-creates it
    # on every run, so the edit must land on the original
    hits = [(n[4:] if n.startswith("src_") and (dir_failed / n[4:]).exists() else n, l) for n, l in hits]
    if not hits:
        return None
    if dir_next.exists():
        shutil.rmtree(dir_next)
    shutil.copytree(dir_failed, dir_next, ignore=shutil.ignore_patterns(*SYNTH_OUTPUTS))
    done: list[str] = []
    for name, line in hits:
        p = next((q for q in sorted(dir_next.rglob(name)) if q.is_file()), None)
        if p is None:
            continue
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        for k in range(min(line, len(lines)) - 1, max(line - 5, 0) - 1, -1):  # the loop's line, then up to four above it
            if RE_II_ATTR.search(lines[k]):
                lines[k] = RE_II_ATTR.sub("/* initiation_interval dropped: the scheduler could not meet it */", lines[k])
                done.append(f"{name}:{k + 1}")
                break
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if not done:
        shutil.rmtree(dir_next)
        return None
    return "drop_ii:" + ",".join(done)


RE_KERNEL_FUNCTOR = re.compile(r"\[\[intel::kernel_args_restrict\]\]")
RE_SUBMIT = re.compile(r"\bHLS_RUN\s*\(|\.single_task\b")


def check_kernel_submission(dir_output: Path) -> list[str]:
    """There is a kernel only if a functor carries `kernel_args_restrict` and the testbench submits it."""
    texts = {p: p.read_text(encoding="utf-8", errors="replace") for p in sorted(dir_output.rglob("*"))
             if p.is_file() and p.suffix.lower() in (".cpp", ".cc", ".h", ".hpp")}
    out: list[str] = []
    if not any(RE_KERNEL_FUNCTOR.search(t) for p, t in texts.items() if p.name != "testbench.cpp"):
        out.append("no kernel functor: a struct with one member per top parameter and "
                   "`[[intel::kernel_args_restrict]] void operator()() const { top(members...); }` is required")
    if not any(RE_SUBMIT.search(t) for p, t in texts.items() if p.name == "testbench.cpp"):
        out.append("testbench.cpp never submits the kernel: every call of the top becomes `HLS_RUN(<Top>Kernel, args...)`")
    return out


_DROP = "removed from source"
ALTERA = TargetSpec(
    name="altera",
    display_name="Altera HLS IP Gen (SYCL)",
    include_dir=DIR_ALTERA_INCLUDE,
    include_dir_name="altera_include",
    cxx_std_check="c++17",
    fence=False,
    header_map={
        "ap_int.h": "<sycl/ext/altera/ac_types/ac_int.hpp>",
        "ap_fixed.h": "<sycl/ext/altera/ac_types/ac_fixed.hpp>",
        "hls_stream.h": "<sycl/ext/altera/fpga_extensions.hpp> (pipes)",
        "hls_math.h": "<cmath>",
    },
    type_map={
        "ap_int<N>": "ac_int<N, true>",
        "ap_uint<N>": "ac_int<N, false>",
        "ap_fixed<W, I>": "ac_fixed<W, I, true>",
        "ap_ufixed<W, I>": "ac_fixed<W, I, false>",
        "ap_fixed<W, I, AP_RND, AP_SAT>": "ac_fixed<W, I, true, AC_RND, AC_SAT>",
        "T a[N] (top parameter)": "T *a  (an Avalon memory-mapped host port; the testbench allocates it with hls_alloc)",
        "T a[N][M] (top parameter)": "T (*a)[M]",
        "T &x (scalar the top writes)": "T *x",
        "hls::stream<T> (top parameter)": "a file-scope pipe `using XPipe = sycl::ext::altera::experimental::pipe<class XPipeID, T, DEPTH>;`, the parameter removed",
        "stream.read() / stream.write(v)": "XPipe::read() / XPipe::write(v) in the kernel; XPipe::write(hls_queue(), v) / XPipe::read(hls_queue()) in the testbench",
        "x.range(hi, lo)": "x.slc<hi - lo + 1>(lo)",
        "x[i] (single bit)": "x[i]",
        "float / double": "kept as they are (std::sqrt, std::abs, cos ... from <cmath> work in the kernel)",
    },
    pragma_rules=(
        PragmaRule(
            source="#pragma HLS PIPELINE II=n  (inside the loop body)",
            target="[[intel::initiation_interval(n)]]",
            placement="on the line directly BEFORE the `for`/`while` (after a loop label)",
            note="A hard constraint: the compile fails when the scheduler cannot meet it (the harness then drops it). Loops pipeline by themselves without it.",
        ),
        PragmaRule(
            source="#pragma HLS PIPELINE  (no II, inside the loop body)",
            target="[[intel::initiation_interval(1)]]",
            placement="on the line directly BEFORE the `for`/`while`",
        ),
        PragmaRule(
            source="#pragma HLS UNROLL  (inside the loop body)",
            target="#pragma unroll",
            placement="on the line directly BEFORE the `for`/`while`",
        ),
        PragmaRule(
            source="#pragma HLS UNROLL factor=n  (inside the loop body)",
            target="#pragma unroll n",
            placement="on the line directly BEFORE the `for`/`while`",
        ),
        PragmaRule(
            source="#pragma HLS INLINE",
            target=None,
            placement=_DROP,
            note="Every call inside a kernel is inlined by the compiler. Remove and list as DROPPED.",
            category="absent",
        ),
        PragmaRule(
            source="#pragma HLS DATAFLOW",
            target=None,
            placement=_DROP,
            note="Lossy: the stages run one after another inside the single kernel (a multi-kernel pipe pipeline is out of scope). Remove and list as DROPPED.",
            category="lossy",
        ),
        PragmaRule(
            source="#pragma HLS INTERFACE ...",
            target=None,
            placement=_DROP,
            note="Interfaces come from the functor's member types: a pointer is an Avalon memory-mapped host, a scalar a control register. Remove and list as DROPPED.",
            category="directive",
        ),
        PragmaRule(
            source="#pragma HLS ARRAY_PARTITION variable=a type=complete ...  (a local array of the kernel)",
            target="[[intel::fpga_register]]",
            placement="on the line directly BEFORE the array's declaration",
            note="Only for an array declared inside the kernel; a partition of a top parameter (a memory port) or a cyclic/block partition has no equivalent: list those as DROPPED.",
        ),
        PragmaRule(
            source="#pragma HLS DEPENDENCE variable=a inter false  (inside the loop body)",
            target="[[intel::ivdep(a)]]",
            placement="on the line directly BEFORE the `for`/`while`",
            note="Any other DEPENDENCE form is DROPPED.",
        ),
        PragmaRule(
            source="#pragma HLS STREAM variable=s depth=n",
            target=None,
            placement="removed from source; `n` becomes the pipe's DEPTH",
            note="List as TRANSLATED (directive).",
            category="directive",
        ),
        PragmaRule(
            source="#pragma HLS LOOP_TRIPCOUNT ...",
            target=None,
            placement=_DROP,
            note="Analysis-only pragma. Remove and list as DROPPED.",
            category="advisory",
        ),
        PragmaRule(
            source="any other #pragma HLS ... (BIND_STORAGE, RESOURCE, BIND_OP, ALLOCATION, ...)",
            target=None,
            placement=_DROP,
            note="Remove and list as DROPPED with the original text.",
            category="absent",
        ),
    ),
    forbidden_patterns=(
        r"\bap_int\s*<",
        r"\bap_uint\s*<",
        r"\bap_fixed\s*<",
        r"\bap_ufixed\s*<",
        r"\bhls::stream\b",
        r"#\s*pragma\s+HLS\b",
        r"[\"<]ap_int\.h[\">]",
        r"[\"<]ap_fixed\.h[\">]",
        r"[\"<]hls_stream\.h[\">]",
        r"[\"<]hls_math\.h[\">]",
        r"#\s*include\s*\"[^\"]*/hls_sycl_tb\.hpp\"",  # the shim sits next to the design; a run-area path breaks synthesis (vga)
    ),
    dut_forbidden_patterns=(
        r"\bnew\s+[A-Za-z_]|\bmalloc\s*\(|\bstd::(vector|string|map)\b",  # no dynamic memory in device code
        r"(?<![\w.])(printf|puts|std::cout)\b",  # the kernel cannot print; the testbench may
    ),
    # device code is what the attributes, SYCL_EXTERNAL and the pipe API mark; host-only helpers in the closure are legal
    dut_scope=r"SYCL_EXTERNAL|\[\[intel::|::(read|write)\s*\(",
    required_includes=(
        (r"\bu?int(8|16|32|64)_t\b", "#include <stdint.h>"),
        (r"\bac_int\s*<", "#include <sycl/ext/altera/ac_types/ac_int.hpp>"),
        (r"\bac_fixed\s*<", "#include <sycl/ext/altera/ac_types/ac_fixed.hpp>"),
        (r"\bSYCL_EXTERNAL\b|\[\[intel::|\bsycl::", "#include <sycl/sycl.hpp>"),
    ),
    blocking_types=("hls::vector",),
    extra_checks=(check_kernel_submission,),
    required_files=("testbench.cpp", "run_altera.sh", "translation_report.md"),
    driver_file="run_altera.sh",
    driver_required_tokens=("ahls", "-Xshardware", "-fsycl-link=early"),
    top_marker="",  # the kernel is the functor the testbench submits; check_kernel_submission looks for it
    extra_rules=(
        "Keep the top function with its name, parameter order and body: it is plain C++ compiled for the device. Its array "
        "parameters become pointers (`T a[N]` -> `T *a`, `T a[N][M]` -> `T (*a)[M]`) and a scalar it writes through a reference "
        "becomes a pointer (`int &r` -> `int *r`, written as `*r = ...`). Put `SYCL_EXTERNAL` before its declaration and its "
        "definition (needs `#include <sycl/sycl.hpp>`), and before every function it calls that is defined in another .cpp file; "
        "functions in the same file or in headers need nothing.",
        "Next to the top's declaration, in the header the testbench includes (create `<top>.h` if the design has none), define "
        "the kernel functor `struct <Top>Kernel` with one member per top parameter, same name and type, and "
        "`[[intel::kernel_args_restrict]] void operator()() const { <top>(member, ...); }`. The attribute tells the compiler the "
        "pointers never alias; without it every loop that reads one array and writes another fails its II.",
        "The testbench includes `hls_sycl_tb.hpp` (provided next to the design). Every array it passes to the top is allocated with "
        "`T *a = hls_alloc<T>(N);` instead of `T a[N];` (2-D: `T (*a)[M] = (T (*)[M]) hls_alloc<T>(N * M);`), filled and checked the "
        "same way, and released with `hls_free(a)` before `main` returns; a scalar the top writes is passed as `&x`. Every call "
        "`top(a, n, out);` becomes `HLS_RUN(<Top>Kernel, a, n, out);` (the macro submits the functor on the emulator queue and "
        "waits), however many times the testbench calls it. Nothing else in the testbench changes.",
        "`[[intel::initiation_interval(n)]]`, `#pragma unroll`, `#pragma unroll n` and `[[intel::ivdep(a)]]` go on the line directly "
        "BEFORE the loop (after its label, if any); inside the body they are ignored or rejected. The requested II is a hard "
        "constraint: keep the pre-pass's attributes but add no new ones, and when a loop both reads and writes the same array "
        "element, compute into a local and store once.",
        "Device code (the top and everything it calls) may not allocate memory, recurse, call through function pointers or virtual "
        "functions, throw, use `std::vector`/`std::string`, or print; `static const` tables and local arrays are fine. `std::sqrt`, "
        "`std::abs`, `cos`, `exp` ... from `<cmath>` work on float and double in the kernel. `ac_int`/`ac_fixed` come from "
        "`<sycl/ext/altera/ac_types/ac_int.hpp>` and `.../ac_fixed.hpp` with the same template arguments as Catapult's "
        "(`ac_int<W, S>`, `ac_fixed<W, I, S, Q, O>`; `.slc<n>(lo)`, `.set_slc`, `[i]`, `.to_int()`).",
        "A `hls::stream<T>` has no parameter form. Declare a pipe at file scope in the header, `using XPipe = "
        "sycl::ext::altera::experimental::pipe<class XPipeID, T, DEPTH>;` (DEPTH = the STREAM depth, else the number of elements "
        "the testbench writes before the call), drop that parameter from the top, the functor and HLS_RUN, and use `XPipe::read()` "
        "/ `XPipe::write(v)` in the kernel; the testbench feeds it with `XPipe::write(hls_queue(), v)` before HLS_RUN and drains it "
        "with `XPipe::read(hls_queue())` after. `.empty()` has no equivalent: the kernel must know how many elements to read.",
        "The report stage (`run_altera.sh`) compiles every .cpp file including the testbench for the hardware flow, so the testbench "
        "may use nothing that only the emulator provides; file I/O, printf and <cmath> on the host are fine.",
    ),
    tool="altera",
    synth_command=("sh", "run_altera.sh"),
    synth_timeout_s=1200,
    synth_files={TB_SHIM: (DIR_ALTERA_INCLUDE / TB_SHIM).read_text(encoding="utf-8")},
    synth_success_marker=f"{PROJECT}/*.sv",  # the early-link step emits the RTL IP (kernel_system.sv and friends) plus the report
    parse_report=parse_altera_report,
    degrade_step=altera_degrade_step,
    check_commands=(AHLS, f"{AHLS} {' '.join(EMU_FLAGS)}"),
)
