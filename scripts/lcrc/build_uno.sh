#!/usr/bin/env bash
# Build UNO (uno_ampl) with HSL into a self-contained install, from sources only.
#
# Used for LCRC Improv (scripts/lcrc/build_uno.pbs wraps it in a debug-queue job), and rehearsed on
# the workstation first. Nothing outside WORK and PREFIX is written.
#
# Inputs (environment variables):
#   UNO_SRC    UNO source tree at the wanted commit (a git checkout or a `git archive` export)
#   UNO_DEPS   folder holding UnoUtils.tar.gz and BQPD.tar.gz (UNO's dependencies/ folder)
#   ASL_SRC    ASL source tree (github.com/ampl/asl) containing src/solvers
#   HSL_SRC    libHSL source tree (meson.build at its top); licensed, never published
#   PREFIX     install prefix, e.g. ~/opt/uno/2.9.3-3b35ade3-improv
#   WORK       scratch build folder (wiped and rebuilt)
#   JOBS       parallel build jobs (default 8)
#   MODULES    optional shell command run first, e.g. "module load gcc/13.3.0 ninja/1.12.1"
#   MESON_TARBALL  meson's source release, run as `python3 meson.py` from WORK (nothing installed).
#              Pinned: meson-1.10.1.tar.gz, sha256 below; from
#              https://github.com/mesonbuild/meson/releases/download/1.10.1/meson-1.10.1.tar.gz
#   MESON      or: how to run an existing meson (used only when MESON_TARBALL is not set)
#   PYTHON     Python for meson.py (default: python3)
#
# Result: PREFIX/bin/uno_ampl with RUNPATH $ORIGIN/../lib, and PREFIX/lib holding libhsl.so plus
# the compiler runtime libraries it needs, so nothing depends on modules at run time.
# BLAS, LAPACK, METIS, MUMPS, HiGHS, SPRAL, hwloc and BQPD are linked in statically from UNO's
# prebuilt dependency tarballs (position-independent, built for an old glibc).
set -euo pipefail

: "${UNO_SRC:?}" "${UNO_DEPS:?}" "${ASL_SRC:?}" "${HSL_SRC:?}" "${PREFIX:?}" "${WORK:?}"
JOBS=${JOBS:-8}
if [ -n "${MODULES:-}" ]; then eval "$MODULES"; fi

MESON_SHA256=c42296f12db316a4515b9375a5df330f2e751ccdd4f608430d41d7d6210e4317  # meson 1.10.1
for tool in gcc g++ gfortran cmake ninja make tar readelf sha256sum; do
  command -v "$tool" >/dev/null || { echo "build_uno: missing $tool" >&2; exit 2; }
done
for f in "$UNO_DEPS/UnoUtils.tar.gz" "$UNO_DEPS/BQPD.tar.gz" "$HSL_SRC/meson.build" \
         "$ASL_SRC/src/solvers/makefile.u" "$UNO_SRC/CMakeLists.txt"; do
  [ -f "$f" ] || { echo "build_uno: missing $f" >&2; exit 2; }
done

echo "== build_uno: $(date -u +%FT%TZ) on $(hostname)"
gcc --version | head -1; gfortran --version | head -1; cmake --version | head -1
rm -rf "$WORK"
mkdir -p "$WORK" "$PREFIX/lib"
if [ -n "${MESON_TARBALL:-}" ]; then
  echo "$MESON_SHA256  $MESON_TARBALL" | sha256sum -c - >/dev/null \
    || { echo "build_uno: $MESON_TARBALL is not meson 1.10.1 (sha256 mismatch)" >&2; exit 2; }
  tar xzf "$MESON_TARBALL" -C "$WORK"
  MESON="${PYTHON:-python3} $WORK/meson-1.10.1/meson.py"
fi
MESON=${MESON:-meson}
$MESON --version >/dev/null || { echo "build_uno: meson does not run ($MESON)" >&2; exit 2; }
echo "meson $($MESON --version), ninja $(ninja --version)"
DEPS=$WORK/deps
mkdir -p "$DEPS"
tar xzf "$UNO_DEPS/UnoUtils.tar.gz" -C "$DEPS"
tar xzf "$UNO_DEPS/BQPD.tar.gz" -C "$DEPS"

echo "== libHSL (meson), BLAS/LAPACK/METIS linked statically"
$MESON setup "$WORK/hsl-build" "$HSL_SRC" \
  --buildtype=release --prefix="$PREFIX" --libdir=lib \
  -Dmodules=false -Dexamples=false \
  -Dlibblas=blas -Dlibblas_path="$DEPS/lib" \
  -Dliblapack=lapack -Dliblapack_path="$DEPS/lib" \
  -Dlibmetis=metis -Dlibmetis_path="$DEPS/lib" -Dlibmetis_include="$DEPS/include" \
  -Dlibmetis_version=5 \
  "-Dfortran_link_args=['-Wl,-rpath,\$ORIGIN','-Wl,--enable-new-dtags']" \
  "-Dc_link_args=['-Wl,-rpath,\$ORIGIN','-Wl,--enable-new-dtags']"
$MESON compile -C "$WORK/hsl-build" -j "$JOBS"
$MESON install -C "$WORK/hsl-build"
HSL_LIB=$PREFIX/lib/libhsl.so
[ -f "$HSL_LIB" ] || { echo "build_uno: libhsl.so not installed" >&2; exit 3; }

echo "== ASL (amplsolver.a)"
mkdir -p "$WORK/asl"
cp -r "$ASL_SRC/src/solvers" "$WORK/asl/solvers"
( cd "$WORK/asl/solvers" && rm -f amplsolver.a arith.h makefile ./*.o && sh configurehere >/dev/null \
  && make -j "$JOBS" CFLAGS="-O2 -fPIC" >/dev/null )
AMPLSOLVER=$WORK/asl/solvers/amplsolver.a
[ -f "$AMPLSOLVER" ] || { echo "build_uno: amplsolver.a not built" >&2; exit 3; }

echo "== UNO"
cmake -S "$UNO_SRC" -B "$WORK/uno-build" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$PREFIX" \
  '-DCMAKE_INSTALL_RPATH=$ORIGIN/../lib' \
  -DBUILD_STATIC_LIBS=ON -DBUILD_SHARED_LIBS=OFF \
  -DHSL="$HSL_LIB" \
  -DHIGHS="$DEPS/lib/libhighs.a" -DHIGHS_INCLUDE_DIR="$DEPS/include/highs" \
  -DMUMPS_LIBRARY="$DEPS/lib/libdmumps.a" \
  -DMUMPS_COMMON_LIBRARY="$DEPS/lib/libmumps_common.a" \
  -DMUMPS_PORD_LIBRARY="$DEPS/lib/libpord.a" \
  -DMUMPS_MPISEQ_LIBRARY="$DEPS/lib/libmpiseq.a" \
  -DMUMPS_INCLUDE_DIR="$DEPS/include" \
  -DMETIS="$DEPS/lib/libmetis.a" \
  -DMETIS_LIBRARY="$DEPS/lib/libmetis.a" -DMETIS_INCLUDE_DIR="$DEPS/include" \
  -DBQPD="$DEPS/lib/libbqpd.a" \
  -DSPRAL="$DEPS/lib/libspral.a" \
  -DAUXILIARY_LIBRARIES="$DEPS/lib/libcblas.a;$DEPS/lib/libhwloc.a;-lgomp;-lstdc++" \
  -DAMPLSOLVER="$AMPLSOLVER" \
  -DBLAS_LIBRARIES="$DEPS/lib/libblas.a" \
  -DLAPACK_LIBRARIES="$DEPS/lib/liblapack.a"
cmake --build "$WORK/uno-build" --parallel "$JOBS"
cmake --build "$WORK/uno-build" --parallel "$JOBS" --target uno_ampl
cmake --install "$WORK/uno-build"

echo "== RUNPATH: only \$ORIGIN entries (a Spack-built compiler adds its own lib64 first)"
python3 "$(dirname "$0")/set_runpath.py" "$PREFIX/bin/uno_ampl" "$HSL_LIB"

echo "== compiler runtime libraries into $PREFIX/lib"
for lib in libgfortran.so.5 libgomp.so.1 libquadmath.so.0 libstdc++.so.6 libgcc_s.so.1; do
  path=$(gcc -print-file-name="$lib")
  if [ "$path" != "$lib" ] && [ -e "$path" ]; then cp -L "$path" "$PREFIX/lib/"; fi
done

{
  echo "built: $(date -u +%FT%TZ) on $(hostname)"
  if [ -f "$UNO_SRC/COMMIT" ]; then echo "uno: $(cat "$UNO_SRC/COMMIT")"
  else echo "uno: $(cd "$UNO_SRC" && (git describe --tags --long 2>/dev/null || echo unknown))"; fi
  echo "compiler: $(gcc --version | head -1)"
  echo "glibc: $(ldd --version | head -1)"
} > "$PREFIX/BUILD_INFO"

echo "== result"
readelf -d "$PREFIX/bin/uno_ampl" | grep -E 'RUNPATH|RPATH|NEEDED' || true
echo "-- ldd uno_ampl"; ldd "$PREFIX/bin/uno_ampl"
echo "-- ldd libhsl.so"; ldd "$HSL_LIB"
"$PREFIX/bin/uno_ampl" | head -2 || true
echo "Installed: $PREFIX/bin/uno_ampl"
