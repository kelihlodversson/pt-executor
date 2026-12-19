#!/usr/bin/env python3
"""Run the headless ParaMac fixture in native pTOS QEMU guests."""

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from headless_smoke import write_application, write_ppc_application

TARGET_DRIVERS = {
    "x32": "x86_64-unknown-ptos-elfx32",
    "arm": "arm-unknown-ptos-elf",
    "m68k": "m68k-unknown-ptos-prgelf",
}


def qemu_command(target, kernel, stage, work, disk, serial, *, graphics=False):
    qemu = ["-nic", "none", "-display", "none", "-monitor", "none", "-serial", f"file:{serial}"]
    if target == "x32":
        firmware = Path(os.environ.get("OVMF_DIR", "/usr/share/OVMF"))
        vars_file = work / "vars.fd"
        shutil.copyfile(firmware / "OVMF_VARS_4M.fd", vars_file)
        boot = stage / "EFI" / "BOOT"
        boot.mkdir(parents=True)
        shutil.copyfile(kernel / "pc-x86_64.efi", boot / "BOOTX64.EFI")
        qemu = ["qemu-system-x86_64", *qemu, "-machine", "pc", "-cpu", "qemu64,+pdpe1gb",
                "-m", "256", "-drive", f"if=pflash,readonly=on,format=raw,file={firmware / 'OVMF_CODE_4M.fd'}",
                "-drive", f"if=pflash,format=raw,file={vars_file}", "-drive", f"format=raw,file={disk}"]
    else:
        machine, cpu = ("virt,highmem=off", "cortex-a7") if target == "arm" else ("virt", "m68040")
        qemu = [f"qemu-system-{target}", *qemu, "-machine", machine, "-cpu", cpu,
                "-m", "128", "-kernel", str(kernel / f"virt-{target}.elf"),
                "-global", "virtio-mmio.force-legacy=false", "-drive", f"if=none,id=disk,format=raw,file={disk}",
                "-device", "virtio-blk-device,drive=disk"]
        if graphics:
            qemu += ["-device", "virtio-gpu-device", "-device", "virtio-mouse-device",
                     "-device", "virtio-keyboard-device"]
    if qemu_data := os.environ.get("QEMU_DATA_DIR"):
        qemu += ["-L", qemu_data]
    return qemu


def run(target, prefix, kernel, executor, work):
    stage = work / "stage"
    stage.mkdir()
    disk = work / "disk.img"
    serial = work / "serial.log"
    qemu = qemu_command(target, kernel, stage, work, disk, serial)
    driver = TARGET_DRIVERS[target]

    launcher = Path(__file__).with_name("ptos_launcher.c")
    subprocess.run([prefix / "bin" / f"{driver}-gcc", "--ptos-elf-entry", launcher,
                    "-o", stage / "EMUCON.TOS"], check=True)
    shutil.copyfile(executor, stage / "PARAMAC.ELF")
    write_application(stage / "SMOKE.BIN")
    if target == "m68k":
        write_ppc_application(stage / "PPC.BIN")
    write_application(stage / "DAMAGED.BIN", include_code=False)
    (stage / "DOCUMENT.TXT").write_text("This is not a Macintosh application.\n")
    subprocess.run(["sh", kernel / "tools" / "mkhdisk.sh", disk, "33554432", *sorted(stage.iterdir())], check=True)

    output = ""
    with (work / "qemu.log").open("w") as qemu_log, subprocess.Popen(
        qemu, stdout=qemu_log, stderr=subprocess.STDOUT
    ) as process:
        try:
            # The m68k fixture boots and launches six ELF processes under TCG.
            deadline = time.monotonic() + (300 if target == "m68k" else 120)
            while time.monotonic() < deadline and process.poll() is None:
                if serial.exists():
                    output = serial.read_text(errors="replace")
                _, _, launch = output.partition("ParaMac smoke: BEGIN")
                positive, _, failures = launch.partition("ParaMac smoke: guest exit ")
                match = re.search(r"ParaMac smoke: rejected exits ((?:-?\d+ ){3}-?\d+)\r?\n", failures)
                if match:
                    if (failures.startswith("0\n") and match.group(1) == "1 1 1 1"
                            and re.search(r"SysBeep\([\s\S]*Delay\([\s\S]*ExitToShell\(", positive)
                            and (target != "m68k"
                                 or re.search(r"PPC BEGIN[\s\S]*SysBeep\(73\)[\s\S]*PPC exit 0\b", failures))
                            and failures.count("cannot open") >= 3 and "launch failure" in failures
                            and "cannot open 'MISSING.TXT' as a Macintosh document" in failures):
                        print(f"{target}: ParaMac verified Toolbox traps and launch exit statuses")
                        if target == "m68k":
                            print(f"{target}: ParaMac verified PowerPC CFM and a Toolbox import")
                        return
                    break
                if re.search(r"ParaMac smoke: guest exit -?[1-9]\d*\r?\n|process fault:|panic:", launch):
                    break
                time.sleep(0.1)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    raise SystemExit(f"{target}: native ParaMac launch failed\n{output[-12000:]}\n"
                     + (work / "qemu.log").read_text(errors="replace")[-2000:])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGET_DRIVERS)
    parser.add_argument("sdk", type=Path)
    parser.add_argument("kernel", type=Path, help="pTOS checkout with a built kernel")
    parser.add_argument("executor", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="paramac-ptos-") as temp:
        run(args.target, args.sdk.resolve(), args.kernel.resolve(), args.executor.resolve(), Path(temp))
