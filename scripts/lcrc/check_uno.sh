#!/usr/bin/env bash
# Acceptance checks for a UNO build: version, strategies, each linear solver on hs071, and the
# outcome and iteration count of 10 Hock-Schittkowski problems under two presets.
#
#   check_uno.sh UNO_BIN PROBLEMS_DIR --write-ref REF_DIR   # record a reference (known-good build)
#   check_uno.sh UNO_BIN PROBLEMS_DIR --ref REF_DIR         # compare a new build with it
#
# PROBLEMS_DIR is TRES's problems/HS_model. REF_DIR holds strategies.txt and hs.tsv.
# Solves run with one thread, so iteration counts are deterministic. Exit status 0 = all passed.
set -uo pipefail

UNO=${1:?uno_ampl path}; PROBS=${2:?problems/HS_model}; MODE=${3:?--ref or --write-ref}; REF=${4:?REF_DIR}
# One thread per solve, as the solve pool runs them. OMP_CANCELLATION=TRUE because SSIDS (SPRAL,
# built with OpenMP in UNO's dependency tarball) refuses to factorize without it, as UNO's
# installation notes say; the pool sets it for every solve too. OMP_PROC_BIND is left unset:
# it would pin every solve's threads to the same first cores.
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 OMP_CANCELLATION=TRUE
HS=(hs001 hs006 hs010 hs014 hs015 hs021 hs035 hs043 hs071 hs100)
SOLVERS=(MA27 MA57 MA86 MUMPS SSIDS)
fail=0
note() { printf '%-7s %s\n' "$1" "$2"; [ "$1" = FAIL ] && fail=1; return 0; }

field() {  # field NAME < output
  sed -nE "s/^[^A-Za-z]*$1:[[:space:]]*(.*)$/\1/p" | head -1 | sed -E 's/[[:space:]]+$//'
}

version=$("$UNO" 2>&1 | head -5 | grep -oE 'Uno [0-9]+\.[0-9]+\.[0-9]+' | head -1)
[ "$version" = "Uno 2.9.3" ] && note PASS "version: $version" || note FAIL "version: '${version:-none}'"

strategies=$("$UNO" --strategies 2>&1)
if [ "$MODE" = --write-ref ]; then
  mkdir -p "$REF"; printf '%s\n' "$strategies" > "$REF/strategies.txt"; note REF "strategies.txt written"
else
  if diff <(printf '%s\n' "$strategies") "$REF/strategies.txt" >/dev/null; then note PASS "strategies match"
  else note FAIL "strategies differ:"; diff <(printf '%s\n' "$strategies") "$REF/strategies.txt" | head -20; fi
fi

for ls in "${SOLVERS[@]}"; do
  out=$("$UNO" "$PROBS/hs071.nl" preset=ipopt linear_solver="$ls" time_limit=20 2>&1)
  opt=$(printf '%s\n' "$out" | field "Optimization status")
  sol=$(printf '%s\n' "$out" | field "Solution status")
  if [ "$opt" = Success ] && [ "$sol" = "Feasible KKT point" ]; then note PASS "hs071 ipopt $ls"
  else note FAIL "hs071 ipopt $ls: ${opt:-?} / ${sol:-?} $(printf '%s\n' "$out" | grep -m1 -i error)"; fi
done

table=$(for p in "${HS[@]}"; do for preset in ipopt filtersqp; do
  out=$("$UNO" "$PROBS/$p.nl" preset="$preset" time_limit=20 2>&1)
  printf '%s\t%s\t%s\t%s\t%s\n' "$p" "$preset" "$(printf '%s\n' "$out" | field "Optimization status")" \
    "$(printf '%s\n' "$out" | field "Solution status")" "$(printf '%s\n' "$out" | field "Iterations")"
done; done)
if [ "$MODE" = --write-ref ]; then
  printf '%s\n' "$table" > "$REF/hs.tsv"; note REF "hs.tsv written ($(printf '%s\n' "$table" | wc -l) rows)"
else
  if diff <(printf '%s\n' "$table") "$REF/hs.tsv" >/dev/null; then note PASS "20 HS solves match the reference"
  else note FAIL "HS solves differ (new < > reference):"; diff <(printf '%s\n' "$table") "$REF/hs.tsv"; fi
fi

[ $fail = 0 ] && echo "check_uno: all passed" || echo "check_uno: FAILED"
exit $fail
