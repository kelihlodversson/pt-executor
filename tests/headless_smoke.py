#!/usr/bin/env python3
"""Build a redistributable 68k application and test direct headless launch."""

import argparse
import binascii
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile


def write_application(path, include_code=True, *, code1=None, size_resource=None, extra_resources=None,
                      data_fork=b""):
    # CODE 0 describes the A5 world and a single jump-table entry for CODE 1.
    jump_table = struct.pack(">4H", 0, 0x3F3C, 1, 0xA9F0)  # MOVE.W #1,-(SP); _LoadSeg
    code0 = struct.pack(">4I", 64, 1024 if code1 is not None else 0, len(jump_table), 32) + jump_table
    # CODE 1 calls SysBeep(1), Delay(1) and ExitToShell().
    # MOVEA.W #1,A0 passes one tick to Delay, which returns the count in D0.
    if code1 is None:
        code1 = struct.pack(">9H", 0, 1, 0x3F3C, 1, 0xA9C8, 0x307C, 1, 0xA03B, 0xA9F4)
    resources = {b"CODE": (code0, code1)} if include_code else {}
    if size_resource is not None:
        resources[b"SIZE"] = (size_resource,)
    if extra_resources:
        resources.update(extra_resources)

    resource_fork = build_resource_fork(resources)
    name = b"ParaMac Smoke"
    header = bytearray(128)
    header[1] = len(name)
    header[2:2 + len(name)] = name
    header[65:73] = b"APPLPTOS"
    struct.pack_into(">II", header, 83, len(data_fork), len(resource_fork))
    header[122:124] = bytes([129, 129])
    struct.pack_into(">H", header, 124, binascii.crc_hqx(header[:124], 0))
    path.write_bytes(header + data_fork + bytes(-len(data_fork) % 128)
                     + resource_fork + bytes(-len(resource_fork) % 128))


def build_resource_fork(resources):
    data = bytearray()
    references = bytearray()
    types = bytearray(struct.pack(">h", len(resources) - 1))
    for kind, entries in resources.items():
        types += struct.pack(">4sHH", kind, len(entries) - 1, 2 + 8 * len(resources) + len(references))
        for resource_id, content in enumerate(entries):
            references += struct.pack(">HhII", resource_id, -1, len(data), 0)
            data += struct.pack(">I", len(content)) + content
    type_list = types + references
    resource_map = struct.pack(">I4H", 0, 0, 0, 28, 28 + len(type_list)) + type_list
    fork_header = struct.pack(">4I", 256, 256 + len(data), len(data), 16 + len(resource_map))
    return fork_header.ljust(256, b"\0") + data + fork_header + resource_map


def write_ppc_application(path):
    # Exercise big-endian memory and a CFM import. A failed byte load goes
    # to an illegal PPC system call instead of the Toolbox SysBeep callback.
    code = struct.pack(">14I",
                       0x7FE802A6,  # mflr r31
                       0x3C601234,  # lis r3,0x1234
                       0x9061FFFC,  # stw r3,-4(r1)
                       0x8881FFFC,  # lbz r4,-4(r1)
                       0x2C040012,  # cmpwi r4,0x12
                       0x40820020,  # bne fail
                       0x38600049,  # li r3,73
                       0x81820008,  # lwz r12,8(r2) -> SysBeep transition vector
                       0x800C0000,  # lwz r0,0(r12)
                       0x7C0903A6,  # mtctr r0
                       0x4E800421,  # bctrl
                       0x7FE803A6,  # mtlr r31
                       0x4E800020,  # blr
                       0x44000002)  # fail: sc
    data = bytes(12)  # Main transition vector and the SysBeep import slot.
    names = b"InterfaceLib\0SysBeep\0"
    imports = struct.pack(">5I2BH", 0, 0, 0, 1, 0, 0, 0, 0) + struct.pack(">I", 0x0200000D)
    relocations = struct.pack(">HHIIHH", 1, 0, 2, 0, 0x4600, 0x4A00)  # TVector8, ImportRun
    reloc_offset = 56 + len(imports) + 12
    strings_offset = 56 + len(imports) + len(relocations)
    loader = (struct.pack(">iIiIiI8I", 1, 0, -1, 0, -1, 0, 1, 1, 1, reloc_offset,
                          strings_offset, strings_offset + len(names), 0, 0)
              + imports + relocations + names)

    sections = bytearray()
    offset = 40 + 3 * 28
    for kind, content in ((0, code), (1, data), (4, loader)):
        size = len(content)
        sections.extend(struct.pack(">i5I4B", -1, 0, size, size, size, offset, kind, 1, 2, 0))
        offset += size
    pef = struct.pack(">4s4s4s5IHHI", b"Joy!", b"peff", b"pwpc", 1, 0, 0, 0, 0, 3, 2, 0)
    pef += sections + code + data + loader
    cfrg = struct.pack(">8I", 0, 0, 1, 0, 0, 0, 0, 1)
    cfrg += struct.pack(">4s4IhBB4IHBB", b"pwpc", 0, 0, 0, 0, 0, 1, 1, 0, len(pef), 0, 0, 44, 0, 0)
    write_application(path, include_code=False, extra_resources={b"cfrg": (cfrg,)}, data_fork=pef)


def check_launch(executor):
    with tempfile.TemporaryDirectory(prefix="paramac-smoke-") as directory:
        root = Path(directory)
        app = root / "Smoke.bin"
        write_application(app)
        damaged_app = root / "Damaged.bin"
        write_application(damaged_app, include_code=False)
        text_file = root / "Document.txt"
        text_file.write_text("A document cannot be launched as an application.", encoding="utf-8")

        paths = {
            "Configuration": root / "Configuration",
            "SystemFolder": root / "System Folder",
            "ExecutorDirectoryMap": root / "cnidmap",
            "MacVolumes": root / "images",
            "OffsetFile": root / "offset_file",
            "PrintDef": root / "printdef.ini",
            "PrintersIni": root / "printers.ini",
        }
        env = {**os.environ, **{key: str(path) for key, path in paths.items()}}

        def run(*arguments):
            return subprocess.run(
                [executor, "--headless", "--direct", *arguments],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )

        def verify(result, status, pattern):
            output = result.stdout + result.stderr
            if result.returncode != status or not re.search(pattern, output):
                raise SystemExit(f"Expected exit {status} and {pattern!r}. Got {result.returncode}:\n{output}")

        verify(run("-h"), 0, r"--logtraps-filter")
        verify(run("--logtraps", "--logtraps-filter=SysBeep,Delay,ExitToShell",
                   "--size", "512x342", "-applzone", "4M", "--system", "7.5.5", str(app)),
               0, r"SysBeep\([\s\S]*Delay\([\s\S]*ExitToShell\(")
        verify(run("--bpp", "3", str(app)), 1, "invalid value .* for option '--bpp'")
        verify(run("--system", "--logtraps", str(app)), 1, "option '--system' requires a value")
        verify(run(), 1, "a Macintosh application path is required")
        verify(run(str(root / "Missing.bin"), str(app)), 1, "cannot open .* as a Macintosh application")
        verify(run(str(text_file), str(app)), 1, "cannot open .* as a Macintosh application")
        verify(run(str(damaged_app)), 1, "launch failure")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write-fixture", type=Path)
    mode.add_argument("--executor", type=Path)
    args = parser.parse_args()
    if args.write_fixture:
        write_application(args.write_fixture)
    else:
        check_launch(args.executor.resolve())
