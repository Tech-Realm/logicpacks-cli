"""A stand-in `logicpacks` wheel for the installer tests (install/install.sh, install/install.ps1).

It has the two console scripts the real package ships (`lpc`, `logicpacks`). `lpc --version` prints a version and
`lpc update --version <pin>` (what the installers run; the real CLI's options) writes ~/.logicpacks/fixture-fetched (or exits 3 when LPC_FIXTURE_FETCH_FAIL=1), so a test
can check the installer ran each step without the native binaries or a PyPI release with lpc in it.

    python3 tests/installer_fixture.py <out dir>     # prints the wheel path
"""
import base64
import hashlib
import os
import sys
import zipfile

VERSION = "9.9.9"
MODULE = '''import os, sys
VERSION = "%s"
def lpc():
    a = sys.argv[1:]
    if a[:1] == ["--version"]:
        print("lpc " + VERSION + " (binaries 0.1.0)"); return 0
    if a[:3] == ["update", "--version", "0.1.0"]:
        if os.environ.get("LPC_FIXTURE_FETCH_FAIL") == "1":
            print("fixture: fetch failed on purpose", file=sys.stderr); return 3
        d = os.path.join(os.path.expanduser("~"), ".logicpacks")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "fixture-fetched"), "a") as f:
            f.write("fetched\\n")
        print("fixture: native parts fetched"); return 0
    print("fixture lpc: " + " ".join(a)); return 0
def logicpacks():
    print("logicpacks " + VERSION + " (installer test fixture)"); return 0
''' % VERSION


def build(out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    dist = f"logicpacks-{VERSION}.dist-info"
    files = {
        "lpc_installer_fixture.py": MODULE,
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: logicpacks\nVersion: {VERSION}\nSummary: installer test fixture\n",
        f"{dist}/WHEEL": "Wheel-Version: 1.0\nGenerator: installer_fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{dist}/entry_points.txt": "[console_scripts]\nlpc = lpc_installer_fixture:lpc\nlogicpacks = lpc_installer_fixture:logicpacks\n",
    }
    record = []
    for name, body in files.items():
        data = body.encode()
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record.append(f"{name},sha256={digest},{len(data)}")
    record.append(f"{dist}/RECORD,,")
    files[f"{dist}/RECORD"] = "\n".join(record) + "\n"
    path = os.path.join(out_dir, f"logicpacks-{VERSION}-py3-none-any.whl")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(name, body)
    return path


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else "."))
