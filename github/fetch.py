"""The install step's download (ADR 0026): the official gh CLI release for Linux x64, checked
against its pinned SHA-256, unpacked to `vendor/gh/`. Elsewhere there is none to unpack, and the
`gh` tool runs a `gh` found on PATH."""

import hashlib
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

VERSION = "2.108.0"
SHA256 = "09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e"
"""gh_<VERSION>_linux_amd64.tar.gz, from the release's checksums file."""
URL = f"https://github.com/cli/cli/releases/download/v{VERSION}/gh_{VERSION}_linux_amd64.tar.gz"
TARGET = Path(__file__).parent / "vendor" / "gh"


def main() -> None:
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "amd64"):
        print("gh: not Linux x64, the gh tool uses a gh on PATH")
        return
    if (TARGET / "bin" / "gh").is_file():
        return
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TARGET.parent) as tmp:
        tarball = Path(tmp) / "gh.tar.gz"
        digest = hashlib.sha256()
        with urllib.request.urlopen(URL, timeout=60) as got, open(tarball, "wb") as out:
            while chunk := got.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != SHA256:
            raise SystemExit(f"{URL} has SHA-256 {digest.hexdigest()}, not the pinned {SHA256}")
        with tarfile.open(tarball) as tar:
            tar.extractall(tmp, filter="data")
        shutil.move(Path(tmp) / f"gh_{VERSION}_linux_amd64", TARGET)


if __name__ == "__main__":
    main()
