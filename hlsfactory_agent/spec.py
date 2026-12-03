from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class SynthResult:
    status: str  # PASS | FAILED | TIMEOUT
    latency: int | None = None
    throughput: int | None = None
    area: float | None = None
    first_error: str = ""
    failure_class: str = ""
    directives: dict[str, int] = field(default_factory=dict)  # resource var -> paths it was applied to
    resources: dict[str, int | None] = field(default_factory=dict)  # tool-specific counts, e.g. Vitis BRAM/DSP/FF/LUT


@dataclass(frozen=True)
class PragmaRule:
    """How one source-tool pragma maps onto the target tool."""

    source: str
    target: str | None
    placement: str
    note: str = ""
    category: str = "translate"


@dataclass(frozen=True)
class TargetSpec:
    name: str
    display_name: str
    include_dir: Path
    include_dir_name: str
    cxx_std_check: str
    header_map: dict[str, str]
    type_map: dict[str, str]
    pragma_rules: tuple[PragmaRule, ...]
    forbidden_patterns: tuple[str, ...]
    required_files: tuple[str, ...]
    driver_file: str
    driver_required_tokens: tuple[str, ...]
    top_marker: str
    extra_rules: tuple[str, ...] = field(default_factory=tuple)
    directive_rules: dict[str, str] = field(default_factory=dict)
    # forbidden in the DUT only; the testbench is compiled, never synthesized
    dut_forbidden_patterns: tuple[str, ...] = field(default_factory=tuple)
    # regex a file in the DUT's include closure must match for the DUT-only rules to apply to it (empty: every
    # file in the closure); a whole-program target names its device-code markers here
    dut_scope: str = ""
    # (regex a DUT file may use, include line it then needs): the pre-pass inserts it, the check enforces it
    required_includes: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    blocking_types: tuple[str, ...] = field(default_factory=tuple)
    # target-specific static checks on the agent's output: each returns failure messages (empty = pass)
    extra_checks: tuple[Callable[[Path], list[str]], ...] = field(default_factory=tuple)
    # additional header directories copied into the run area as (source_dir, name_in_run_area)
    extra_include_dirs: tuple[tuple[Path, str], ...] = field(default_factory=tuple)
    # "c++" (default) or "c": the compile checks and the prompt use clang -std=<cxx_std_check> for C, and the
    # testbench lives in the kernel file (main) rather than in testbench.cpp
    language: str = "c++"
    # False when the pre-pass output is not yet legal for the target (a different language): the agent's edits are
    # not fenced to the residue list
    fence: bool = True
    # (syntax check, testbench build) compiler prefixes when the host clang cannot compile the target's language
    # (SYCL): the target's install is then mounted into the agent's container as well
    check_commands: tuple[str, str] | None = None
    # synthesis gate: runs in a fresh container with the tool named by `tool` bind-mounted read-only
    # (hlsfactory_agent.tools); `$NAME` in synth_command expands from the tool's and synth_env's variables
    tool: str = ""
    synth_command: tuple[str, ...] = field(default_factory=tuple)
    synth_timeout_s: int = 1200
    synth_env: dict[str, str] = field(default_factory=dict)
    # files written into the run area before synth_command runs
    synth_files: dict[str, str] = field(default_factory=dict)
    # glob, relative to the run area, that must match for a PASS to count
    synth_success_marker: str = ""
    parse_report: Callable[[Path], SynthResult] | None = None
    # one generic recovery edit keyed on the failed run's own messages: copies the sources of dir_failed into
    # dir_next with the edit applied and returns the step name, or None when no step applies
    degrade_step: Callable[[Path, Path], str | None] | None = None

    @property
    def include_dir_names(self) -> list[str]:
        return [self.include_dir_name] + [name for _, name in self.extra_include_dirs]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["include_dir"] = str(self.include_dir)
        d["extra_include_dirs"] = [[str(p), n] for p, n in self.extra_include_dirs]
        d["extra_checks"] = [f.__name__ for f in self.extra_checks]
        d["parse_report"] = self.parse_report.__name__ if self.parse_report else None
        d["degrade_step"] = self.degrade_step.__name__ if self.degrade_step else None
        return d
