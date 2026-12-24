"""
ATAC-seq pipeline batch tooling.

Mirrors rna-seq-pipeline/scripts/utils/pipeline_tools.py's role (validate / run_pipeline /
read_qc_results / bridge), scoped to what atac-seq-pipeline's batch_runner needs.

Unlike RNA (Snakemake), atac-seq-pipeline is nf-core/atacseq (Nextflow). To re-run peak
calling with a different narrow_peak/aligner setting without re-aligning from FASTQ, this
module builds a BAM-mode samplesheet + params file from an already-completed project's
final filtered BAMs (*.mLb.clN.sorted.bam) and launches a fresh nextflow run with
`aligner: bam` (see params_ljh-hiy-mouse-bam.yaml for the precedent).
"""

from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

CONDA_SNAKEMAKE_CANDIDATES = [
    "/home/ngs/program/miniforge3/envs/atac-seq-da-analysis/bin/snakemake",
]
CONDA_NEXTFLOW_CANDIDATES = [
    "/home/ngs/program/miniforge3/envs/atac-seq-pipeline/bin/nextflow",
]


def _resolve_bin(candidates: List[str], name: str) -> str:
    for c in candidates:
        if Path(c).exists():
            return c
    found = shutil.which(name)
    return found or name


# ─────────────────────────────────────────────────────────────────────────
# BAM-mode samplesheet / params derivation
# ─────────────────────────────────────────────────────────────────────────

def detect_aligner_dir(old_results_dir: Path) -> Optional[str]:
    """Which aligner-named subfolder actually holds the merged_library BAMs."""
    for name in ("bwa", "bowtie2", "bam", "chromap", "star"):
        if (old_results_dir / name / "merged_library").is_dir():
            return name
    return None


def build_bam_samplesheet(
    orig_samplesheet: str,
    old_outdir: str,
    out_csv: str,
) -> Dict[str, Any]:
    """
    Derive a BAM-mode samplesheet (sample,bam,replicate) from an already-completed
    project's final clean BAMs, reusing the original FASTQ samplesheet's sample/replicate
    labels so condition grouping stays identical to the original run.

    Returns {"status": "ok"|"error", "n_samples": int, "missing": [...]}
    """
    old_results_dir = Path(old_outdir)
    aligner_dir = detect_aligner_dir(old_results_dir)
    if aligner_dir is None:
        return {"status": "error", "message": f"no merged_library BAM dir found under {old_results_dir}"}

    merged_lib = old_results_dir / aligner_dir / "merged_library"

    seen = set()
    rows = []
    missing = []
    with open(orig_samplesheet) as f:
        reader = csv.DictReader(f)
        for r in reader:
            key = (r["sample"], r["replicate"])
            if key in seen:
                continue
            seen.add(key)
            bam_path = merged_lib / f"{r['sample']}_REP{r['replicate']}.mLb.clN.sorted.bam"
            if not bam_path.exists():
                missing.append(str(bam_path))
                continue
            rows.append({"sample": r["sample"], "bam": str(bam_path), "replicate": r["replicate"]})

    if missing:
        return {"status": "error", "message": f"{len(missing)} BAM(s) not found", "missing": missing}

    Path(out_csv).parent.mkdir(parents=True, exist_ok=True)
    with open(out_csv, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["sample", "bam", "replicate"])
        writer.writeheader()
        writer.writerows(rows)

    return {"status": "ok", "n_samples": len(rows), "aligner_dir_detected": aligner_dir, "out_csv": out_csv}


def derive_bam_mode_params(
    orig_params_file: str,
    new_input_csv: str,
    new_outdir: str,
    out_params_file: str,
    narrow_peak: bool = True,
) -> Dict[str, Any]:
    """
    Copy an existing FASTQ-mode params YAML, overriding only what BAM-mode re-peak-calling
    needs. Reference genome, macs_gsize, filtering options, resource limits etc. are kept
    as-is from the original run.
    """
    with open(orig_params_file) as f:
        params = yaml.safe_load(f) or {}

    params["input"] = new_input_csv
    params["outdir"] = new_outdir
    params["aligner"] = "bam"
    params["narrow_peak"] = narrow_peak
    params["skip_trimming"] = True
    params["skip_fastqc"] = True

    Path(out_params_file).parent.mkdir(parents=True, exist_ok=True)
    with open(out_params_file, "w") as f:
        yaml.safe_dump(params, f, sort_keys=False, default_flow_style=False)

    return {"status": "ok", "out_params_file": out_params_file}


# ─────────────────────────────────────────────────────────────────────────
# validate / run_pipeline / qc_check
# ─────────────────────────────────────────────────────────────────────────

def find_blacklist(fasta: Optional[str]) -> Optional[str]:
    """genome/<species>_<build>/blacklist/*.bed next to the reference fasta, if there is exactly one."""
    beds = sorted((Path(fasta).parent / "blacklist").glob("*.bed")) if fasta else []
    return str(beds[0]) if len(beds) == 1 else None


def validate_input_data(params_file: str) -> Dict[str, Any]:
    try:
        params_path = Path(params_file)
        if not params_path.exists():
            return {"status": "invalid", "errors": [f"params file not found: {params_file}"]}

        with open(params_path) as f:
            params = yaml.safe_load(f)

        errors: List[str] = []
        warnings: List[str] = []
        checks: Dict[str, bool] = {}

        input_csv = params.get("input", "")
        n_bams = 0
        replicates: Dict[str, set] = {}
        if input_csv and Path(input_csv).exists():
            checks["samplesheet"] = True
            with open(input_csv) as f:
                reader = csv.DictReader(f)
                bam_col = "bam" if "bam" in (reader.fieldnames or []) else None
                for row in reader:
                    n_bams += 1
                    replicates.setdefault(row.get("sample", ""), set()).add(row.get("replicate", ""))
                    if bam_col and not Path(row[bam_col]).exists():
                        errors.append(f"missing BAM: {row[bam_col]}")
            checks["bam_files"] = len(errors) == 0
        else:
            checks["samplesheet"] = False
            errors.append(f"samplesheet not found: {input_csv}")

        for key, label in [("fasta", "genome fasta"), ("gtf", "gtf annotation")]:
            val = params.get(key)
            if val:
                ok = Path(val).exists()
                checks[key] = ok
                if not ok:
                    errors.append(f"{label} not found: {val}")

        # 반복 수가 못 미치는 그룹의 peak는 consensus에서 통째로 빠진다 (모든 그룹이 그러면 0개)
        min_reps = int(params.get("min_reps_consensus") or 1)
        short = sorted(s for s, r in replicates.items() if len(r) < min_reps)
        if short:
            errors.append(f"min_reps_consensus={min_reps} but these samples have fewer replicates: {', '.join(short)} "
                          "(give replicates the same sample name in the samplesheet, or set min_reps_consensus: 1)")

        blacklist = params.get("blacklist")
        if blacklist:
            checks["blacklist"] = Path(blacklist).exists()
            if not checks["blacklist"]:
                errors.append(f"blacklist not found: {blacklist}")
        elif not params.get("genome"):   # --genome이면 igenomes.config의 blacklist가 쓰인다
            found = find_blacklist(params.get("fasta"))
            warnings.append("blacklist is not set, blacklisted regions will not be removed"
                            + (f" (available: {found})" if found else ""))

        outdir = params.get("outdir", "")
        if outdir:
            try:
                Path(outdir).mkdir(parents=True, exist_ok=True)
                checks["output_dir"] = True
            except Exception as e:
                checks["output_dir"] = False
                errors.append(f"cannot create outdir: {e}")

        status = "valid" if not errors else "invalid"
        return {
            "status": status,
            "checks": checks,
            "warnings": warnings,
            "errors": errors,
            "summary": {"samples": n_bams},
        }
    except Exception as e:
        return {"status": "error", "message": f"validation failed: {e}"}


def run_pipeline(
    params_file: str,
    work_dir: str,
    cores: Optional[int] = None,
    dry_run: bool = True,
    background: bool = False,
    extra_config: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Launch nextflow run main.nf -profile singularity -params-file <params_file>
                -work-dir <work_dir> -with-trace -with-report -with-timeline -resume
    (-resume is harmless on a fresh work_dir; it just means "continue if interrupted").
    """
    params_path = Path(params_file)
    if not params_path.exists():
        return {"status": "error", "message": f"params file not found: {params_file}"}

    with open(params_path) as f:
        params = yaml.safe_load(f)
    outdir = params.get("outdir")
    if not outdir:
        return {"status": "error", "message": "params file has no outdir"}

    pipeline_root = params_path.resolve().parent
    for _ in range(5):
        if (pipeline_root / "main.nf").exists():
            break
        pipeline_root = pipeline_root.parent
    else:
        pipeline_root = Path.cwd()

    nextflow_bin = _resolve_bin(CONDA_NEXTFLOW_CANDIDATES, "nextflow")

    cmd = [
        nextflow_bin, "run", str(pipeline_root / "main.nf"),
        "-profile", "singularity",
        "-params-file", str(params_path.resolve()),
        "-work-dir", work_dir,
        "--outdir", outdir,
        "-with-trace", "-with-report", "-with-timeline",
        "-resume",
    ]
    if extra_config:
        cmd += ["-c", str(Path(extra_config).resolve())]

    if dry_run:
        return {"status": "dry_run_ok", "command": " ".join(cmd)}

    Path(outdir).mkdir(parents=True, exist_ok=True)
    log_file = Path(outdir) / "pipeline_info" / "batch_run.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    proc_env = os.environ.copy()
    proc_env["PATH"] = str(Path(nextflow_bin).parent) + ":" + proc_env.get("PATH", "")
    # Nextflow 26부터 기본인 새 문법 해석기는 이 파이프라인(nf-core 2.1.2)의 설정을 읽지 못한다
    proc_env.setdefault("NXF_SYNTAX_PARSER", "v1")

    if background:
        with open(log_file, "w") as lf:
            proc = subprocess.Popen(cmd, cwd=pipeline_root, env=proc_env, stdout=lf, stderr=subprocess.STDOUT)
        return {"status": "running", "pid": proc.pid, "log_file": str(log_file)}

    with open(log_file, "w") as lf:
        result = subprocess.run(cmd, cwd=pipeline_root, env=proc_env, stdout=lf, stderr=subprocess.STDOUT)

    if result.returncode != 0:
        return {"status": "error", "returncode": result.returncode, "log_file": str(log_file),
                "message": f"nextflow exited with code {result.returncode}, see {log_file}"}
    return {"status": "success", "returncode": 0, "log_file": str(log_file)}


def read_qc_results(outdir: str) -> Dict[str, Any]:
    """Parse MultiQC FRiP/peak-count mqc tsvs for a quick per-sample QC summary."""
    out = Path(outdir)
    frip: Dict[str, float] = {}
    peak_count: Dict[str, int] = {}

    for aligner in ("bwa", "bowtie2", "bam"):
        qc_dir = out / aligner / "merged_library" / "macs2" / "narrow_peak" / "qc"
        if not qc_dir.is_dir():
            qc_dir = out / aligner / "merged_library" / "macs2" / "broad_peak" / "qc"
        if not qc_dir.is_dir():
            continue
        for f in qc_dir.glob("*_peaks.FRiP_mqc.tsv"):
            sample = f.name.replace(".mLb.clN_peaks.FRiP_mqc.tsv", "")
            try:
                last_line = [l for l in f.read_text().splitlines() if l and not l.startswith("#")][-1]
                frip[sample] = float(last_line.split("\t")[1])
            except Exception:
                pass
        for f in qc_dir.glob("*_peaks.count_mqc.tsv"):
            sample = f.name.replace(".mLb.clN_peaks.count_mqc.tsv", "")
            try:
                last_line = [l for l in f.read_text().splitlines() if l and not l.startswith("#")][-1]
                peak_count[sample] = int(last_line.split("\t")[1])
            except Exception:
                pass
        break

    overall_pass = bool(frip) and min(frip.values()) >= 0.2
    return {
        "frip": frip,
        "peak_count": peak_count,
        "summary": {"overall_pass": overall_pass, "n_samples": len(frip)},
    }


# ─────────────────────────────────────────────────────────────────────────
# bridge (post-pipeline) / da (DA analysis)
# ─────────────────────────────────────────────────────────────────────────

def _run_snakemake(repo_dir: str, configfile, cores: int, extra_args: Optional[List[str]] = None) -> Dict[str, Any]:
    snakemake_bin = _resolve_bin(CONDA_SNAKEMAKE_CANDIDATES, "snakemake")
    configfiles = [configfile] if isinstance(configfile, str) else list(configfile)
    cmd = [snakemake_bin, "-s", "Snakefile", "--configfile", *configfiles, "--cores", str(cores)]
    if extra_args:
        cmd += extra_args

    proc_env = os.environ.copy()
    proc_env["PATH"] = str(Path(snakemake_bin).parent) + ":" + proc_env.get("PATH", "")

    result = subprocess.run(cmd, cwd=repo_dir, env=proc_env, capture_output=True, text=True)
    if result.returncode != 0:
        return {"status": "error", "message": result.stdout[-4000:] + result.stderr[-4000:]}
    return {"status": "success", "stdout": result.stdout[-2000:]}


def run_bridge(post_pipeline_config: str, cores: int = 4,
               post_pipeline_dir: str = "/home/ngs/ngs-pipeline/atac-seq-post-pipeline") -> Dict[str, Any]:
    # Snakefile needs both the shared global config.yaml (bin_dir, output_dir, ...)
    # and the project-specific config; --configfile merges them (later wins on overlap).
    global_config = str(Path(post_pipeline_dir) / "config.yaml")
    return _run_snakemake(post_pipeline_dir, [global_config, post_pipeline_config], cores)


def run_da(da_config: str, cores: int = 8,
           da_dir: str = "/home/ngs/ngs-pipeline/atac-seq-da-analysis") -> Dict[str, Any]:
    return _run_snakemake(da_dir, da_config, cores)
