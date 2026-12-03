# Daily notes

One entry per working session, newest last. Two sentences: what worked, what did not.
Concrete (numbers, design names, error codes); written for someone who was not in the session.

## 2026-09-21 (Monday)
Worked: Ran all 16 hpfft designs through Catapult 2026.2 in both arms (with and without the 221 resource directives) plus Vitis HLS 2024.1 on the originals, after a set of arm-identical source fixes made the translated C++ synthesizable at all.
Didn't: All 221 directives errored with `Unknown path '/FFT_TOP/<var>:rsc'` (before/after byte-identical), and only 3 of 16 designs reach `go extract` in either arm, so the pipeline's pass rate was measuring compile-and-correctness, not synthesizability.

## 2026-09-22 (Tuesday)
Worked: Found that `directive get "/TOP/*/…:rsc" -match glob` after `go assembly` lists the real resource paths, and applying INTERLEAVE 8 to the discovered `data_0` paths on n1024_UF2 was accepted 8/8 and cut latency 16% (2x1024-deep RAMs -> 16x128-deep banks) — directives can be derived from the tool instead of predicted.
Didn't: The 13 non-synthesizing designs fail for structural translation reasons (arrays shared across sibling blocks, logic mixed with interconnect, II=1 float accumulators needing II>=4, too few RAM ports), none of which directives can fix.

## 2026-09-23 (Wednesday)
Worked: Replaced predicted Catapult directive paths with a `resource_directive` Tcl proc that enumerates real `:rsc` paths after `go assembly` (plus dimension-aware partition rules and full array dims in scan); on n1024_UF2 all 17 rendered directives hit real resources, `go extract` passed, latency fell 16% (59132 -> 49404) with the RAM banking changed as directed, 13 tests pass, nothing committed.
Didn't: Docker is still unusable here (not in the `docker` group; rootless needs /etc/subuid) so the LLM stage can't be exercised, and the first validation exposed that `complete dim=1` on a 2-D array used to mean 1024 registers (MEM-8) — a table bug the old zero-hit paths had been hiding.

## 2026-09-24 (Thursday)
Worked: Docker access arrived, the `hlsfactory-agent` image was built and the full pipeline (pre-pass, Pi agent, checks, synthesis gate) ran end to end on this machine for the first time: `vitis_mac` passes the gate with its derived directive hitting 1 resource, and all 16 hpfft FFTs pass the translation checks after a pre-pass fix for multi-line top signatures.
Didn't: 0 of 16 FFTs synthesize — every one is rejected by Catapult's front end within seconds (9x `uint16_t` undefined CRD-20, 4x `std::complex` CIN-15, 3x the same after re-run), so the dialect rules for `<stdint.h>`, `std::complex` -> `ac_complex` and float -> `ac_ieee_float32` are the blocking work before derived directives or degrade steps can matter.

## 2026-09-25 (Friday)
Worked: Set up a persistent tmux session and detached job launching after an SSH drop killed run 2; the dialect rules moved the pipeline's synthesis result from 1/17 to 3/17 (MAC + both original_C_style) with no front-end rejections left, and a new DUT-only check layer (forbidden float math incl. cosf, std::complex, non-static channels, missing <stdint.h>) plus `--attempts` now catches the agent undoing the pre-pass instead of letting it reach Catapult.
Didn't: Run 3 with two attempts stayed at 3/17 because the agent regresses the pre-pass in every retry it gets (deletes `#include <stdint.h>`, reintroduces std::complex and hls_vector, drops `static`), so 3 designs failed checks and 2 reached Catapult with removed includes; with pipelining now binding, 6 of 17 hit the 20-minute gate timeout in Catapult's loops/memories transforms.

## 2026-09-26 (Saturday)
Worked: Fenced the agent to the residue list (an edit elsewhere fails the check and the retry prompt quotes the pre-pass text to restore), replaced runtime `cos`/`sin` with a CORDIC `ac_float_trig.h` shim built on vendored `ac_math` plus a 1e-4 testbench tolerance, added a synth-only Vitis `TargetSpec` with `run.py --synth {both,source,target,none}`, `--synth-timeout` and a content-hash synthesis cache (MAC: 44 s in Vitis, then instant), rendered `BIND_STORAGE ram_1p/s2p/2p/t2p` to `ccs_ram_sync_{singleport,1R1W,dualport}` mappings and `STREAM depth` to `FIFO_DEPTH` on `:cns` channel paths (both accepted by Catapult in probes, MEM-4), imported 24 HLSFactory vitis_examples/pp4fpgas designs of which 23 synthesize in Vitis (uram_ecc needs a URAM part), and turned control 2's two compile errors into pre-pass rules (`x.range(i, i)` -> `x[i]`, 12 designs; native double arithmetic feeding an `ac_ieee_float64` wrapped per operand, CIN-291, 4 designs); 17 tests pass, nothing committed.
Didn't: Run 4 (fenced agent, 2 attempts, old fence) passed the checks on 5/17 and the Catapult gate on 3 (MAC, both original_C_style); re-scored with the current fence 10/17 pass static, but the 5 extra designs gated give 1 SCHD-4 and 4 timeouts. Control 2 (pre-pass + shims, no agent) was 0/16 on the two errors above; control 3 with the new rules is 2/16 (both original_C_style, the CORDIC twiddles synthesize at 302224 / 101898 cycles), 2 SCHD-20 (no_StagePipeline, float accumulate at II=1), 2 SCHD-4 (n256_UF1/UF2, 26 directives applied) and 10 timeouts. Probes on n1024_UF2 showed the timeouts are the 20-min budget, not the CORDIC loop: with a literal twiddle table or with a 60-min budget the flow ends after 24-30 min at the same SCHD-4 (512-word array needs 2 ports, Catapult's default `ccs_ram_sync_1R1W` has 1), so the next lever is a dual-port-by-default memory policy in the directive channel: two probes of it were inconclusive (mapping every `:rsc` path also hit the channel ports, IFSYN-7; filtering on `directive get -FIFO_DEPTH` skipped everything since it succeeds on memories too), so the policy should be emitted per array from the scan's inventory via `resource_directive <var> -MAP_TO_MODULE {ccs_sample_mem.ccs_ram_sync_dualport}`, which is untested.

## 2026-09-27 (Sunday)
Worked: Wired the dual-port default into the directive channel: the scan now inventories every DUT array (`arrays`: name, dims, size, scope, const) and every array above Catapult's `MEM_MAP_THRESHOLD` (32 words) with no `BIND_STORAGE`, not const and not register-mapped gets `-MAP_TO_MODULE {ccs_sample_mem.ccs_ram_sync_dualport}`, the memory Vitis gives arrays implicitly; `run.tcl` also sets `FIFO_DEPTH 8` globally (HIER-47 on unbuffered channels); 17 tests pass, nothing committed. Control 4 (pre-pass + directives, no agent, 2400 s budget) is 2/16 like control 3 but every design moved past its old error into a policy class: SCHD-4 cleared on n256_UF1/UF2 and n1024_UF2 (the 28-30 dual-port directives all hit).
Didn't: The four remaining walls are architecture, not dialect. (a) channel-fifo, 5 designs (n1024_UF1, n256_UF1/UF2/UF4/UF8): a static `ac_channel` between two inlined functions has no legal module even with FIFO_DEPTH 8 applied (HIER-47 plus an internal assertion ASSERT-1), so `#pragma HLS dataflow` regions need the DATAFLOW -> `hls_design block` policy the pre-pass does not apply; (b) SCHD-4 again on n1024_UF2 but now "4 needed, 2 available" of the dual-port RAM for `data_rev_stream`, which is an INTERLEAVE-from-the-error degrade step; (c) SCHD-20 float accumulate at II=1 on both no_StagePipeline designs and n256_UF16, the relax-II step; (d) 40-minute timeouts on n1024 UF4/UF8/UF16/UF32 and n256_UF32, the highest unroll factors, inside the memories transform.

## 2026-09-29 (Tuesday)
Worked: Removed the vendored `ac_math` (tool libraries stay with the tool) and moved synthesis into containers: `hlsfactory_agent/tools.py` resolves the host installs into read-only mounts (Catapult from `MGC_HOME`, Vitis HLS 2024.1 with its matching Vivado, after hls-eval's resolver), `run_synth` runs the tool in a fresh container as the calling user, the image gained `libc6-dev-i386`, `locales`/`en_US.UTF-8` and `libtinfo5` (the three things that broke in throwaway-container tests), and `run.py` now stops at compile by default with `--synth` (both sides), `--no-translate` and `--agent-tools` (off: the agent never sees a tool); MAC synthesizes through the container path in Vitis (16 s) and Catapult (latency 8). Also added the DATAFLOW -> `hls_design block` pre-pass rule (callees of a dataflow region whose parameters are channels or scalars) and the degrade loop (`run_synth_degraded`, `--degrade 2`): SCHD-87's minimum II raises pipeline pragmas, SCHD-4's port shortfall interleaves the array SCHD-39 names; relax-II rescued n1024_no_StagePipeline (Catapult PASS at 394572 cycles) and the block rule passed n1024_UF1 (12032 cycles), the first stream-structured FFT with no hand edits; 20 tests pass, nothing committed.
Later the same day: control 5 (blocks + dual-port + FIFO, 2400 s, no agent) finished 9/16 (from 2/16): the block rule cleared every channel failure, leaving 5 memory-port shortfalls and 2 SCHD-20. The full pipeline with the agent, `--synth --degrade 2 --synth-timeout 2400`, ran on the 24 imported designs: 20/24 pass the checks (3 fence violations, 1 genuine `exp` residue) and 15/24 synthesize in Catapult; the failures name new classes, `%`/`/` with no library component (CRAAS-6, ap_arithmetic and uram_ecc), `assert` (CIN-16, accs_w_asserts, fixed by `-DNDEBUG` in `run.tcl`), pointer casts (CIN-71, pointer_casting and axi_master, an architecture class). On the FFT 16 the same pipeline has, with 3 designs still in Catapult, 10/13 through the checks (the fence stopped the agent deleting pipeline pragmas, an include, and one 26-line type rewrite) and 5 Catapult PASS including the degrade loop's relax-II rescue of n1024_no_StagePipeline inside the run; n256_UF4/UF8 failed on `PIPELINE` plus complete `UNROLL` on one loop, which Catapult refuses, now a pre-pass rule. The port step was revised from what the run used: a 2-D array accessed row-parallel gets one bank per row (`BLOCK_SIZE` = inner size) and a repeat round compounds the split; validated on control 5's n1024_UF2, Catapult PASS at 11008 cycles. Scratch drivers retired to `hpfft_synth/retired/`.
Didn't: The FFT 16 through the full pipeline ended at 12/16 past the checks (4 fence violations) and 5/16 Catapult PASS (n1024_UF1, n1024_original_C_style, n256_UF2, n256_original_C_style, and n1024_no_StagePipeline by relax-II), below control 5's 9/16 because the run predates two rules it needed: 4 designs (n1024_UF4/UF8, n256_UF4/UF8) died on the pipeline-plus-complete-unroll pair now dropped by the pre-pass, and n1024_UF2 on the old interleave step, with n256_UF32 (ports, then II) and n1024_UF32 (40-min timeout) the genuine leftovers; a rerun with tonight's rules is the next measurement.

## 2026-09-30 (Wednesday)
Worked: Created `docs/WEEKLY_FINDINGS.md` (one funnel table per design set and week: source repo, per-stage passed/total, why each stage lost what it lost) with the imported vitis_examples/pp4fpgas set (24 imported of 28, 23 Vitis, 24 compile and match, 20 checks, 15 Catapult) and reran the FFT 16 through the full pipeline three times as the first hour of each rerun exposed a gap: macro pragma values (`UF`) are now resolved from their `#define` (Catapult does not macro-expand pragmas, so the agent had been deleting the whole pragma block), residue entries carry their text and are re-pointed at the output file after insertions (the fence was licensing the wrong lines), a rewritten single-bit `.range(i, i)` is no longer residue (a phantom residue on a blank line sent the agent into a 30-minute read loop), a "cannot pipeline a fully unrolled loop" verdict now names the loop and its pipeline pragma is removed by a recovery step, and bare loop-label deletions are fence-free; 20 tests pass, nothing committed.
Didn't: The final FFT run (r8) is 13/16 past the checks and 7/16 Catapult PASS, 5 direct plus the per-row bank split rescuing n1024_UF2 and relax-II rescuing n256_no_StagePipeline inside the pipeline; the remaining 6 Catapult failures are 2400 s timeouts on the highest unroll factors (n1024_UF16/UF32, n256_UF16/UF32, and n1024_UF4/UF8 after their pipeline pragma was removed). Control 5's 9/16 is not comparable: its `hls_unroll UF` was rejected as an invalid pragma (CIN-93) and ignored, so those variants synthesized un-unrolled; 7/16 is the honest number with every pragma applied.

## 2026-10-07 (Wednesday)
Worked: Ran the two things the week closed on. (1) The six FFT timeouts with a 90-minute budget: the four heavy variants (n1024_UF16/UF32, n256_UF16/UF32) now reach a real verdict inside 90 minutes, the same pipeline-on-a-fully-unrolled-loop error, and their unpipeline recovery rounds are running. (2) The repo census: `run_repo.py` over the 25 `run_base` repos with `--attempts 2 --synth --degrade 2 --synth-timeout 2400`, one repo after another (driver retries a repo once on an upstream model error). Three repos in: fpgaconvnet-hls extracts nothing; S2CBench 22 designs, 7 Catapult on the first pass; balor 40 designs, 21 Catapult. Each census repo produced rules the same day: `set_top <folder name>` written by extraction for a differently named function (15 of 22 S2CBench Vitis failures) is repaired from the testbench's call or a name prefix (`translate.repair_top`, both drivers); unsized `T x[]` top parameters get the size the testbench passes (CIN-84, 9 of 22); `abs(` -> `cat_abs(` shim (CIN-16); `sqrt` joins the trig shim; `ac_ieee_floatNN v = <literal>` becomes direct initialization (CRD-415); a `#define`'d `float`/`double` is now rewritten like any type (13 of 40 balor designs kept native double through a macro, CIN-290). Also: the synthesis cache key carries the budget, the gate driver gained `--synth-timeout/--degrade/--only`, `run_repo.py` gained the synthesis flags and now honours `--attempts`; `docs/WEEKLY_FINDINGS.md` has the census table. Later repos added: the fence now licenses every pre-pass line the container compiler rejects (Spector-HLS: the dialect rewrite itself produced illegal code and the agent was blocked from fixing it), float literal tables stay native whether const or not, a second test program with its own `main` is not copied, `#pragma SDS` lines are dropped, typedef'd float types get the literal rule, unsized parameters are also sized from `malloc`/`new` with sizes resolved through local `int` assignments (blaze: all 8 designs). 23 tests pass, nothing committed.
Didn't: The S2CBench rerun with the new rules and the rest of the census (22 repos) are still running; balor's extracted testbenches all fail to link against their kernels (oracle 0/40), an extraction defect outside this pipeline; cholesky still fails the checks on an agent-written support header.

## 2026-10-08 (Thursday)
Worked: Committed the pre-Bambu tree as c985a8e (container-backed synthesis, dual-port default, recovery rounds, imported set, census findings; 23 tests). Added Bambu (PandA) 2024.10 as a target: `tools.py` resolver over the extracted AppImage, `targets/bambu.py` (driver `run_bambu.sh`, log parser, failure classes, INFER-to-MINIMAL recovery step), per-target `PRAGMA_FORMS`/`DIALECT_TYPES` in `rewrite.py` (Bambu keeps native float, drops PIPELINE, label above the pragma, a top returning an ac type by value becomes void + `ret_out`), 10 ns clock and `-I.`; validated end to end on the MAC. Imported set 15 -> 21 of 24 after the four rules; FFT set 0 -> 1 of 16 (7 clang-plugin crashes on `llvm.bitreverse`, 5 aggregate-channel ports, 1 segfault; tool walls). Census first pass complete: 181 designs over 25 repos, oracle 95, Vitis 100, compile+match 156, checks 102, Catapult 38 + 4 recovery = 42; report republished.
Didn't: The census second pass over the 12 repos that predate their rules is prepared and deliberately not launched; Bambu's aggregate-channel and bitreverse limits have no rule; the Bambu tree (7 files) is uncommitted.

## 2026-10-09 (Friday)
Worked: Instrumented the repo driver (`hlsfactory_agent/stats.py`: per-stage timers, 30 s host sampler, retry accounting; `exp/run_translate/stats_report.py` -> `docs/RUN_STATISTICS.md`) and started the census second pass over all 25 repos with 3 agent attempts, first-pass extractions reused; 15 repos recorded by 17:04 (140 designs, 60 Catapult passes so far; balor 21 -> 36 of 40, Spector 0 -> 4, blaze 0 -> 3, SERI 0 -> 5 past the checks but all on CRD-2388 constexpr-with-statements). Retry curve over 125 designs: 22% at attempt 1, attempt 2 rescues 44% of the rest, attempt 3 another 22%; 3 designs thrash identically. Wrote the Dynamatic assessment (`docs/plans/2026-10-09-dynamatic-target.md`, nothing implemented).
Didn't: The pass stopped at 19:50 with OpenRouter credits exhausted (402 from 18:15 on); DP-HLS, CLINK, ScaleHLS-HIDA, ThunderGP and the partial ProgSG ran with a dead agent and were discarded, so 10 repos remain plus the S2CBench jpeg pair whose containers vanished at 06:28; resume with `census2.sh repos.txt` once credits are added. Two code fixes on the way: the sampler's stop event (crashed the first S2CBench run) and a corrupt rewrite_log.json in the README step (balor). Nothing committed.

## 2026-10-13 (Tuesday)
Worked: Implemented fixes 1-7 from `docs/plans/2026-10-10-failure-fixability.md` and validated each on recorded census2 outputs, without the agent:
- C++14 in `run.tcl` clears SERI's CRD-2388.
- Fence repair (mechanical restore, line-granular, kept only if no check gets worse) passes 5 of the 38 fenced failures on replay.
- The recovery step relaxes the II when a split array still collides, and adds the missing `resource_directive` proc. histogram, sobel_subdimx and piMonteCarlo now synthesize.
- Pointer and commented-size ports are sized from the testbench, which clears CIN-84 on all 5 designs (MurmurHash3 PASS).
- `ac_float_exp.h` (CORDIC exp/log/pow) plus a native-float check in the DUT.
- `hls_math.h` mapping, struct-member channels, copied Vitis library headers, required includes inserted after each attempt.
- `normalize_vitis_script` (fpgaconvnet accum/conv/fork now pass Vitis) and a 2400 s source budget.
- Testbench-only headers are exempt from the fence and the DUT rules.
- 27 tests pass, nothing committed.

Didn't:
- No end-to-end rerun: OpenRouter credits are still exhausted, so the prompt clause and fence repair inside the loop are untested with the agent.
- The 4 "float-op" losses turned out to be native float the agent reintroduced (CIN-290), not exp/log; 2 of them (`2.0 * PI / len` shapes) are still uncaught.
- SERI now stops at CIN-71 pointer casts.
- fpgaconvnet's fence failures are an extraction defect (no `testbench.cpp`, and the kernel includes its testbench header).

## 2026-10-14 (Wednesday)
Worked:
- `cat_bytes.h` shim and pre-pass rule for CIN-71 (SERI's packed_array): all 5 SERI designs pass their testbench without pointer casts.
- k_rr_a with 5 recovery rounds: II 7, then a 6-way split of `int4d_dmbn`; it schedules but times out at 1200 s.
- Dataflow regions behind macros, with stages in other headers, now get `hls_design block`. k_buffer_permutation moves from HIER-11 to ASM-59/62, a loop around block calls that the agent must restructure.
- OpenRouter credits are back ($250).
- 28 tests pass, nothing committed.

Didn't:
- k_rr_a is not rerun with a longer timeout.
- The census second pass has not resumed yet.


Later:
- Smoke test of 5 designs on deepseek-v4.1-flash, registered with Pi through `models.json`: all 5 pass checks, pool and histogram synthesize. Cost $0.99.
- Smoke fixes: the fence restores deleted folders, chmod after each agent run, channel aliases become static, `#else` members stay non-static, and a model guard catches Pi's silent fallback.
- The pre-pass wraps double literals in float-typed ternaries (`: fp_t(0.0)`, k_rr_a CRD-42). The check flags `float(...)` casts (cnn CIN-290).
- census3 started on v4.1-flash over 25 repos.
- The 9 fpgaconvnet `*_layer` designs failed Catapult with CRD-1066 in hlslib `Flatten.h`. Helper types sit in an anonymous namespace, so the class using them differs between the two translation units. The pre-pass now names such namespaces (`inline namespace anon_<file>`) when they hold only types, templates and inline code. relu_layer then synthesizes (latency 2).

## 2026-10-23 (Friday)

- The NFS home went stale on 10-15 23:09 and stayed down a week: `uv` lives there, so census3's last 7 repos failed in 2 s each. Resumed with the venv's own python (local disk) and a retry on exit 126/127; 183 of 242 designs were already done. A `uv run` from the tmux shell then removed and recreated the venv under the running census: it survived, but never again (memory updated).
- Census3 analysis (183 designs): 172 pass checks, 89 synthesize. Fence failures are the main retry cause (98 designs on attempt 1); 122 whole-restore repairs were rejected 103 times. The rejected single-hunk cases were our own pre-pass gaps: `<ap_axi_sdata.h>` with no shim (42 designs; the licensing regex missed clang's `fatal error`), `<gmp.h>`, DP-HLS relative includes to flattened files, and a sqrt shim that overflowed (NaN in backprop's testbench).
- Changes: `ap_axi_sdata.h` shim; sqrt through ac_math's float overload (backprop testbench passes); flattened-include resolution; host-only includes dropped; `fatal error` licensed; fence repair restores per file then per hunk and licenses what cannot be restored; the agent container no longer dies after `sleep 2h` (resnet18, 7353 s); Vitis budget 900 s (saves ~6 h a census); SCHD-39 array name from scoped messages (DP-HLS rounds targeted the class `Align`); the `BLOCK_SIZE` recovery step dropped (0 of 6).
- Experiments: a 10 ns clock does not clear DP-HLS's SCHD-20 (a loop recurrence in cycles, not a path delay), so no clock-relax step. FIFO depth against Catapult's `cap>=0` assertion and the corrected DP-HLS recovery chain are running in tmux `hlsfactory`.
- 30 tests pass; a fence rerun of 8 census3 designs on the new code is queued.

## 2026-10-24 (Saturday)

- Census4 finished overnight: all 242 designs, 25 repos, three lanes of 11/11/10 designs in parallel (32 containers, load ~26, 68 GB), 7.6 h wall from 13:44 to 21:22 (census3 at 3 in flight took 27 h for 183). No license-checkout failures at 32 Catapult and Vitis seats. Cost $14.58.
- Results: 236 pass checks (98%), 122 synthesize in Catapult (50%; 98 direct, 24 after recovery). On the 192 designs both passes ran, census4 vs census3: checks 187 vs 181, Catapult 99 vs 89, first-attempt passes 127 vs 87, cost $12.27 vs $15.34. On the 140 designs census2 also ran: Catapult 91 vs 60.
- Fence repair: 137 repairs, 76 of them turned the attempt into a pass; 2678 fenced hunks, 623 restored, 300 licensed, 843 check rounds. Retries fell from 96 to 80 designs; the remaining retries are mostly leftover Vitis dialect, not the fence.
- Catapult failures left: SCHD-20 25 (DP-HLS loop recurrences), timeouts 21, CIN-84 12 (arrays inside `ac_std_float`), ASSERT-1 8 (Catapult crash), CIN-15 5, SCHD-4 5. Recovery: relax_ii 16/96, relax_ii_for 5/5, interleave 3/48.
- census3 (183 designs) and the smoke runs are archived under `/export/hdd/scratch/tshukla31/hlsfactory-census-archive/`. `RUN_STATISTICS.md`, the dashboard and WEEKLY_FINDINGS now describe census4 only.

## 2026-10-25 (Sunday)

- Dynamatic is the fourth target, as an initial exploration of translating into a smaller language (plain C, one file, `main()` with `CALL_KERNEL`). Image `hlsfactory/dynamatic:latest` built from upstream `main` in 15 minutes; `fir` from the integration tests compiles, writes VHDL and matches in GHDL co-simulation in 17 s.
- Harness: `TargetSpec.language="c"` (clang C17 syntax check, clang++ testbench build, no `testbench.cpp`), `fence=False`, `ToolInstallation.image` so `run_synth` can run in a tool's own image, `targets/dynamatic.py`, pre-pass entries for C types and clang loop pragmas, prompt wording for the C target. 31 tests pass.
- First run, 16 designs for $0.20: all 15 translatable ones pass the checks on attempt 1; 10 synthesize and match in co-simulation (all 8 ProgSG kernels, ave8, fir). The same 8 ProgSG kernels mostly timed out in Vitis and none passed Catapult directly in census4.
- Fixed from the run: unsized array parameters crash the translator (pre-pass sizes them, the check forbids them); the classifier read an INFO line (`Placed simple buffers`) as a failure class (fatal lines only now); timeouts keep the tool log. Found, not fixed: int<->float units are 32-bit only (idct), a second `CALL_KERNEL` breaks the verifier (lstm_n), ScaleHLS gesummv's GHDL co-simulation exceeds 1200 s.
- Design names collide across repos in one runs dir: the ScaleHLS pair was rerun in `runs/dyn1_scalehls`. Nothing committed.

Evening: image rebuilt with CBC (`--enable-cbc`), driver on `fpga20` MILP buffering, recovery falls back to
`on-merges`. First fpga20 run failed every design: the profiler reads `main()`'s stdout as its input vectors, so
any `printf` breaks `compile`. Pre-pass redirects prints to stderr, check forbids stdout, rule in the prompt.
`TargetSpec.extra_checks` added; Dynamatic's requires one `CALL_KERNEL` (lstm_n now fails the check, not the
synthesis). Rerun on the same translations (`runs/dyn2`, no agent calls): all 10 still pass co-sim, 3 to 5x
fewer cycles on the independent-iteration kernels (stencil2d 421980 -> 78503, fir 84499 -> 17901), bicg and
jacobi-1d unchanged (loop-carried dependence). adpcm's mismatch is an out-of-bounds load the profiler caught.
Synthesis is 1 to 8 minutes per design now (seconds before). 31 tests pass; nothing committed.

## 2026-10-28 (Tuesday)

Extraction repair so the original testbenches run (step 1 of the plan). Of census4's 144 oracle losses, 52 were
link failures (the oracle compiled every source while the testbench already included the kernel, or a second
`main`), 52 missing headers (escaped `../../include` paths, headers never copied, TAPA, `ap_cint.h`), the rest
data or runtime. New `hlsfactory_agent/extraction_repair.py`: `oracle_sources` takes the `synth.tcl` source set
and `-cflags`, drops a source another unit includes and extra `main`s; `repair_includes` points escaped includes
at the local copy or recovers the file from a repository clone; `repair_data_files` likewise for data files.
`run_oracle_check` builds that set, falls back to one translation unit on duplicate symbols, takes `dir_scratch`
and a timeout; `ap_cint.h` stand-in; `run_repo.py --oracle-only --repair-extraction --repo-clone --oracle-timeout
--reoracle`. Rerun on copies of the census4 extractions (`runs/oracle5/<repo>`, 900 s budget, no agent):
oracle 98 -> 170 of 242 (balor 0 -> 40, DP-HLS 0 -> 16, ThunderGP 1 -> 9, ScaleHLS 11 -> 14, CLINK 0 -> 2,
pasta 0 -> 2). Two SERI "passes" were hollow (a stub testbench that never called the kernel; now the kernel
compiles and clang rejects an implicit `ap_uint` conversion). Left: AutoNTT (TAPA, 10), NN2FPGA (agent-written
`test_config.hpp` against a generated matrix, 14), fpgaconvnet (goldens made up, 21), S2CBench (agent-written
testbenches, 8), DP-HLS 9 (clang strictness on array references, `N_BLOCKS`, 2 crashes). Mishap: cloning the
25 repos into the scratchpad filled the shared 70 GB root volume; clones now live under /export/hdd (memory note).
34 tests pass; nothing committed.

## 2026-11-01 (Sunday)
Worked: Vitis rerun at 2400 s on the repaired oracle5 designs (`--oracle-only --resume --synth source --vitis-timeout 2400`, oracle.json reused; 2mm smoke 40 s), and five harness fixes: per-repository run folders (fft/viterbi collisions), a fixed seed for std::random_device/srand(time) in the oracle and agent copies (14 DP-HLS testbenches), string literals skipped by the pre-pass plus a `testbench_strings_kept` static check (knn_fixed_manhattan's "ap_fixed<32, 4>" message, md's `PASS\\n`), ap_int `Bitsize mismatch` runtime warnings dropped from the output comparison (uart), and Catapult `run.tcl` adding sources by path (SERI's `device/k.cpp` was added as `./k.cpp`).
Didn't: The "lenient compiler" cause was wrong: g++ -fpermissive rejects DP-HLS align.cpp:207 (short passed where short[4] is expected, a kernel/config mismatch) and SERI k_rr_a (packed_array -> ap_uint<512> conversion missing from the extracted headers) just like clang, so those six are design or extraction problems, not harness ones.

## 2026-11-02 (Monday)
Worked: Vitis at 2400 s finished on all 242 repaired designs: 151 synthesize (was 101), 118 of the 170 testbench-passers (was 101); ProgSG is the holdout (18 of 23 still time out, 3 pragma conflicts). Catapult-side fixes from the census4 failure list: `log2(constant)` folded in the pre-pass (Spector matrix_mul), `calloc`/local-VLA/`constexpr` sizes for pointer ports (PQC mldsa/mlkem, elementwise, matmul), a dataflow stage under a run-time loop or `if` stays inline (SERI ASM-59), and three recovery steps: `-SCHED_USE_MULTICYCLE true` on SIF-4 (blaze dividers), unroll caps after a timeout (`run_synth` now writes `synth_result.json`), and a one-time clock doubling when the minimum II passes 8 or SCHD-26 gives no number. 41 tests pass. `runs/cat5/<repo>/` set up with the oracle5 extraction and synth cache symlinked; a 3-design agent smoke (2mm, uart, knn_fixed_manhattan) is running before the 170-design rerun.
Didn't: The census4 failure list the dashboard showed was partly stale: gesummv, mvt and atax had already passed in a recovery round; the rerun's numbers replace it. SERI's `array_proxy * array_proxy` (CRD-349) and twiddles8's native-double expression (CIN-290) have no mechanical fix yet.

Later (minimal runs only, one big rerun at the end): Round 2–5 on the Catapult failure list. Worked: ThunderGP ×8 now pass Vitis (+8 at step 2); knn_fixed_manhattan passes end to end once `#define` continuations/comments and parenthesised local chains size its ports and `/` is integer division; normals_float, correlation and matrix_mul_float recovered (`unroll_cap:full`, `unpipeline:all` after FAILED *or* TIMEOUT in run.py/run_repo.py, `unroll_cap:partial`); blaze ×2, dct_int earlier. Oracle now fails on a bare `FAIL` line (Spector matrix_mul_int's own testbench prints FAIL and exits 0), and the testbench timeout is one constant (120 s) for oracle, container check and prompt. Dataflow: a stage may own a region port (ECASLab load/store stages become blocks), a region called under `if` keeps no blocks (PQC ASM-59), a stage called n times inlines into n wrapper blocks (HIER-43; a wrapper calling a block still instantiates it twice, found on elementwise). 51 tests. Catapult so far +6 (blaze 2, dct_int, normals_float, knn, correlation, matrix_mul_float = 7 with today's); matrix_mul_int drops at step 1.
Didn't: mldsa/mlkem flat spend all 2400 s in Catapult's front-end compile at 7 GB (design size, not harness). symm/seidel_2d/syr2k/backprop time out with pipelines removed; jacobi-1d/jacobi_2d exhaust 4 recovery rounds before reaching unpipeline (use `--degrade 5` in the final rerun). SERI HIER-11/CRD-304/CRD-349, ECASLab matmul run-time VLAs, twiddles8 CIN-290 and two Catapult crashes stay design-specific. elementwise with per-call wrappers then hit MEM-71 (scalar `size` read by every block); a recovery step maps the named resource to DirectInput and it passes (`direct_input:size`, Catapult +8 today).
Researched Altera as a fourth target: the C++ `i++` HLS Compiler is discontinued (PDN2404); its successor HLS IP Gen (beta 2026.1, `ahls`) is the SYCL oneAPI-FPGA flow, so an Altera target is a C++-to-SYCL rewrite, not a pragma map. Nothing Altera is installed on chao-srv1.

## 2026-11-04 (Wednesday)
Worked: Altera HLS IP Gen 2026.1 beta is already on chao-srv1 at `/tools/software/altera/hls/2026.1_beta` (Apptainer image + bundled apptainer, launcher `bin/ahls-sh bash script.sh`; its `$@` is unquoted so pass a script file; `/export` needs `APPTAINER_BINDPATH`). The main HLSFactory repo has `flow_altera.py` driving the same install (csim/synth/cosim, NDJSON report parser) to reuse. Hand SYCL port of uart: emulation compiles in 22 s and the original testbench prints SUCCESS; the Agilex7 early-link report passes in 13 s (1633 ALUTs, 4509 FFs, 19 RAMs, loop II 1) once the functor carries `[[intel::kernel_args_restrict]]`, without it the two pointer ports alias and the requested II is a hard compile error, not a warning as in Vitis. Report lives in `<out>.prj/reports/resources/json/*.ndjson` (`summary.ndjson` estimatedResources, `loops.ndjson` II).
Later: `altera` target (`targets/altera.py`, resolver `altera_installation`, `--target altera`): the install is bind-mounted into the hlsfactory-agent image (no Apptainer), `TargetSpec.check_commands` lets the checks and the agent's Step 6 compile with `ahls` in emulation mode, the pre-pass maps headers/types to the SYCL ac_types and `PIPELINE`/`UNROLL` to `[[intel::initiation_interval(n)]]`/`#pragma unroll n`, the agent keeps the top (`SYCL_EXTERNAL`, pointer ports) and adds a `<Top>Kernel` functor plus `hls_alloc`/`HLS_RUN` in the testbench (shim `altera_include/hls_sycl_tb.hpp`, written next to the design); PASS = early-link report with resources; recovery `drop_ii`. 52 tests. Pilot on 20 designs (S2CBench 10, balor 10): 20/20 translation checks on the first agent attempt (about 2 min, 1 cent each), 18/20 reports first time; the two misses were harness gaps, fixed: the hardware flow rejects `2mm.cpp` (name must start with a letter: the driver compiles a prefixed copy) and vga's agent included the shim through `../altera_include/` (now shipped with the design and that path forbidden). vga and 2mm pass on rerun: 20/20 reports.
Didn't: the pilot sets carry almost no pipeline pragmas (balor has only TRIPCOUNT), so `initiation_interval` and the `drop_ii` recovery are untested on real designs; several balor loops schedule at II 89-177 (bbgemm, bfs, fft) where Vitis has the same dependences. Streams/pipes and DATAFLOW untested. Commit d53edef still needs `git push` from an interactive terminal (VS Code askpass socket is stale).

## 2026-11-05 (Thursday)
Worked: third Altera pilot on 10 pragma-heavy designs (Spector fir/histogram/dct_int/sobel_subdimx/matrix_mul_int/spmv_int, blaze loopBack, CHIP-KNN knn_fixed_manhattan, ScaleHLS 2mm, fpgaconvnet relu with streams and DATAFLOW): 9/10 translation checks on the first agent attempt (knn on the second, after the testbench-literal check), relu's pipes translated correctly, and 10/10 early-link reports after three harness fixes found by the run. `drop_ii` missed two wordings of the same error ("user specified pragma ii directive", sobel) and edited the driver's `src_2mm.cpp` copy that the driver re-creates from `2mm.cpp` on every run (ScaleHLS 2mm; two identical recovery rounds); both fixed, and both designs plus relu pass through `drop_ii`. The DUT-only rules (no std containers/printf) applied to every file outside the testbench closure, so fpgaconvnet's shipped `hlslib` OpenCL host headers failed relu's checks: `translate.dut_files` now scopes them to the kernel's include closure and `TargetSpec.dut_scope` narrows that to device-code files for Altera (SYCL is a whole-program compile; host-only helpers in the closure are legal). 53 tests. Loop IIs: matrix_mul_int 379, histogram 31 (same dependences as Vitis); 2mm II 11 after the drop.
Didn't: Catapult on the same 10 is 4 pass (fir, spmv_int, loopBack, knn) / 6 fail or timeout, so on pragma-heavy designs Altera is ahead; corpus-wide numbers still need the final rerun. Nothing committed (the 10 Altera files from yesterday plus today's three fixes; user commits).
Later: Altera on the Catapult failure list (62 designs, `runs/alt1/run_fail1.sh`, in flight): first 21 all pass the checks, 15 pass the gate (incl. designs Vitis itself times out on); misses are three unroll timeouts (ProgSG gemm-ncubed, nw, stencil_stencil2d), ECASLab matmul over the device, and an optimizer crash (LoopFuseHLD) on ScaleHLS jacobi_2d. Correction: I had described the Altera gate as "report only, below Catapult's bar"; the early-link step does emit the RTL IP (backprop 1535 .sv files, uart 146) and HLSFactory's own `flow_altera.py` synth stage is the same command and requires that RTL, so the two gates stop at the same point (HLS compiler to RTL, no vendor logic synthesis). The success marker now requires `design.prj/*.sv`; all 48 PASS records so far have it. mobilenet/resnet18/zfnet ran their oracle at the 120 s default and need `--oracle-timeout 900 --reoracle` after the run.

Later (2): the failure-list run finished (62 designs, 15 repos, 13:03–18:51). Outcome: 21 PASS (balor 3, Spector normals_int,
CHIP-KNN knn_float_singlepe, hpcc dgemm, fpgaconvnet accum, ProgSG 8 of 11, ScaleHLS seidel_2d/symm/syr2k/zfnet, ThunderGP
ar/casir); 3 TIMEOUT (ProgSG gemm-ncubed, nw, stencil_stencil2d: fully unrolled loops, 1200 s); 2 FAILED (ECASLab matmul exceeds
the device, ScaleHLS jacobi_2d optimizer crash); 1 checks miss (ThunderGP casair, no functor after 1801 s); 2 oracle timeouts
(ScaleHLS mobilenet, resnet18 at the 120 s default); 14 untranslatable (DP-HLS, hls::vector); and 19 with no real attempt:
from ThunderGP cc (22:56Z) onward every agent session died on OpenRouter 402 (account credits $80.00 used of $80.00; the key's
own $250 cap is not the limit). The 19: ThunderGP cc/pr/spmv/sssp/wcc, CLINK 2, SERI 6, pasta lu_decompose, PQC mldsa/mlkem,
SyncNN 3. `runs/alt1/run_fail1b.sh` re-runs them (moves the dead run dirs to `.402-<name>`) and re-oracles mobilenet/resnet18
with `--oracle-timeout 900`; it needs credits added first. Altera totals so far (pilots + fail1, de-duplicated): 59 real
attempts (92 minus the 19 and the 14), 55 oracle passers, 54 pass checks, 49 synthesize.

## 2026-11-12
Worked: Drafted the final-run plan as a page (https://claude.ai/artifact/XxSnqhesNT61wZKkHSknqD, revision 4): 242 designs /
22 repos, 170 oracle passers translated per target, 129 (oracle and Vitis) as the denominator; chao-srv1 capped at 42 of 64
threads; phases oracle -> Vitis -> one lane per target (Catapult 10 jobs, Altera 8, Bambu 6, Dynamatic 6);
about 16 h wall, 60 to 90 USD of model calls. Decided with the user: "synthesizes" stays the headline; initiation interval is a
second, non-gating "performance kept" column referenced to what Vitis achieved (proposed tolerance 2x), plus a per-target
ledger of pipeline requests (kept / relaxed / dropped by rule / dropped by recovery).
Also decided: stage 3 is worded "the translated design is compared against the same testbench" and now requires the
translated run to print the same output as the original, line for line (today `output_match` is recorded but
`passed` is static checks and exit code only; 7 of 153 earlier passes differ, mostly a type name or a Vitis header
warning). XLS is out of the paper (xlscc is not installed here and never synthesized): the tools are Vitis, Catapult,
Altera, Dynamatic, Bambu.
Didn't: Nothing launched. Only Catapult and Altera can be scored on achieved
interval; Vitis and Catapult parsers read top-level figures only, Altera only its largest loop II.
Next (before launch): credit/licence guard that stops a lane instead of recording a failed translation; Vitis per-loop
interval parse and the request ledger; Catapult seat count; Bambu 20-design pilot; identical-output gate with a normalisation step; credits (fund 150 USD);
re-run the 19 designs lost to the 402 (`runs/alt1/run_fail1b.sh`).
Bambu upstream check (same day): we run 2024.10 (extracted AppImage under scratch `tools/bambu-2024.10`). Upstream tagged
2026.11 on 2026-11-04 (AppImage at release.bambuhls.eu, 509 MB, uploaded 2026-11-11); it folds in internal releases 2024.11,
2025.07, 2026.01, 2026.06. Read from the source at both tags: loop `PIPELINE` is still rejected ("Loop pipelining pragma
not supported"), function pipelining gains styles stp/flp; `ac_channel` gains aggregate (struct) and non-blocking payloads
(our aggregate-channel failure class); `#pragma HLS array_partition` and `bus` handlers are new; LLVM 18/19 front end;
default libm uClibc -> Newlib; `--output-directory`; C-based fast simulation. The `llvm.bitreverse` lowering looks the same
in both (8/16/32/64 only), so those 7 FFT crashes are probably not fixed. Not installed, not run.
Correction to the Bambu check (loop pipelining): the pragma is rejected in both tags, but 2026.11 pipelines loops by
itself. `parametric_list_based.cpp` at 2026.11 marks every loop with `isPipelinable()` (innermost, one basic block) and
schedules it at a tool-chosen II (max of resource and recurrence bounds) unless that is no better than the plain
schedule; hidden parameter `LP-BB-list` only restricts it to named basic blocks; off under `--discrepancy`. 2024.10 has
no such path (only function pipelining, `--pipelining=<func>[=II]` or a function-scope pragma, loop-free functions).
Read from source only; whether it fires on our designs needs the pilot. Source copies at scratch `bambu_upstream_peek/`.
Bambu 2026.11 set up (same day, at the user's request): AppImage downloaded to scratch `tools/bambu_dl_2026.11/`, extracted
to `tools/bambu-2026.11`; `DEFAULT_BAMBU_APPDIR` now points there, 2024.10 kept beside it (`BAMBU_APPDIR` selects). It
bundles clang 13 and 16, so the driver flags are unchanged. Smoke test, synthesis only, on copies of 12 earlier
translations (`runs/bambu26_smoke`, log `bambu26_smoke.log`): the 8 that passed on 2024.10 pass again, the 4 that failed
fail again. Automatic loop pipelining is real: MAC logs `II=1 solution found for loop (BB2)`, area 1421 -> 439, DSP 8 -> 1;
stream design 737 -> 99. Unchanged failures: `llvm.bitreverse` plugin error (n1024_UF1), `ac_channel<hls::vector<...>>`
payload with no functional unit (n256_UF1, streaming_vadd). Two messages are reworded in 2026.11 (`USE PATTERN unexpected`,
`could not be mapped to any functional unit`); both added to `FAILURE_CLASSES`, and the INFER-to-MINIMAL recovery step
keys on either wording (axi_master rescued again, area 2891). 53 tests pass.
Didn't: the full 40-design comparison (24 imported + 16 FFT) is not run; the `II=` log lines are not parsed (soft-float
library loops print them too, so the parse must be per function). Next: that comparison, then the II parse for Bambu.
Extraction question (same day): of the 72 designs outside the 170, 36 fail to compile, 23 fail when run, 13 time out
(`runs/oracle5/*/translate-*/oracle.json`). By repo: fpgaconvnet 21 (6 a missing data file, 6 wrong values), NN2FPGA 14
(config/initializer errors), AutoNTT 10 (`tapa.h`), DP-HLS 9, S2CBench 8, hls-fpga-accelerators 3, SERI 2, pasta 2
(third-party headers), ScaleHLS 2, gemm_hls 1 (testbench wants arguments). Repo commit hashes are not recorded by the
pipeline; the clones are at scratch `census_repo_clones`. Advice given: consolidate into one manifest and do one repair
pass on the 72 only, then freeze; no from-scratch re-extraction. Awaiting the user's decision.

## 2026-11-19
Worked: Laid out the order of work before the final run, at the user's request. No code or runs today.
Order: (1) user commits the Altera and Bambu 2026.11 work; (2) consolidate the 242 designs into one manifest (repo,
commit, design, top, files, checksums, duplicate flags) and one benchmark folder; (3) repair pass on the 72 designs that
fail their original testbench, scripted first, agent only where needed, then freeze; (4) pre-launch code: credit/licence
guard, identical-output gate with normalisation, Vitis per-loop interval parse and request ledger, Bambu `II=` parse,
combined queue per target; (5) Bambu 40-design old-vs-new comparison (synthesis only); (6) credits, then Bambu and
Dynamatic 20-design pilots on the frozen set; (7) final run, then the 40-design repeats.
Didn't: nothing started; steps 3 (agent part), 6 and 7 wait on OpenRouter credits (account at its 80 USD total).

## 2026-11-26
Worked: Checked the repos from Justin's paper-filter run (`origin/paper-filtering`, `exp/paper_filter/runs/31-papers`,
read only; 8 handed off, 3 for review) against "real designs with a testbench". Shallow clones at scratch
`paperfilter_repo_clones/`, static scan `scratchpad/scan_repos.py`. Verdicts: UT-LCA/ML4Accel-Dataset is an aggregate
(vitis_examples 28 = our imported set, machsuite 18, polybench 9, rosetta 6, flowgnn 5, gnnbuilder 4, hanqiu 6, edgemoe 1,
chstone 2); new for us are the GNN sets and Rosetta, about 16 with a testbench in the tool script. breagen/MachSuite: 19
kernels with harness and check data, no pragmas, almost all already present through balor and ProgSG.
jianyicheng/HLS-benchmarks: 29 small plain-C kernels, one file with a pragma. MasLiang/AutoClock: 17 variants of about 3
multi-clock designs, OpenCL host. zhaijiaqi/AccelES: one accelerator, OpenCL host. Rejected: jiahaogai/LLM-for-HLS
(43k model-generated files), Lucaz97/Agentic-HLS (272 model outputs of 12 base designs, Catapult dialect; related work),
EPFL-LAP/dynamatic (tool), UCLA-DM/HLSyn (no sources at HEAD, covered by ProgSG), CollectiveHLS, FUSE.
Didn't: no extraction or testbench run on any of them; OpenRouter is still at 80.18 of 80 USD. `/export/hdd` is at 98%,
83 GB free (226 GB on 11-12). The Altera and Bambu work is still uncommitted.
Later (same day): final-run plan page republished as version 5 (candidate repositories table, Bambu 2026.11, consolidation
and repair rows, disk and credit numbers). Justin's paper-filter tool cannot run from the spreadsheet alone: it reads PDFs
(the sheet only adds metadata), needs OpenRouter credits (still zero) and a GITHUB_TOKEN (not in our `.env`). The sheet is on
his branch (`hls_source_indexing/hls_papers_merged.xlsx`, 2517 papers, 844 from 2019 on). Stand-in with no PDFs, credits or
token: GitHub repository search for the exact title in README or description, plus a distinctive system name as a repo
name. On Justin's 31 papers it finds 6 of the 12 author repositories his agent found (misses AutoClock, Agentic-HLS,
LLM-for-HLS, FUSE, HERQULES, elastic-sycl-hls) and returns paper-list repositories as false hits. Launched on the 844
papers from 2019 on, one request per 10 s, detached: scratch `paper_title_search/` (`hits.jsonl`, `search.log`, sentinel
`SEARCH_DONE`), about 3 h.
Next: filter the hits (drop paper lists and the 26 seed repositories), clone and scan the rest for designs with a testbench.
Title search finished (same day): 844 papers, 0 request errors, 314 with a title hit. `filter_hits.py` left 433 candidate
repositories (330 paper-list hits, 26 seeds, 356 loose name hits dropped). `tree_scan.py` took a blobless shallow clone of
each and checked out only C/C++ and TCL files (2.8 GB in total): 197 have no C/C++ at all, 5 skipped as too large
(HLS-Perf-Prediction-with-GNNs, FADO, triSYCL, RealProbe, LightningSim), 231 scanned. 107 show HLS code beside a `main` or
a script naming a testbench, 96 after removing copies. Read the layouts of the strongest by hand.
Shortlist: `paper_title_search/shortlist.csv` (repo, commit, tier, estimate, paper, note) and `handoff_repos.txt`.
Tier 1, 25 repositories, about 128 designs by static count: hpcn-uam/100G-fpga-network-stack-core 26, ckarfa/FastSim 15,
Sibylau/HLS_designs 11, jianyicheng/fpt2022-artifact 11 (main checks nothing), sosei-ikeda/cases2022 9,
petrsocha/hls-crypto 6, Xilinx/hydra 5, jeonghm9764/TwinDNN 5, rockyco/estFreqOffset 5, jianyicheng/iiProver 5,
walkieq/GNN-JEDInet-FPGA 4, utcs-scea/amorphos-fsrf 4, fpgasystems/fpga-hyperloglog 3, jianyicheng/DSS 3, and 11
repositories with one or two designs. Tier 2, 22 repositories: OpenCL or TAPA hosts, generated code (UCLA-VAST/Stream-HLS,
about 100 compiler-written kernels), or parts already counted under ML4Accel. sharc-lab/hls-eval also surfaced (138
designs: PolyBench, MachSuite, CHStone, Rosetta, FlowGNN, pp4fpga, c2hlsc); overlap with our set not checked.
Dropped: contest copies of the Vitis Libraries (`hlstrack2025_*`), tool repositories (PandA-bambu, allo, tapa), copies of
seeds (vastlab-FFT, gemm_hls), HLS-Task-Transfer (HLSyn kernels), a task dump under the HLSPilot name.
Nothing extracted or run; counts are static. Clones off the shortlist deleted (786 MB kept under `paper_title_search/trees`).
Plan page republished as version 6 with the shortlist table.
Not searched: the 1,673 papers before 2019. Recall is about half of Justin's agent, so his tool is still worth running
on the full sheet once PDFs, credits and a GitHub token exist.

## 2026-11-27

Asked: finalize the title-search shortlist; make sure extraction can run on the designs; drop what is not HLS.
OpenRouter still at 80.18 of 80 USD, so the extraction agent did not run. Stand-in, no model and no source edits:
`paper_title_search/prescreen.py` takes each candidate's units (from its own HLS scripts where they resolve, else a
folder with HLS code and a `main`), resolves includes inside the clone, and builds and runs the original testbench as
the oracle does (`clang++ -std=c++17`, the repo's `vitis_hls_include`, `hlsfactory-agent` image, own container, no
network, 120 s). Screening only, not a pipeline result; records in `paper_title_search/prescreen/results*.jsonl`.
Result, `paper_title_search/shortlist_final.csv` (status ready / blocked / removed) and `handoff_repos.txt` (ready only):
- Ready, 11 repositories, 53 designs: fpt2022-artifact 11, cases2022 9, hls-crypto 6, estFreqOffset 5, iiProver 5,
  Limago 4 of 10 (arp_server, iperf2_client, user_abstraction, udp), hydra 4 of 5, GNN-JEDInet 4, DSS 2,
  sparseMatrixAccelerator 2, DTQR-HLS 1.
- Blocked by a pipeline gap, 6 designs: SA4 (absolute `#include` of the author's Vitis `gmp.h`; passes once repaired),
  resnet20_training 2 and DTQR 2D (float `hls::sqrt`/`log2`/`abs` are declared in `hls_math.h` but live in the Vitis
  math library, so the oracle link fails; DTQR 2D passes with them defined), Limago icmp_server and port_handler
  (testbench wants pcap files in `argv`; the oracle passes none).
- Removed, 12 repositories: Sibylau/HLS_designs (`hls_linear_algebra.h`, not in Vitis 2024.1), FastSim (repackaged
  CHStone and Bambu examples, mostly no pragmas), TwinDNN (test data not in the repo), amorphos-fsrf, fpga-hyperloglog
  (pre-C++11 code), ntl (Boost, gtest, pcap), inr-arch, FP-Stereo (SDSoC, xfOpenCV), Acamar (a simulator, pragmas
  commented out), SpMV_ICCAD (no C testbench), SpMM_TCAD and block_lu_hls (crash at run).
Traps for extraction: cases2022 reads `ARAB/U_<i>.csv` (the folder is `software/synthesis/ARAB`) and exits 0 with
garbage when it is missing; fpt2022-artifact, iiProver and DSS mains check nothing. Static pragma counts include
commented-out pragmas (how Acamar got in). Limago's unit tests under `hls/TOE/*` are stale; only its 10 scripts count.
Not done: extraction, Vitis synthesis. Clones of removed repositories and the check's work copies deleted.
Plan page republished as version 7.

## 2026-11-28

Asked: implement the two recommended pipeline gaps from the shortlist check (not the test-argument one).
1. Absolute includes, `extraction_repair.repair_includes`: an include naming a path on the author's machine, quoted or
   in angle brackets, POSIX or Windows, is always rewritten: the design's own copy of that file name, else `<tail>` for
   the longest tail a tool or system include directory holds, else a copy recovered from the clone, else unresolved.
2. Float `hls::` math, `translate.run_oracle_check`: when the link fails on an undefined `hls::` symbol the build is
   repeated with the new harness file `vitis_hls_include/oracle_hls_math.cpp` (libm behind the float and double names;
   it includes `hls_math.h`, so the compiler checks every signature). `oracle.json` gets `hls_math: libm` and the
   failed link. Designs that link without it build exactly as before.
Tests 55 pass (2 new). ARCHITECTURE and the run_translate README updated. Nothing committed.
Checked on the targets only:
- SA4 (verbatim copy of the repository folder, its own script as `synth.tcl`, `repair_extraction` then
  `run_oracle_check`): 8 files rewritten to `<gmp.h>`, oracle passes.
- DTQR-HLS 2D (same method): links with `hls_math: libm`, oracle passes.
- resnet20_training, both designs: now build, but the testbench is a training loop; still running at 120 s and at
  900 s. Removed from the shortlist.
- ECASLab rmsnorm, the only already-extracted design with this link error (`hls::sqrtf`), through
  `run_repo.py --skip-extract --oracle-only --only rmsnorm --runs-dir exp/run_translate/runs/gapfix_1128`: now links,
  then dies with SIGFPE in its own fixed-point division (`sum / nelems`, before the sqrt call). Moves from compile
  failure to run failure; the count of passing designs does not change.
Correction to yesterday's guess: the math gap does not recover existing compile failures. One design had it and it
still fails. No extracted design has an absolute include.
Shortlist now: ready 12 repositories, 55 designs (SA4 1 and DTQR 2D added); blocked 2 (Limago icmp_server and
port_handler, test arguments, not addressed); removed 13 repositories. Plan page republished as version 8.

## 2026-11-30

Asked: check the OpenRouter balance, estimate the extraction cost, then run extraction on the 13 new repositories.
Key: new organization key, 250 USD limit; `.env` held the bare key (fixed by the user to `OPENROUTER_API_KEY=`, mode 600).
Estimate from the 24 archived extraction runs (`hlsfactory-census-archive/census1`, same model): 0.05 USD per
repository mean, 0.006 per design; said about 1 USD, budget 3.
Run: `run_repo.py --repo R --oracle-only --repair-extraction --repo-clone DIR --runs-dir exp/run_translate/runs/newrepos_1130
--results-dir exp/run_translate/results/newrepos_1130`, chained by `paper_title_search/extract_new/chain2.sh` (three lanes).
Result: 13 repositories, 158 designs, 104 pass the oracle at 120 s. OpenRouter usage 0.92 USD.
- 12 title-search repositories: 78 designs, 75 pass. hydra 5/5, cases2022 11/11, iiProver 5/5, hls-crypto 6/6,
  DTQR-HLS 2/2, fpt2022-artifact 19/19, GNN-JEDInet 4/4, SA4 1/1, Limago 7/10, DSS 8/8, estFreqOffset 5/5,
  sparseMatrixAccelerator 2/2.
  Neither 11-28 fix fired: no `oracle.json` has `hls_math: libm` and SA4 logs no rewritten include. The agent got
  there first by editing the code in its own container: in DTQR it replaced `hls::abs` on a double in the testbench
  and dropped two declarations from `dtqr2d.h`; in SA4 it rewrote the absolute include lines itself.
  Limago failures: icmp_server (test wants pcap arguments), packet_handler (test returns 1, 8 of 10 packets), toe
  (the repository's test calls `toe` with 31 arguments, the header declares 30).
- ML4Accel-Dataset: 80 designs, 29 pass. 16 are accelerator designs (DGNN-Booster 2, GP 2, FlowGNN 5, GNNBuilder 4,
  Mask-Net, SkyNet, ViT_compute), 8 pass; 64 are repackaged suites (MachSuite 18, PolyBench 9, Rosetta 6, Vitis
  examples 28, CHStone 2, 1 other), 21 pass. 68 of the 80 `compile_log.txt` files still say "Will be populated in
  pass 2": the agent copied them and never compiled them (2082 s session).
  Failure causes: 14 `result.golden.dat` not copied (named inside a `system("diff ...")` string, so
  `repair_data_files` misses it); 9 PolyBench testbenches written by the agent with `N 1024` against a kernel
  header with `N 64`, so the call does not link; 2
  `log_apfixed_reduce` table undefined (fixed-point `hls::log`); 4 segfaults (3 GNNBuilder, rosetta 3d-rendering);
  3 timeouts at 120 s; `register` storage class 3; the rest single compile errors.
Testbench provenance on the 78 (include lines ignored, `extract_new/provenance.py`): 43 verbatim repository files, 2
edited, 18 the repository's own `main` moved out of a single-file benchmark, 15 written by the agent (fpt2022 8,
DSS 4, cases2022 DPRR/OMS/RMS). cases2022 FCN, MCDCNN, ResNet, TWIESN print `acc:0` and still pass.
Pipeline change: `core.py` now runs `chmod -R a+rwX` on `output_hls_designs` before the container stops. The agent's
`cp` left root-owned 644 files and `repair_includes`/`repair_std_includes` died with PermissionError (ML4Accel,
Limago). ARCHITECTURE updated; 55 tests pass. Nothing committed.
Mistakes: my first chain script retried a failed repository by extracting again, which wiped two finished extractions
(ML4Accel 109 designs, Limago) after the repair crash; about 0.5 USD and 20 minutes. `chain2.sh` resumes with
`--skip-extract` when `run_data.json` exists. The second ML4Accel extraction gave 80 designs, not 109: the agent's
selection is not stable on that repository. A `pgrep -f` pattern also matched my own shell once.
Limit seen: the extraction container lives one hour; ML4Accel used 35 minutes.
Rerun at 900 s (`--only Mask-Net,SkyNet,ViT_compute --oracle-timeout 900`, results in `results/newrepos_1130_long`):
ViT_compute passes (MSE 0.0015); Mask-Net and SkyNet still time out with no output. Totals now 158 designs, 105
pass; ML4Accel accelerators 9 of 16. With the 242: 400 extracted, 275 pass the oracle; 336 and 254 without the 64
suite designs. Proposed to the user: gates 1 and 2 (oracle, Vitis) select the translation set; provenance, a
stubbed-top check and agent-edit diff become per-design columns in one manifest. Vitis on the new passers not run.

## 2026-12-03

Decided with the user: no re-extraction of the 25 census repositories (unstable selection, the run wipes the folder,
fixes were validated on the existing designs); the paper starts from Vitis designs that synthesize and pass their test.
Vitis on the 84 new oracle passers (75 from the 12 title-search repositories, 9 ML4Accel accelerators; the 21 suite
passers left out): `run_repo.py --skip-extract --oracle-only --resume --synth source --vitis-timeout 2400 --jobs 4
--only <passers>`, three lanes, results in `results/newrepos_1130_vitis`, tally in
`paper_title_search/extract_new/tally_vitis.json`. 72 of 84 pass. Starting set 129 + 72 = 201.
Failures (12): fpt2022-artifact aes_dec, aes_enc, blowfish, gsm (script adds `.c` fragments the main file includes
as separate units: `unknown type name`); GNN-JEDInet 4 (`std::vector` used without `<vector>` in
`nnet_helpers.h`; the `config_array_partition -maximum_size` error is caught and not the cause); SA4 (agent's
`synth.tcl` has no `csynth_design`); ViT_compute (`gmp.h` not found); flowgnn_gcn (timeout at 2400 s); Limago udp.
Mistake: udp wrote one 22 GB `rxTableHandler.verbose.sched.rpt` and took `/export/hdd` to zero free at 10:50; Vitis
died with `LLVM ERROR: IO failure`. I deleted the file at 10:52 (21 GB free again). My disk estimate (5 GB) used the
median folder size. The chain now sets `ulimit -f 2097152` and checks free space per repository; hls-crypto and
iiProver, skipped by that check, ran afterwards. udp is not rerun: it needs the cap in `run_synth` first.
Open: file-size cap inside `hlsfactory_agent/synth.py`; script repair for missing `csynth_design` and included `.c`
fragments. Nothing committed.
Fix pass (user: one short scripted pass, then freeze). Code, 57 tests pass:
- `synth.run_synth`: container `fsize` limit 2 GB (`MAX_FILE_BYTES`), no core files, failure class `file-size-limit`.
  The `ulimit -f` I had put in the chain script never reached the tool, which runs in a container.
- `normalize_vitis_script`: drops the `add_files` of a design unit another design unit includes; adds
  `csynth_design` when a script opens a solution and never synthesizes.
- `repair_std_includes`: `std::vector` without `<vector>`. `repair_gmp_include`: fences `#include <gmp.h>` with
  `#ifndef __SYNTHESIS__`.
Checked on the targets only (`results/newrepos_1130_vitis_fix`, `results/oracle5_refix_1203`):
- fpt2022-artifact aes_dec, aes_enc, blowfish, gsm: Vitis passes (4 new valid designs).
- Spector template_matching (old, `gmp.h`): Vitis passes (1 new valid design; old set 129 -> 130).
- ViT_compute: Vitis passes after the gmp fence (437 s); its test needs the 900 s limit.
- SA4: past `csynth_design` and `gmp.h`, then `use of undeclared identifier 'ipack'` in
  `matrix-vector-unit-dsp.h:446`. A code error on the synthesis path; left out.
- Current repair + oracle (900 s) on the 72 old oracle failures (`runs/oracle5`, old `oracle.json` kept as
  `oracle.prev1203.json`): none passes. They are the residue of the 10-28 repair pass, as expected.
  Side effect: the repair log is part of the design hash, so those 72 have no cached Vitis result any more; the
  162 "synthesize in Vitis" figure needs the final rerun to be restated. The valid set is unaffected.
Dry run of the new repairs on the 201 valid designs (`dryrun_repairs.py`): the two script rules change none;
`repair_std_includes` would add includes to 30 (17 DP-HLS for `<vector>`), which changes their hash. Decide at
freeze time whether repairs are re-applied to valid designs.
- GNN-JEDInet (`<vector>`): opt_latn, opt_acc, opt_acc_no_fsm pass Vitis (508 to 637 s); baseline_u1 times out
  at 2400 s. ViT_compute passes its test again at 900 s.
Starting set: 201 + 4 fpt2022 + 1 Spector + 1 ViT_compute + 3 JEDInet = 210 (130 old, 80 new).
Still out of the new 84: SA4, baseline_u1, flowgnn_gcn (timeout), Limago udp (22 GB report). Nothing running.
