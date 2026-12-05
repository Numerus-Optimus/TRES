#!/usr/bin/env bash
# Rehearse an LCRC job script on this machine, standing in for PBS (plans: Step 4b).
#
#   run_local.sh SCRIPT.pbs [JOB_ID] [ARRAY_INDEX]
#
# #PBS lines are comments to bash. This sets PBS_JOBID (and PBS_ARRAY_INDEX), points TRES_QSTAT at a
# stand-in `qstat -f` that reports the script's walltime and the time used so far, makes `module`
# a no-op, runs the script from this checkout (TRES_CHECKOUT) with TRES_CORES solves at once
# (default 4). POOL and TRES_RUN_ARGS pass through, as qsub -v would.
set -euo pipefail
script=$1; job=${2:-local$$}; idx=${3:-}
here=$(cd "$(dirname "$0")/../.." && pwd)
wall=$(sed -n 's/^#PBS -l walltime=\(.*\)$/\1/p' "$script" | head -1)
fake=$(mktemp -d)
date +%s > "$fake/start"
cat > "$fake/qstat" <<QSTAT
#!/bin/sh
now=\$(date +%s); start=\$(cat "$fake/start"); used=\$((now - start))
printf '    Resource_List.walltime = %s\n' "$wall"
printf '    resources_used.walltime = %02d:%02d:%02d\n' \$((used / 3600)) \$((used % 3600 / 60)) \$((used % 60))
QSTAT
chmod +x "$fake/qstat"
export PBS_JOBID="${job}${idx:+[$idx]}.local" TRES_QSTAT="$fake/qstat" TRES_CHECKOUT="$here"
export TRES_CORES=${TRES_CORES:-4}
[ -n "$idx" ] && export PBS_ARRAY_INDEX=$idx
module() { :; }
export -f module
exec bash "$script"
