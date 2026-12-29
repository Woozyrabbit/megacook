#!/usr/bin/env python3
"""Build reproducible tar.gz and plain-text self-extracting installer."""
import gzip
import hashlib
import io
import subprocess
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
date = sys.argv[1] if len(sys.argv) > 1 else datetime.now(ZoneInfo("Europe/London")).strftime("%Y%m%d")
files = sorted(
    p for p in subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT, text=True
    ).splitlines()
    if not p.startswith("dist-bundle/")
)
out = ROOT / "dist-bundle"
out.mkdir(exist_ok=True)
archive = out / ("megacook-bundle-" + date + ".tar.gz")
with archive.open("wb") as raw:
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for name in files:
                data = (ROOT / name).read_bytes()
                info = tarfile.TarInfo("megacook/" + name)
                info.size = len(data)
                info.mode = 0o755 if name.endswith(".sh") or name == "scripts/build_bundle.py" else 0o644
                info.mtime = 0
                tar.addfile(info, io.BytesIO(data))

head = r"""#!/usr/bin/env bash
# megacook plain-text self-extracting installer.
# Usage: bash this-file.sh [--extract-only] [destination]
set -euo pipefail
extract_only=0
if [[ "$#" -gt 0 && "$1" == "--extract-only" ]]; then
  extract_only=1
  shift
fi
if [[ $# -gt 1 ]]; then
  echo "Usage: $0 [--extract-only] [destination]" >&2
  exit 2
fi
DEST=./megacook
if [[ $# -eq 1 ]]; then DEST="$1"; fi
if [[ -e "$DEST" ]]; then
  echo "Destination already exists: $DEST. Choose another destination." >&2
  exit 1
fi
mkdir -p "$DEST"
cd "$DEST"
"""
parts = [head]
sums = []
dirs = sorted({str(Path(f).parent) for f in files if str(Path(f).parent) != "."})
for d in dirs:
    parts.append("mkdir -p '" + d + "'" + chr(10))
for i, name in enumerate(files):
    data = (ROOT / name).read_bytes()
    text = data.decode("utf-8")
    delim = "MEGACOOK_FILE_%03d_END" % i
    assert delim not in text.splitlines()
    assert text.endswith(chr(10)), name
    parts.append("cat > '" + name + "' <<'" + delim + "'" + chr(10) + text + delim + chr(10))
    sums.append(hashlib.sha256(data).hexdigest() + "  " + name + chr(10))
parts.append("sha256sum --check --status <<'MEGACOOK_CHECKSUMS'" + chr(10))
parts.extend(sums)
parts.append("MEGACOOK_CHECKSUMS" + chr(10))
parts.append("""chmod +x install.sh uninstall.sh scripts/build_bundle.py
echo "Extracted and verified megacook in $(pwd)"
if [[ "$extract_only" -eq 0 ]]; then
  bash install.sh
fi
""")
installer = out / ("megacook-install-" + date + ".sh")
installer.write_text("".join(parts), encoding="utf-8")
checksums = ""
for p in (archive, installer):
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    checksums += digest + "  " + p.name + chr(10)
    print(f"{p}  {p.stat().st_size} bytes  sha256={digest}")
(out / "SHA256SUMS").write_text(checksums)
