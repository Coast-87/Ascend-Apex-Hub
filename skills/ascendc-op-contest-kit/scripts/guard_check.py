#!/usr/bin/env python3
"""
guard_check.py (v2.4) - Static redline gate, compile-budget & ELF-bloat auditor for CANN 9.1.0 / 910B.

Hard Errors (exit code 1):
1. 910B AIV illegal EVENT_ID2..7 usage (only EVENT_ID0/EVENT_ID1 safe)
2. Architecture/CANN version drift (arch35, 910_95, cann-8.x)
3. Residual dev/ablation/probe macros (#define FOCUS_MODE / SKIP_* / XRayDelay / LCG constants)
4. aclOpExecutor reused inside a loop in --bench file
5. Compile budget overflow: effective_dtypes * schMode_count > --max-compile-units (prevents ~280s judge TLE)

Warnings & Slimming (--slim-audit / --elf-base --elf-cur):
- PipeBarrier<PIPE_ALL>, ICachePreLoad(>8), .IgnoreContiguous() (HARD_BAN), .AutoContiguous() ACLNN overhead hint, Cache Line 0 (>32B) without static_assert
- Zero-TPipe vector kernel missing InitSocState() (ACL 507035 risk on dirty AIV cores)
- Dead template modes & >100 KB source bloat
- Hot kernel ELF symbol growth (> +256 B via readelf -sW)

Single-Variable Isolation Gate (--diff-base <prev_code_dir>, exit code 2 on VETO):
- Detects cross-layer mixing (op_host/ + op_kernel/ in the same submit)
- Detects multi-kernel-function mixing (> --max-hot-funcs)
"""

import argparse
import difflib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

TYPE_SIZES = {
    "uint8_t": 1,
    "int8_t": 1,
    "bool": 1,
    "char": 1,
    "uint16_t": 2,
    "int16_t": 2,
    "uint32_t": 4,
    "int32_t": 4,
    "float": 4,
    "int": 4,
    "uint64_t": 8,
    "int64_t": 8,
    "double": 8,
}
SKIP_DIRS = {
    ".git",
    "build_out",
    "build",
    "__pycache__",
    "out",
    "dist",
    "node_modules",
    ".cache",
}


def strip_cpp_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def op_def_code(text: str) -> str:
    """Mask C++ comments and literals without merging adjacent tokens."""
    return re.sub(
        r'R"(?P<delimiter>[^\s()\\]{0,16})\(.*?\)(?P=delimiter)"'
        r"""|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])*'|/\*.*?\*/|//[^\n]*""",
        " ",
        text,
        flags=re.S,
    )


def iter_files(root: Path, exts: Tuple[str, ...]) -> List[Path]:
    result: List[Path] = []
    if not root.exists():
        return result
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.suffix.lower() in exts or fname == "CMakeLists.txt":
                result.append(p)
    return result


def check_redlines(code_dir: Path) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []

    src_files = iter_files(
        code_dir, (".h", ".hpp", ".c", ".cc", ".cpp", ".sh", ".cmake", ".txt")
    )
    for fpath in src_files:
        try:
            raw = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(fpath.relative_to(code_dir))
        is_cpp = fpath.suffix.lower() in (".h", ".hpp", ".c", ".cc", ".cpp")

        for idx, line in enumerate(raw.splitlines(), 1):
            code_line = re.sub(r"//.*$", "", line)

            if is_cpp and re.search(r"\bEVENT_ID[2-7]\b", code_line):
                errors.append(
                    f"[REDLINE][EVENT_ID] {rel}:{idx} uses illegal 910B AIV event id (only EVENT_ID0/1 safe): {line.strip()}"
                )

            if re.search(
                r"\b(arch35|Ascend910_95|910_95|cann-8\.\d|CANN\s*8\.\d)\b",
                code_line,
                re.IGNORECASE,
            ):
                if rel.startswith("tests/") or "/tests/" in rel:
                    warnings.append(
                        f"[WARN][ARCH_DRIFT_TEST] {rel}:{idx} legacy target in tests/: {line.strip()}"
                    )
                else:
                    errors.append(
                        f"[REDLINE][ARCH_DRIFT] {rel}:{idx} non-910B/CANN-9.1 target: {line.strip()}"
                    )

            if is_cpp and re.search(
                r"^\s*#\s*define\s+(FOCUS_MODE|BENCH_SKIP_\w+|SKIP_(?:MTE\d*|VEC|SCALAR|COMPUTE|STORE|FLUSH)\w*|XRAY_PROBE\w*)\b",
                code_line,
            ):
                errors.append(
                    f"[REDLINE][DEV_MACRO] {rel}:{idx} active dev/ablation macro: {line.strip()}"
                )
            if not is_cpp and re.search(
                r"-D\s*(FOCUS_MODE|BENCH_SKIP_\w+|SKIP_(?:MTE\d*|VEC|SCALAR|COMPUTE|STORE|FLUSH)\w*|XRAY_PROBE\w*)\b",
                code_line,
            ):
                errors.append(
                    f"[REDLINE][DEV_FLAG] {rel}:{idx} active dev/ablation flag: {line.strip()}"
                )

            if is_cpp and (
                ("1664525" in code_line and "1013904223" in code_line)
                or re.search(r"\bXRayDelay\b", code_line)
            ):
                errors.append(
                    f"[REDLINE][PROBE_RESIDUAL] {rel}:{idx} contains delay probe residual: {line.strip()}"
                )

            if is_cpp and re.search(r"PipeBarrier\s*<\s*PIPE_ALL\s*>", code_line):
                warnings.append(
                    f"[WARN][PIPE_ALL] {rel}:{idx} PipeBarrier<PIPE_ALL> does not guarantee MTE<->Scalar visibility"
                )

            if is_cpp:
                icm = re.search(r"\bICachePreLoad\s*\(\s*(\d+)\s*\)", code_line)
                if icm and int(icm.group(1)) > 8:
                    warnings.append(
                        f"[WARN][ICACHE_THRASH] {rel}:{idx} ICachePreLoad({icm.group(1)}) > 8 thrashes 16KB L1I on 910B4"
                    )

        # Cache Line 0 check in tiling_data headers
        if is_cpp and "tiling_data" in fpath.name.lower():
            stripped_raw = strip_cpp_comments(raw)
            fields = re.findall(
                r"TILING_DATA_FIELD_DEF\s*\(\s*([a-zA-Z0-9_]+)\s*,\s*([a-zA-Z0-9_]+)\s*\)",
                stripped_raw,
            )
            total_bytes = sum(TYPE_SIZES.get(t, 4) for t, _ in fields)
            field_count = len(fields)
            if not fields:
                for sm in re.finditer(
                    r"struct\s+\w*TilingData\w*\s*\{([^}]*)\}", stripped_raw, re.S
                ):
                    for fline in sm.group(1).splitlines():
                        clean = fline.strip()
                        if not clean or clean.startswith("#"):
                            continue
                        fm = re.match(r"(?:const\s+)?([\w:]+)\s+([\w,\s\[\]]+);", clean)
                        if not fm:
                            continue
                        sz = TYPE_SIZES.get(fm.group(1).split("::")[-1], 4)
                        for var in fm.group(2).split(","):
                            arr = re.search(r"\[(\d+)\]", var)
                            total_bytes += sz * (int(arr.group(1)) if arr else 1)
                            field_count += 1
            if field_count > 0 and total_bytes > 32 and "static_assert" not in raw:
                warnings.append(
                    f"[WARN][CACHE_LINE_0] {rel} has ~{total_bytes}B tiling fields (>32B) without static_assert"
                )

        # ACLNN Contiguous flags check in op_def (v2.7.0)
        if is_cpp and "OpDef" in raw and "Contiguous" in raw:
            clean_def = op_def_code(raw)
            is_definition = re.search(r"\bOpDef\b", clean_def) and re.search(
                r"\b(?:Input|Output)\s*\(", clean_def
            )
            if is_definition and re.search(
                r"(?:\.|->)\s*IgnoreContiguous\s*\(", clean_def
            ):
                errors.append(
                    f"[ERR][IGNORE_CONTIGUOUS_BAN] {rel} uses .IgnoreContiguous() "
                    f"(HARD_BAN: emits NnopbaseAddIgnoreContiguousDynamicInput)"
                )
            elif is_definition and re.search(
                r"(?:\.|->)\s*AutoContiguous\s*\(\s*\)", clean_def
            ):
                warnings.append(
                    f"[WARN][AUTO_CONTIGUOUS_OVERHEAD] {rel} keeps .AutoContiguous(); "
                    f"for contiguous-ND ops, single-var test removing it (verify via ABBA aclrtEvent; DO NOT use .IgnoreContiguous())"
                )

        # Zero-TPipe vector kernel InitSocState safety check (ACL 507035 risk on dirty AIV cores)
        if (
            is_cpp
            and rel.startswith("op_kernel/")
            and "TPipe" not in strip_cpp_comments(raw)
        ):
            clean = strip_cpp_comments(raw)
            if (
                re.search(r"\b(Gather|vgather|Duplicate|Or|Cast|Adds|Muls)\s*\(", clean)
                and "InitSocState" not in clean
            ):
                warnings.append(
                    f"[WARN][ZERO_TPIPE_INIT_SOC] {rel} uses vector ops without TPipe or InitSocState(); "
                    f"call InitSocState() (or reset vector mask) to prevent ACL 507035 on dirty AIV cores"
                )

    return errors, warnings


def check_compile_budget(
    code_dir: Path, max_compile_units: int = 155
) -> Tuple[List[str], List[str], List[str]]:
    """Estimate effective_dtypes * schMode_count to prevent ~280s CANNJudge compile TLE."""
    errors: List[str] = []
    warnings: List[str] = []
    info: List[str] = []

    host_dir, kernel_dir = code_dir / "op_host", code_dir / "op_kernel"
    if not host_dir.exists() or not kernel_dir.exists():
        return errors, warnings, info

    # 1. Estimate effective dtype compile units from op_def
    eff_dtypes = 1
    single_obj = False
    for f in iter_files(host_dir, (".cpp", ".cc", ".h")):
        txt = strip_cpp_comments(f.read_text(encoding="utf-8", errors="ignore"))
        if "OpDef" not in txt:
            continue
        if re.search(r"DataTypeForBinQuery|DtypeByte", txt):
            single_obj = True
            eff_dtypes = 1
            break
        m = re.search(r"\.DataType\s*\(\s*\{([^}]+)\}", txt, re.S)
        if m:
            dts = re.findall(r"\bDT_[A-Z0-9_]+\b", m.group(1))
            if dts:
                eff_dtypes = len(dts)
                break

    # 2. Count instantiated schModes from tiling_key.h / kernel entry
    sch_modes = 1
    for f in iter_files(kernel_dir, (".h", ".hpp", ".cpp")):
        txt = strip_cpp_comments(f.read_text(encoding="utf-8", errors="ignore"))
        m = re.search(r"ASCENDC_TPL_UI_LIST\s*,([^)]+)\)", txt)
        if m:
            items = [x.strip() for x in m.group(1).split(",") if x.strip()]
            sch_modes = max(sch_modes, len(items))
        tk_hits = set(re.findall(r"TILING_KEY_IS\s*\(\s*([^)]+)\s*\)", txt))
        if tk_hits:
            sch_modes = max(sch_modes, len(tk_hits))

    units = eff_dtypes * sch_modes
    tag = "single-.o" if single_obj else f"{eff_dtypes} dtypes"
    info.append(
        f"[BUDGET] Compile estimate: {tag} x {sch_modes} modes = {units} kernel compile units (limit={max_compile_units})"
    )
    if units > max_compile_units:
        errors.append(
            f"[REDLINE][COMPILE_BUDGET_TLE] {units} kernel compile units ({eff_dtypes} dtypes x {sch_modes} modes) > {max_compile_units}! "
            f"High risk of ~280s judge TLE -> use DataTypeForBinQuery single-.o merge or prune modes."
        )
    elif units > int(max_compile_units * 0.85):
        warnings.append(
            f"[WARN][COMPILE_BUDGET_NEAR] {units}/{max_compile_units} compile units; consider DataTypeForBinQuery single-.o merge."
        )
    return errors, warnings, info


def _readelf_func_sizes(elf_path: Path) -> Dict[str, int]:
    """Extract ELF FUNC symbol sizes via readelf -sW."""
    target = elf_path
    if elf_path.is_dir():
        objs = sorted(
            elf_path.rglob("*.o"), key=lambda p: p.stat().st_size, reverse=True
        )
        if not objs:
            return {}
        target = objs[0]
    try:
        out = subprocess.check_output(
            ["readelf", "-sW", str(target)],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except Exception:
        return {}
    syms: Dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 8 and parts[3] == "FUNC":
            try:
                sz = int(parts[2], 0)
            except ValueError:
                continue
            name = parts[7]
            if sz > 0:
                syms[name] = max(syms.get(name, 0), sz)
    return syms


def check_hot_elf_delta(
    elf_base: Path, elf_cur: Path, max_delta: int = 256
) -> Tuple[List[str], List[str]]:
    warnings: List[str] = []
    info: List[str] = []
    base_syms = _readelf_func_sizes(elf_base)
    cur_syms = _readelf_func_sizes(elf_cur)
    if not base_syms or not cur_syms:
        warnings.append(
            "[WARN][HOT_ELF_DELTA] Could not read ELF symbols (readelf unavailable or no .o found)."
        )
        return warnings, info

    diffs = []
    for name in sorted(set(base_syms) | set(cur_syms)):
        b, c = base_syms.get(name, 0), cur_syms.get(name, 0)
        if b != c:
            diffs.append((c - b, name, b, c))
    diffs.sort(reverse=True)
    for delta, name, b, c in diffs[:10]:
        short = name if len(name) <= 48 else name[:45] + "..."
        info.append(f"[ELF] {short}: {b}B -> {c}B ({delta:+d}B)")
        if delta > max_delta:
            warnings.append(
                f"[WARN][HOT_ELF_BLOAT] Symbol `{short}` grew by {delta:+d}B ({b}B -> {c}B > +{max_delta}B); "
                f"verify Cold#0 L1I miss before keeping."
            )
    return warnings, info


def check_bench_file(bench_path: Path) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    if not bench_path.exists():
        return [f"[ERROR] Bench file not found: {bench_path}"], warnings

    clean = strip_cpp_comments(bench_path.read_text(encoding="utf-8", errors="ignore"))
    for m in re.finditer(r"\b(for|while)\s*\([^;{}]*;?[^{}]*\)\s*\{", clean):
        start, depth, end = m.end() - 1, 0, m.end() - 1
        for i in range(start, len(clean)):
            if clean[i] == "{":
                depth += 1
            elif clean[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        body = clean[start : end + 1]
        exec_calls = [
            c
            for c in re.findall(r"\b(aclnn[A-Z]\w*)\s*\(", body)
            if not c.endswith("GetWorkspaceSize")
        ]
        has_get_ws = bool(re.search(r"\baclnn[A-Z]\w*GetWorkspaceSize\s*\(", body))
        if exec_calls and not has_get_ws:
            line_no = clean[: m.start()].count("\n") + 1
            errors.append(
                f"[REDLINE][EXECUTOR_REUSE] {bench_path.name}:~{line_no} calls {exec_calls[0]}() in loop without GetWorkspaceSize()."
            )
            break
    return errors, warnings


def run_slim_audit(
    code_dir: Path, build_dir: Optional[Path] = None
) -> Tuple[List[str], List[str]]:
    findings: List[str] = []
    info: List[str] = []
    kernel_dir, host_dir = code_dir / "op_kernel", code_dir / "op_host"

    if kernel_dir.exists() and host_dir.exists():
        host_corpus = "\n".join(
            strip_cpp_comments(p.read_text(encoding="utf-8", errors="ignore"))
            for p in iter_files(host_dir, (".h", ".hpp", ".cpp", ".cc"))
        )
        declared: Dict[str, str] = {}
        mode_re = re.compile(
            r"(?:constexpr\s+[\w:\s]+\s+|#\s*define\s+)([A-Z][A-Z0-9_]*TPL[A-Z0-9_]*(?:MODE|SCH)[A-Z0-9_]*|[A-Z][A-Z0-9_]*SCH_MODE_[A-Z0-9_]+)\b"
        )
        for kf in iter_files(kernel_dir, (".h", ".hpp", ".cpp", ".cc")):
            ktext = strip_cpp_comments(kf.read_text(encoding="utf-8", errors="ignore"))
            for m in mode_re.finditer(ktext):
                declared.setdefault(m.group(1), str(kf.relative_to(code_dir)))
        for sym, loc in sorted(declared.items()):
            if not re.search(rf"\b{re.escape(sym)}\b", host_corpus):
                findings.append(
                    f"[SLIM][DEAD_TEMPLATE] {sym} ({loc}) never referenced in op_host/"
                )
        if declared and not findings:
            info.append(
                f"[SLIM] Checked {len(declared)} template mode symbols: 0 dead templates."
            )

    for fpath in iter_files(code_dir, (".h", ".hpp", ".cpp", ".cc")):
        size_kb = fpath.stat().st_size / 1024.0
        if size_kb >= 100.0:
            findings.append(
                f"[SLIM][LARGE_FILE] {fpath.relative_to(code_dir)} is {size_kb:.1f} KB (>=100 KB)"
            )

    if build_dir and build_dir.exists():
        bins = sorted(
            [
                p
                for p in build_dir.rglob("*")
                if p.is_file() and p.suffix in (".o", ".so")
            ],
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        for b in bins[:6]:
            info.append(
                f"[SLIM] {b.relative_to(build_dir)}: {b.stat().st_size / 1024.0:.1f} KB"
            )
    return findings, info


_FUNC_HEAD_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?(?:(?:__aicore__|__global__|__attribute__\s*\(\(.*?\)\)|inline|static|constexpr|virtual)\s+)*"
    r"(?:[\w:<>&*\s]+?)\b([A-Za-z_]\w*)\s*\("
)
_CONTROL_KW = {
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "else",
    "return",
    "sizeof",
    "alignof",
    "static_assert",
    "decltype",
}


def _build_line_to_func(lines: List[str]) -> List[str]:
    out, cur_func, depth, fdepth, pending, age = [], "<file-scope>", 0, -1, None, 0
    for raw in lines:
        code = re.sub(r"//.*$", "", raw)
        s = code.strip()
        if fdepth < 0:
            if pending is not None:
                age += 1
                if (";" in s and "{" not in s) or age > 30:
                    pending = None
            if pending is None and s and not s.startswith("#"):
                m = _FUNC_HEAD_RE.match(s)
                if (
                    m
                    and m.group(1) not in _CONTROL_KW
                    and not s.endswith(";")
                    and "=" not in s[: m.start(1)]
                ):
                    pending, age = m.group(1), 0
        opens, closes = code.count("{"), code.count("}")
        if pending and opens > 0:
            cur_func, fdepth, pending = pending, depth + 1, None
        depth += opens
        out.append(cur_func)
        depth = max(0, depth - closes)
        if fdepth > 0 and depth < fdepth:
            cur_func, fdepth = "<file-scope>", -1
    return out


def _fast_diff_ranges(
    base_p: Path, cur_p: Path, base_lines: List[str], cur_lines: List[str]
) -> List[Tuple[int, int, int, int]]:
    if base_p.exists() and cur_p.exists():
        try:
            proc = subprocess.run(
                ["diff", "-U0", str(base_p), str(cur_p)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            )
            if proc.returncode in (0, 1):
                ranges = []
                for line in proc.stdout.splitlines():
                    m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
                    if m:
                        bs, bc = (
                            int(m.group(1)),
                            1 if m.group(2) is None else int(m.group(2)),
                        )
                        cs, cc = (
                            int(m.group(3)),
                            1 if m.group(4) is None else int(m.group(4)),
                        )
                        i1 = max(0, bs - 1) if bc > 0 else bs
                        j1 = max(0, cs - 1) if cc > 0 else cs
                        ranges.append((i1, i1 + bc, j1, j1 + cc))
                return ranges
        except Exception:
            pass
    sm = difflib.SequenceMatcher(None, base_lines, cur_lines, autojunk=False)
    return [
        (i1, i2, j1, j2) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"
    ]


def check_single_var_diff(
    code_dir: Path,
    base_dir: Path,
    max_hot_funcs: int = 1,
    max_func_net_lines: int = 20,
    allow_multi_var: bool = False,
) -> Tuple[List[str], List[str], List[str]]:
    vetoes, warnings, info = [], [], []
    rel_paths: Set[str] = set()
    for sub in ("op_host", "op_kernel"):
        for root in (code_dir / sub, base_dir / sub):
            if root.exists():
                for f in iter_files(root, (".h", ".hpp", ".c", ".cc", ".cpp")):
                    rel_paths.add(
                        str(
                            f.relative_to(
                                code_dir if root.is_relative_to(code_dir) else base_dir
                            )
                        )
                    )

    host_files, kernel_files = [], []
    k_funcs: Dict[str, Tuple[int, int]] = {}
    total_ins = total_del = 0

    for rel in sorted(rel_paths):
        cur_p, base_p = code_dir / rel, base_dir / rel
        cur_lines = (
            cur_p.read_text(encoding="utf-8", errors="ignore").splitlines()
            if cur_p.exists()
            else []
        )
        base_lines = (
            base_p.read_text(encoding="utf-8", errors="ignore").splitlines()
            if base_p.exists()
            else []
        )
        if cur_lines == base_lines:
            continue
        is_host = rel.startswith("op_host/")
        (host_files if is_host else kernel_files).append(rel)
        cfmap, bfmap = _build_line_to_func(cur_lines), _build_line_to_func(base_lines)
        fi = fd = 0
        for i1, i2, j1, j2 in _fast_diff_ranges(base_p, cur_p, base_lines, cur_lines):
            fi += j2 - j1
            fd += i2 - i1
            if not is_host:
                for idx in range(j1, j2):
                    fn = cfmap[idx] if idx < len(cfmap) else "<file-scope>"
                    ic, dc = k_funcs.get(fn, (0, 0))
                    k_funcs[fn] = (ic + 1, dc)
                for idx in range(i1, i2):
                    fn = bfmap[idx] if idx < len(bfmap) else "<file-scope>"
                    ic, dc = k_funcs.get(fn, (0, 0))
                    k_funcs[fn] = (ic, dc + 1)
        total_ins += fi
        total_del += fd
        info.append(f"[DIFF] {rel}: +{fi}/-{fd} lines")

    if not host_files and not kernel_files:
        info.append("[DIFF] Identical to --diff-base.")
        return vetoes, warnings, info

    k_named = {fn: st for fn, st in k_funcs.items() if fn != "<file-scope>"}
    hot_k = {
        fn: st
        for fn, st in k_named.items()
        if fn.startswith(("Run", "Compute", "Process"))
    } or k_named

    if host_files and kernel_files:
        msg = f"[VETO][MULTI_VAR_LAYER] Mixed op_host + op_kernel changes (+{total_ins}/-{total_del}); split into single-var submits (or --allow-multi-var)."
        (warnings if allow_multi_var else vetoes).append(msg)
    if len(hot_k) > max_hot_funcs:
        msg = f"[VETO][MULTI_VAR_KERNEL] {len(hot_k)} kernel funcs modified (>{max_hot_funcs}): {sorted(hot_k.keys())}"
        (warnings if allow_multi_var else vetoes).append(msg)
    for fn, (ic, dc) in sorted(hot_k.items()):
        if ic - dc > max_func_net_lines:
            warnings.append(
                f"[WARN][L1I_BLOAT_RISK] Hot kernel `{fn}` grew +{ic - dc} net lines; check Cold#0 L1I miss."
            )
    return vetoes, warnings, info


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CANN 9.1.0 / 910B static redline, compile-budget & ELF-bloat gate (v2.4)"
    )
    parser.add_argument("--code-dir", required=True)
    parser.add_argument("--bench", default=None)
    parser.add_argument("--slim-audit", action="store_true")
    parser.add_argument("--build-dir", default=None)
    parser.add_argument(
        "--elf-base",
        default=None,
        help="Baseline .o file or dir for HOT_ELF_DELTA check",
    )
    parser.add_argument(
        "--elf-cur", default=None, help="Current .o file or dir for HOT_ELF_DELTA check"
    )
    parser.add_argument(
        "--max-elf-delta",
        type=int,
        default=256,
        help="Max hot symbol byte growth before WARN (default 256)",
    )
    parser.add_argument(
        "--max-compile-units",
        type=int,
        default=155,
        help="Max effective_dtypes * schModes before TLE ERROR (default 155; >135 WARN)",
    )
    parser.add_argument("--git-stat", action="store_true")
    parser.add_argument("--diff-base", default=None)
    parser.add_argument("--max-hot-funcs", type=int, default=1)
    parser.add_argument("--allow-multi-var", action="store_true")
    args = parser.parse_args()

    code_dir = Path(args.code_dir).resolve()
    if not code_dir.exists():
        print(f"[ERROR] code-dir not found: {code_dir}", file=sys.stderr)
        return 1

    errors, warnings = check_redlines(code_dir)
    b_err, b_warn, b_info = check_compile_budget(
        code_dir, max_compile_units=args.max_compile_units
    )
    errors.extend(b_err)
    warnings.extend(b_warn)
    info = list(b_info)

    if args.bench:
        be, bw = check_bench_file(Path(args.bench).resolve())
        errors.extend(be)
        warnings.extend(bw)

    slim_findings: List[str] = []
    if args.slim_audit:
        sf, si = run_slim_audit(
            code_dir, Path(args.build_dir).resolve() if args.build_dir else None
        )
        slim_findings.extend(sf)
        info.extend(si)

    if args.elf_base and args.elf_cur:
        ew, ei = check_hot_elf_delta(
            Path(args.elf_base).resolve(),
            Path(args.elf_cur).resolve(),
            max_delta=args.max_elf_delta,
        )
        warnings.extend(ew)
        info.extend(ei)

    diff_vetoes: List[str] = []
    if args.diff_base:
        base_dir = Path(args.diff_base).resolve()
        if not base_dir.exists():
            errors.append(f"[ERROR] --diff-base not found: {base_dir}")
        else:
            dv, dw, di = check_single_var_diff(
                code_dir,
                base_dir,
                max_hot_funcs=args.max_hot_funcs,
                allow_multi_var=args.allow_multi_var,
            )
            diff_vetoes.extend(dv)
            warnings.extend(dw)
            info.extend(di)

    print(f"=== Guard Check (v2.4): {code_dir} ===")
    for item in errors + diff_vetoes + warnings + slim_findings + info:
        print(item)

    if args.git_stat:
        try:
            out = subprocess.check_output(
                ["git", "-C", str(code_dir), "diff", "--stat"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if out:
                print("\n=== Git Diff Convergence ===\n" + out)
        except Exception:
            pass

    print(
        f"\nSummary: {len(errors)} HARD ERROR(s), {len(diff_vetoes)} VETO(s), {len(warnings)} WARN(s), {len(slim_findings)} SLIM finding(s)."
    )
    if errors:
        print("GATE STATUS: BLOCKED")
        return 1
    if diff_vetoes:
        print(
            "GATE STATUS: VETOED (multi-variable mixing; split or pass --allow-multi-var)"
        )
        return 2
    print("GATE STATUS: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
