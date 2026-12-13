"""Build dist/Loadout.exe from launcher.exe + Windows Python (nuget `python` package) + modmanager.py.

    python3 pack.py <python-nuget>/tools launcher.exe ../dist/Loadout.exe <webview2-nuget>/runtimes/win-x64/native/WebView2Loader.dll
    python3 pack.py --check ../dist/Loadout.exe

Must run on the same Python minor version as the Windows runtime (.pyc files are version-bound).
"""
import hashlib
import io
import py_compile
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

MAGIC = b"MODMGR01"
FOOTER = struct.Struct("<Q16s8s")  # must match the footer struct in launcher.c
SKIP_LIB = {"test", "idlelib", "tkinter", "turtledemo", "ensurepip", "site-packages", "venv", "pydoc_data", "__pycache__"}
SKIP_DLL = {"_tkinter.pyd", "tcl86t.dll", "tk86t.dll", "python.cat"}


def stdlib_zip(lib, ver):
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for src in sorted(lib.rglob("*.py")):
            rel = src.relative_to(lib)
            if SKIP_LIB & set(rel.parts):
                continue
            pyc = Path(tmp) / rel.with_suffix(".pyc")
            try:  # sourceless .pyc next to where the .py was, like Python's embeddable build
                py_compile.compile(str(src), cfile=str(pyc), dfile=str(rel), doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)
            except py_compile.PyCompileError as e:
                print("skipped", rel, e.msg.splitlines()[-1])
                continue
            z.write(pyc, rel.with_suffix(".pyc").as_posix())
    return buf.getvalue()


def files(tools, app, loader):
    ver = "".join(map(str, sys.version_info[:2]))
    assert (tools / f"python{ver}.dll").exists(), f"runtime isn't Python {sys.version_info[:2]}: .pyc files would not load"
    for name in ["python.exe", "pythonw.exe", f"python{ver}.dll", "python3.dll", "vcruntime140.dll", "vcruntime140_1.dll", "LICENSE.txt"]:
        yield name, (tools / name).read_bytes()
    for p in sorted((tools / "DLLs").iterdir()):
        if p.name not in SKIP_DLL and p.suffix in (".pyd", ".dll"):
            yield p.name, p.read_bytes()
    yield f"python{ver}.zip", stdlib_zip(tools / "Lib", ver)
    yield f"python{ver}._pth", f"python{ver}.zip\n.\n".encode()  # sys.path = stdlib zip + this folder, nothing else
    yield "modmanager.py", app.read_bytes()
    yield "WebView2Loader.dll", loader.read_bytes()  # launcher.cpp loads it to open the window


def pack(tools, launcher, out, loader):
    payload = b"".join(struct.pack("<I", len(n.encode())) + n.encode() + struct.pack("<Q", len(d)) + d
                       for n, d in files(Path(tools), Path(__file__).parent.parent / "modmanager.py", Path(loader)))
    stub = Path(launcher).read_bytes()
    build_id = hashlib.sha256(payload).hexdigest()[:16].encode()
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_bytes(stub + payload + FOOTER.pack(len(stub), build_id, MAGIC))
    print(f"{out}: {Path(out).stat().st_size / 1e6:.1f} MB, build {build_id.decode()}")


def check(exe):
    """Read the payload back the way launcher.c does."""
    data = Path(exe).read_bytes()
    start, build_id, magic = FOOTER.unpack(data[-FOOTER.size:])
    assert magic == MAGIC, magic
    pos, end, names = start, len(data) - FOOTER.size, {}
    while pos < end:
        (n,) = struct.unpack_from("<I", data, pos)
        name = data[pos + 4:pos + 4 + n].decode()
        (d,) = struct.unpack_from("<Q", data, pos + 4 + n)
        pos += 12 + n
        names[name] = data[pos:pos + d]
        pos += d
    assert pos == end, (pos, end)
    return names


if __name__ == "__main__":
    if sys.argv[1] == "--check":
        got = check(sys.argv[2])
        print(len(got), "files:", ", ".join(sorted(got)[:8]), "...")
    else:
        pack(*sys.argv[1:5])
