#!/bin/bash
# ============================================================
# ATAC-seq Pipeline 안전 실행 래퍼
#
# 파이프라인 완료 후 출력 무결성을 검사하고,
# 누락된 샘플이 있으면 자동으로 -resume하여 재실행합니다.
#
# Usage:
#   bash run_pipeline.sh --params params_ben.yaml \
#                        --samplesheet samplesheet_ben.csv \
#                        --outdir /path/to/results
#
# Options:
#   --params     <file>    Nextflow params YAML 파일
#   --samplesheet <file>   샘플시트 CSV 파일
#   --outdir     <dir>     결과 출력 디렉토리
#   --workdir    <dir>     Nextflow work 디렉토리 (default: work)
#   --max-resume <n>       최대 resume 시도 횟수 (default: 2)
#   --profile    <name>    Nextflow profile (default: singularity)
#   --dry-run              실행하지 않고 명령만 출력
# ============================================================

set -euo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INTEGRITY_CHECKER="${PIPELINE_DIR}/bin/check_pipeline_integrity.py"
REPORT_SCRIPT="${PIPELINE_DIR}/bin/atac_pipeline_report.py"

# ── 기본값 ─────────────────────────────────────────────────
PARAMS_FILE=""
SAMPLESHEET=""
OUTDIR=""
WORKDIR="${PIPELINE_DIR}/work"
MAX_RESUME=2
DRY_RUN=false
PROFILE="singularity"
EXTRA_ARGS=""

# ── 인수 파싱 ──────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
    case "$1" in
        --params)      PARAMS_FILE="$2"; shift 2 ;;
        --samplesheet) SAMPLESHEET="$2"; shift 2 ;;
        --outdir)      OUTDIR="$2"; shift 2 ;;
        --workdir)     WORKDIR="$2"; shift 2 ;;
        --max-resume)  MAX_RESUME="$2"; shift 2 ;;
        --profile)     PROFILE="$2"; shift 2 ;;
        --dry-run)     DRY_RUN=true; shift ;;
        *)             EXTRA_ARGS="${EXTRA_ARGS} $1"; shift ;;
    esac
done

# ── 필수 인수 확인 ─────────────────────────────────────────
if [[ -z "$PARAMS_FILE" || -z "$OUTDIR" ]]; then
    echo "Usage: bash run_pipeline.sh --params <yaml> --outdir <dir> [--samplesheet <csv>] [options]"
    exit 1
fi

[[ -f "$PARAMS_FILE" ]] || { echo "ERROR: Params file not found: $PARAMS_FILE"; exit 1; }

# ── Nextflow 명령 구성 ─────────────────────────────────────
NXF_CMD="nextflow run ${PIPELINE_DIR}/main.nf"
NXF_CMD="${NXF_CMD} -profile ${PROFILE}"
NXF_CMD="${NXF_CMD} -params-file ${PARAMS_FILE}"
NXF_CMD="${NXF_CMD} -work-dir ${WORKDIR}"
[[ -n "$SAMPLESHEET" ]] && NXF_CMD="${NXF_CMD} --input ${SAMPLESHEET}"
NXF_CMD="${NXF_CMD} --outdir ${OUTDIR}"
NXF_CMD="${NXF_CMD} -with-trace -with-report -with-timeline"
NXF_CMD="${NXF_CMD}${EXTRA_ARGS}"

LOG_DIR="${OUTDIR}/pipeline_info"
mkdir -p "${LOG_DIR}"

echo "============================================================"
echo " ATAC-seq Pipeline Runner (with auto-resume)"
echo "============================================================"
echo " Params:    ${PARAMS_FILE}"
echo " Outdir:    ${OUTDIR}"
echo " Workdir:   ${WORKDIR}"
echo " Max resume: ${MAX_RESUME}"
echo "============================================================"
echo ""

# ── 실행 함수 ──────────────────────────────────────────────
run_nextflow() {
    local attempt=$1
    local resume_flag=$2
    local run_cmd="${NXF_CMD}"
    [[ "$resume_flag" == "true" ]] && run_cmd="${run_cmd} -resume"

    local ts=$(date +%Y%m%d_%H%M%S)
    local log_file="${LOG_DIR}/nextflow_run_${ts}_attempt${attempt}.log"

    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting pipeline (attempt ${attempt})..."
    echo "  Command: ${run_cmd}"
    echo "  Log:     ${log_file}"
    echo ""

    if [[ "$DRY_RUN" == "true" ]]; then
        echo "[DRY-RUN] Would execute: ${run_cmd}"
        return 0
    fi

    # 실행 (실패해도 trap하지 않음 - 부분 완료 가능)
    set +e
    eval "${run_cmd}" 2>&1 | tee "${log_file}"
    local exit_code=${PIPESTATUS[0]}
    set -e

    if [[ $exit_code -ne 0 ]]; then
        echo ""
        echo "⚠️  Nextflow exited with code ${exit_code} (may be partial completion)"
    fi
    return 0
}

# ── 무결성 검사 함수 ───────────────────────────────────────
check_integrity() {
    if [[ ! -f "$INTEGRITY_CHECKER" ]]; then
        echo "⚠️  Integrity checker not found: ${INTEGRITY_CHECKER}"
        return 1
    fi
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Checking pipeline output integrity..."
    python3 "${INTEGRITY_CHECKER}" "${OUTDIR}" "${WORKDIR}"
    return $?
}

# ── 메인 실행 루프 ─────────────────────────────────────────
# 1차 실행
run_nextflow 1 "false"

# 무결성 검사 → 필요시 resume
for i in $(seq 1 $MAX_RESUME); do
    echo ""
    echo "------------------------------------------------------------"

    if check_integrity; then
        echo "✅ All outputs verified. Pipeline complete!"
        break
    else
        if [[ $i -lt $MAX_RESUME ]]; then
            echo ""
            echo "🔄 Missing outputs detected. Resuming pipeline (attempt $((i+1)))..."
            echo ""
            run_nextflow $((i+1)) "true"
        else
            echo ""
            echo "❌ Still missing outputs after ${MAX_RESUME} resume attempts."
            echo "   Run the integrity checker for details:"
            echo "   python3 ${INTEGRITY_CHECKER} ${OUTDIR} ${WORKDIR}"
            exit 1
        fi
    fi
done

# ── QC 리포트 생성 ─────────────────────────────────────────
if [[ -f "$REPORT_SCRIPT" && "$DRY_RUN" == "false" ]]; then
    echo ""
    echo "------------------------------------------------------------"
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Generating QC report..."
    python3 "${REPORT_SCRIPT}" \
        "${OUTDIR}" \
        "${OUTDIR}/atac/atac_pipeline_report.html" \
    && echo "✅ Report: ${OUTDIR}/atac/atac_pipeline_report.html"
fi

echo ""
echo "============================================================"
echo " Done! $(date '+%Y-%m-%d %H:%M:%S')"
echo "============================================================"
