#!/usr/bin/env bash
# Verify the ArcNave sandbox stack ("Arcnave Sandbox Full Stack Specification", section 4) INSIDE bubblewrap, with the
# same namespaces, mounts and environment arc-harness (harness/src/sandbox.rs bwrap_argv_px) gives an ArcMate command:
# --clearenv, user/pid/ipc/uts/net namespaces, read-only /usr /lib* /bin /sbin /etc/{...} /usr/local /opt, tmpfs /tmp,
# the session workdir read-write at /work (cwd), PLAYWRIGHT_BROWSERS_PATH and NODE_PATH as auto-detected.
#
#   deploy/verify_sandbox.sh [--json OUT.json] [--quiet]
#
# Prints one line per check (BWRAP_OK, PLAYWRIGHT_OK webgl= true, PY_STACK_OK, tool versions, a docx -> PDF -> PNG ->
# OCR round trip) and writes a JSON summary (default $SENTINEL_VAR/sandbox_stack.json) that GET /api/arcmate/status
# shows as `sandbox_stack`. Exit 0 only when every check passes. Without working user namespaces (bwrap refused) the
# checks still run unsandboxed so the tool inventory is reported, with mode "unsandboxed" and ok=false.
set -uo pipefail
OUT="${SENTINEL_VAR:-$(cd "$(dirname "$0")/.." && pwd)/var}/sandbox_stack.json"
QUIET=0
while [ $# -gt 0 ]; do
  case "$1" in
    --json) OUT="$2"; shift 2 ;;
    --quiet) QUIET=1; shift ;;
    *) echo "usage: $0 [--json OUT.json] [--quiet]" >&2; exit 2 ;;
  esac
done
say() { [ "$QUIET" = 1 ] || echo "$@"; }

PW="${PLAYWRIGHT_BROWSERS_PATH:-/opt/arcnave/ms-playwright}"
NP="${NODE_PATH:-/usr/local/lib/node_modules}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/arcnave-verify.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
LOG="$WORK/.log"

# ---- the commands that run inside the sandbox (cwd /work) -----------------------------------------------------------
cat > "$WORK/check.sh" <<'INNER'
set -u
r() { local name="$1"; shift; local out; out="$("$@" 2>&1)"; local rc=$?
      printf 'CHECK\t%s\t%s\t%s\n' "$name" "$rc" "$(printf '%s' "$out" | head -n 3 | tr '\t\n' '  ' | cut -c1-300)"; }
r cwd sh -c 'test "$(pwd)" = /work && touch /work/.w && echo "cwd=/work writable uid=$(id -u)"'
r pdftoppm sh -c 'pdftoppm -v 2>&1 | head -n 1'
r pdftotext sh -c 'pdftotext -v 2>&1 | head -n 1'
r tesseract sh -c 'tesseract --version 2>&1 | head -n 1; tesseract --list-langs 2>&1 | grep -qx eng'
r soffice soffice --version
r gs gs --version
r convert sh -c 'convert -version | head -n 1'
r ffmpeg sh -c 'ffmpeg -hide_banner -version | head -n 1'
r pandoc sh -c 'pandoc --version | head -n 1'
r node node --version
r jq sh -c 'echo "{\"a\":1}" | jq -e .a'
r rg sh -c 'printf "x\nERROR y\n" > /work/g.txt && rg -c ERROR /work/g.txt'
r sqlite3 sqlite3 :memory: 'select sqlite_version()'
r zip_unzip sh -c 'cd /work && zip -q z.zip g.txt && unzip -l z.zip | tail -n 1'
r zcat sh -c 'cd /work && gzip -c g.txt > g.txt.gz && zcat g.txt.gz | wc -l'
r file sh -c 'file -b /work/z.zip'
r PY_STACK_OK python3 -c "import fitz, pdfplumber, openpyxl, docx, pptx, cv2, pytesseract, scipy, matplotlib; print('PY_STACK_OK')"
r py_extra python3 -c "import pandas, numpy, pypdf, pypdfium2, pdf2image, reportlab, xlrd, PIL, pillow_heif, bs4, lxml, requests, yaml, markdown_it, markdownify, pytest; print('pandas', pandas.__version__, 'numpy', numpy.__version__)"
r PLAYWRIGHT_OK node -e '
  const { chromium } = require("playwright");
  (async () => {
    const b = await chromium.launch({ headless: true,
      args: ["--no-sandbox","--use-gl=angle","--use-angle=swiftshader","--enable-webgl","--ignore-gpu-blocklist"] });
    const p = await b.newPage();
    const gl = await p.evaluate(() => !!document.createElement("canvas").getContext("webgl"));
    console.log("PLAYWRIGHT_OK webgl=", gl, "bin=", chromium.executablePath());
    await b.close();
    process.exit(gl ? 0 : 3);
  })().catch(e => { console.error(String(e)); process.exit(1); });'
r node_modules node -e 'for (const m of ["sharp","docx","pptxgenjs"]) require(m); console.log("sharp docx pptxgenjs ok")'
# Office -> PDF -> PNG -> OCR round trip (what an ArcMate does with an attached docx / scanned PDF)
r office_ocr_roundtrip sh -c '
  cd /work && python3 -c "import docx; d=docx.Document(); p=d.add_paragraph(); r=p.add_run(\"SANDBOX ROUNDTRIP 4721\"); r.font.size=docx.shared.Pt(40); d.save(\"rt.docx\")" &&
  soffice --headless -env:UserInstallation=file:///tmp/lo-profile --convert-to pdf --outdir /work rt.docx >/dev/null 2>&1 &&
  pdftoppm -r 150 -png -f 1 -l 1 rt.pdf rt >/dev/null && tesseract rt-1.png - 2>/dev/null | tr -s " \n" " " | grep -o "ROUNDTRIP 4721"'
INNER

# ---- the arc-harness bwrap argv (bwrap_argv_px) ---------------------------------------------------------------------
ARGV=(bwrap --clearenv --die-with-parent --new-session --unshare-user --unshare-pid --unshare-ipc --unshare-uts
      --proc /proc --dev /dev --tmpfs /tmp --bind "$WORK" /work --chdir /work --unshare-net)
for p in /usr /lib /lib64 /bin /sbin /etc/alternatives /etc/ssl /etc/python3 /etc/matplotlibrc /etc/fonts \
         /etc/libreoffice /etc/ImageMagick-6 /usr/local /opt /etc/ld.so.cache /etc/ld.so.conf /etc/ld.so.conf.d \
         /etc/resolv.conf /etc/hosts /etc/passwd /etc/group; do
  [ -e "$p" ] && ARGV+=(--ro-bind "$p" "$p")
done
case "$PW" in /usr/*|/opt/*) ;; *) [ -d "$PW" ] && ARGV+=(--ro-bind "$PW" "$PW") ;; esac
ENVV=(PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/work LANG=C.UTF-8
      PYTHONDONTWRITEBYTECODE=1 MPLBACKEND=Agg TMPDIR=/tmp MPLCONFIGDIR=/tmp OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
      PLAYWRIGHT_BROWSERS_PATH="$PW" NODE_PATH="$NP")
for kv in "${ENVV[@]}"; do ARGV+=(--setenv "${kv%%=*}" "${kv#*=}"); done

# 1. the spec's minimal bubblewrap check, verbatim
BW_OUT="$(bwrap --ro-bind /usr /usr --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --proc /proc --dev /dev --tmpfs /tmp --unshare-user --unshare-pid --unshare-net --die-with-parent \
  /bin/sh -c 'echo BWRAP_OK' 2>&1)"
if [ "$BW_OUT" = "BWRAP_OK" ]; then
  MODE=bwrap
  "${ARGV[@]}" -- /bin/bash -lc 'bash /work/check.sh' > "$LOG" 2>&1
else
  MODE=unsandboxed
  (cd "$WORK" && env -i "${ENVV[@]}" HOME="$WORK" /bin/bash -c "sed 's#/work#$WORK#g' check.sh | bash") > "$LOG" 2>&1
fi
say "$BW_OUT" | head -n 3
grep -v $'^CHECK\t' "$LOG" | head -n 20 | sed 's/^/  [sandbox] /' >&2

python3 - "$LOG" "$OUT" "$MODE" "$BW_OUT" "$QUIET" <<'PY'
import json, os, sys, time
log, out, mode, bw, quiet = sys.argv[1:6]
checks = {}
for line in open(log, encoding="utf-8", errors="replace"):
    if line.startswith("CHECK\t"):
        _, name, rc, text = (line.rstrip("\n").split("\t", 3) + [""])[:4]
        checks[name] = {"ok": rc == "0", "out": text.strip()}
need = ["cwd", "pdftoppm", "pdftotext", "tesseract", "soffice", "gs", "convert", "ffmpeg", "pandoc", "node", "jq", "rg",
        "sqlite3", "zip_unzip", "zcat", "file", "PY_STACK_OK", "py_extra", "PLAYWRIGHT_OK", "node_modules",
        "office_ocr_roundtrip"]
for n in need:
    checks.setdefault(n, {"ok": False, "out": "did not run"})
pw = checks["PLAYWRIGHT_OK"]
pw["webgl"] = "webgl= true" in pw["out"]
bw_ok = bw.strip() == "BWRAP_OK"
failed = [n for n in need if not checks[n]["ok"]] + ([] if bw_ok else ["BWRAP_OK"])
res = {"ok": not failed, "mode": mode, "bwrap_ok": bw_ok, "bwrap": bw.strip()[:300], "webgl": pw["webgl"],
       "failed": failed, "checks": checks, "uid": os.getuid(), "checked_at": time.time()}
if out:
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    tmp = out + ".tmp"
    with open(tmp, "w") as f:
        json.dump(res, f, indent=1)
    os.replace(tmp, out)
if quiet != "1":
    for n in need:
        c = checks[n]
        print(f"{'ok  ' if c['ok'] else 'FAIL'} {n:22s} {c['out'][:160]}")
    print(f"SANDBOX_STACK {'OK' if res['ok'] else 'FAILED'} mode={mode} failed={','.join(failed) or '-'}")
sys.exit(0 if res["ok"] else 1)
PY
