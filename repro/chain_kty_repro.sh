#!/bin/bash
# Waits for the 2026-08-kty-human-atac-repro nf-core run to finish, then chains
# the post-pipeline bridge and DA-analysis (3rd stage) automatically.
set -uo pipefail

NF_LOG=$(ls -t /home/ngs/ngs-pipeline/atac-seq-pipeline/logs_kty_repro_*.log | head -1)
echo "[chain] watching nf-core log: $NF_LOG"

# ── 1) Wait for nf-core run to finish ────────────────────────────────────
while true; do
    if grep -q "Pipeline completed successfully" "$NF_LOG" 2>/dev/null; then
        echo "[chain] $(date) nf-core run completed successfully"
        break
    fi
    if grep -qE "WorkflowError|Execution aborted|ERROR ~" "$NF_LOG" 2>/dev/null; then
        echo "[chain] $(date) nf-core run FAILED -- aborting chain, not running post-pipeline/DA-analysis"
        tail -n 100 "$NF_LOG"
        exit 1
    fi
    if ! pgrep -f "nextflow-25.10.3-one.jar.*kty-atac-repro" > /dev/null; then
        # process gone but no success/fail marker matched -- check once more then bail
        sleep 10
        if grep -q "Pipeline completed successfully" "$NF_LOG" 2>/dev/null; then
            echo "[chain] $(date) nf-core run completed successfully"
            break
        fi
        echo "[chain] $(date) nextflow process exited without a clear success marker -- aborting chain"
        tail -n 100 "$NF_LOG"
        exit 1
    fi
    sleep 60
done

# ── 2) post-pipeline bridge ───────────────────────────────────────────────
echo "[chain] $(date) starting post-pipeline bridge"
source /home/ngs/ngs-pipeline/atac-seq-pipeline/activate_pipeline.sh <<< "n" >/dev/null 2>&1
cd /home/ngs/ngs-pipeline/atac-seq-post-pipeline
source "$(conda info --base)/etc/profile.d/conda.sh"
conda activate snakemake_env
snakemake \
    -s Snakefile --configfile config.yaml configs/config_2026-08-kty-human-atac-repro.yaml --cores 4
POST_RC=$?
if [[ $POST_RC -ne 0 ]]; then
    echo "[chain] $(date) post-pipeline FAILED (exit $POST_RC) -- aborting chain, not running DA-analysis"
    exit 1
fi
echo "[chain] $(date) post-pipeline bridge completed"

# ── 3) DA-analysis (3rd stage) ────────────────────────────────────────────
echo "[chain] $(date) starting DA-analysis"
conda activate atac-seq-da-analysis
cd /home/ngs/ngs-pipeline/atac-seq-da-analysis
snakemake -s Snakefile --configfile configs/config_2026-08-kty-human-atac-repro.yaml --cores 8
DA_RC=$?
if [[ $DA_RC -ne 0 ]]; then
    echo "[chain] $(date) DA-analysis FAILED (exit $DA_RC)"
    exit 1
fi
echo "[chain] $(date) DA-analysis completed successfully -- chain done"
