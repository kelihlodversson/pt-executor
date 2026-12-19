#!/usr/bin/env python3
"""Verify ParaMac windows and a native GEM peer on the pTOS QEMU scanout."""

import argparse
import json
from pathlib import Path
import re
import runpy
import shutil
import signal
import struct
import subprocess
import tempfile
import time

from ptos_headless import TARGET_DRIVERS, qemu_command
from ptos_input_guest import write_input_application
from rootless_guest import write_window_application
from headless_smoke import build_resource_fork


def write_document(stage, name):
    document = stage / name
    document.write_bytes(b"TEST DATA")
    finder_info = b"PNTGPTOS" + bytes(24)
    fork = build_resource_fork({b"TEST": (b"FORK",)})
    header = struct.pack(">II16sH", 0x00051607, 0x00020000, b"", 2)
    offset = len(header) + 2 * 12
    entries = struct.pack(">6I", 9, offset, len(finder_info), 2, offset + len(finder_info), len(fork))
    companion = stage / ("._" + document.name)
    companion.write_bytes(header + entries + finder_info + fork)


def configure_teradesk(stage):
    # Keep one visible document in a loadable directory window. TeraDesk's
    # configuration encodes spaces in strings as @ and ends with "end".
    (stage / "teradesk.inf").write_text(r"""TeraDesk-inf
options=
{
    infv=0x0400
    maxd=100
    mode=0
    attr=0x0030
    dpat=7
    dcol=3
}
deskicons=
{
}
applications=
{
    app=
    {
        path=C:\PARAMAC.PRG
        cmdl=--logtraps@--logtraps-filter=SysBeep,AE*,FSp*@C:\WINDOWS.BIN@%f
        atype=
        {
            appt=0
            flag=0x2001
        }
        doctypes=
        {
            dtype=
            {
                mask=*.MPT
            }
        }
    }
}
windows=
{
    directories=
    {
        pos=
        {
            xpos=140
            ypos=95
            winw=45
            winh=12
        }
    }
    open=
    {
        dir=
        {
            indx=0
            path=C:\MACDOCS
            mask=*.MPT
        }
    }
}
end
""", encoding="ascii")


def run(target, kernel, executor, work, screenshot=None, interactive=False, desktop=None, menus=False,
        integration=False):
    stage = work / "stage"
    stage.mkdir()
    disk, serial = work / "disk.img", work / "serial.log"
    capture = work / "screen.ppm"
    qemu_log = work / "qemu.log"
    qemu = qemu_command(target, kernel, stage, work, disk, serial, graphics=True) + ["-qmp", "stdio"]
    command = runpy.run_path(str(kernel / "tools/test-cdis-scene.py"))["command"]
    shutil.copytree(kernel / "obj/ldso/runtime/GEMSYS", stage / "GEMSYS")
    shutil.copyfile(kernel / "obj/paramac-scene.tos", stage / "EMUCON.TOS")
    shutil.copyfile(executor, stage / "PARAMAC.PRG")
    if desktop:
        paratos, teradesk = desktop
        if paratos:
            shutil.copyfile(paratos, stage / "PARA.TOS")
            executable = teradesk / "desktop.prg"
        else:
            executable = teradesk / "DESKTOP.PRG"
            with executable.open("rb") as binary:
                header = binary.read(20)
            machine = {"x32": 62, "arm": 40, "m68k": 4}[target]
            endian, encoding = ("big", 2) if target == "m68k" else ("little", 1)
            if header[:6] != b"\x7fELF\x01" + bytes([encoding]) or int.from_bytes(header[18:20], endian) != machine:
                raise ValueError(f"{executable} must be the native pTOS {target} build")
        shutil.copyfile(executable, stage / "DESKTOP.PRG")
        for name in ("DESKTOP.RSC", "ICONS.RSC", "CICONS.RSC"):
            shutil.copyfile(teradesk / name.lower(), stage / name)
    if integration:
        write_input_application(stage / "WINDOWS.BIN", desktop=True)
        if desktop:
            documents = stage / "MACDOCS"
            documents.mkdir()
            configure_teradesk(stage)
        else:
            documents = stage
        write_document(documents, "SKETCH.MPT" if desktop else "Sketch 1.MPT")
        (stage / "DESKTOP.TST").touch()
    elif interactive or menus:
        write_input_application(stage / "WINDOWS.BIN", menus=menus)
        (stage / ("MENU.TST" if menus else "INPUT.TST")).touch()
    else:
        write_window_application(stage / "WINDOWS.BIN")
    subprocess.run(["sh", kernel / "tools/mkhdisk.sh", disk, "33554432", *sorted(stage.iterdir())],
                   check=True)

    def log():
        return serial.read_text(errors="replace") if serial.exists() else ""

    with qemu_log.open("w") as stderr, subprocess.Popen(
            qemu, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, text=True) as process:
        def wait(predicate, seconds=15):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                output = log()
                if process.poll() is not None or any(word in output for word in
                        ("ParaMac scene FAIL", "process fault:", "panic:")):
                    break
                if predicate(output):
                    return
                time.sleep(0.06)
            raise RuntimeError(f"Native scene did not reach the expected state\n{log()}\n"
                               + qemu_log.read_text(errors="replace"))

        def colours(*points):
            command(process, "screendump", filename=str(capture), format="ppm")
            with capture.open("rb") as ppm:
                assert ppm.readline().strip() == b"P6"
                width, height = map(int, ppm.readline().split())
                assert ppm.readline().strip() == b"255"
                pixels = ppm.read()
            return {point: tuple(pixels[3 * (point[1] * width + point[0]):][:3])
                    for point in points if point[0] < width and point[1] < height}

        red, blue = (255, 0, 0), (0, 0, 255)
        red_only, gem_only, all_three = (83, 91), (181, 145), (231, 183)
        blue_only, moved, last = (388, 212), (359, 333), (426, 376)
        patch, moved_patch = (300, 215), (390, 348)
        green = lambda pixel: pixel and pixel[1] > 100 and max(pixel[0], pixel[2]) < 40
        magenta, white = (255, 0, 255), (255, 255, 255)
        readback, writeback, edge, rgb555 = (373, 208), (100, 113), (238, 243), (348, 330)
        gem_desktop = (291, 133)

        def scene(number, green_overlap=False, exact=None, **checks):
            def at_stage(output):
                stages = re.findall(r"^\s*SysBeep\(\s*(\d+)\s*\)", output, re.MULTILINE)
                if not stages or int(stages[-1]) != number:
                    return False
                expected = {red_only: red}
                expected.update(exact or {})
                pixels = colours(gem_only, all_three, blue_only, moved, last, patch, moved_patch,
                                 gem_desktop, *expected)
                return (all(pixels.get(point) == value for point, value in expected.items())
                        and green(pixels.get(gem_only)) and green(pixels.get(gem_desktop))
                        and (not green_overlap or green(pixels.get(all_three)))
                        and (not checks.get("original") or pixels.get(patch) == red)
                        and (not checks.get("moved") or pixels.get(moved_patch) == red)
                        and all((pixels.get(point) == blue) == shows_blue
                                for point, shows_blue in ((all_three, checks.get("overlap", False)),
                                                          (blue_only, checks.get("original", False)),
                                                          (moved, checks.get("moved", False)),
                                                          (last, checks.get("moved", False)))
                                if point not in expected))
            wait(at_stage)
            print(f"{target}: window scene stage {number} verified", flush=True)

        def qmp(op, **args):
            return command(process, op, **args)

        try:
            assert "QMP" in json.loads(process.stdout.readline())
            qmp("qmp_capabilities")
            if integration:
                if desktop:
                    verify_teradesk(qmp, log, wait, colours, screenshot, capture)
                else:
                    verify_integration(qmp, log, wait, colours, screenshot, capture)
                checks = "TeraDesk association and file forks" if desktop else (
                    "launch, file forks, activation, clipboard and graceful quit")
                print(f"{target}: {checks} verified", flush=True)
                return
            if interactive:
                verify_window_focus(target, qmp, wait)
                verify_tracking_capture(target, qmp, wait, colours)
            wait(lambda output: "ParaMac scene: GEM ready" in output, seconds=45)
            if interactive:
                verify_input(target, qmp, log, wait, colours, screenshot, capture)
                return
            if menus:
                verify_menus(target, qmp, log, wait, colours, screenshot, capture)
                return
            scene(11, green_overlap=True)
            scene(12, overlap=True, original=True)
            scene(17, original=True, exact={all_three: magenta})
            scene(18, original=True, exact={all_three: magenta, readback: magenta, writeback: magenta})
            if screenshot:
                shutil.copyfile(capture, screenshot)
            scene(13, green_overlap=True, exact={edge: red, writeback: magenta})
            scene(14, original=True, exact={all_three: magenta, edge: magenta})
            scene(15, green_overlap=True, moved=True, exact={rgb555: (0, 255, 0)})
            scene(16, green_overlap=True)
            scene(19, green_overlap=True, exact={red_only: white, (89, 91): (0, 0, 0)})
            wait(lambda output: "ParaMac scene: guest exited" in output
                 and (pixels := colours(red_only, gem_only)).get(red_only) != red
                 and green(pixels.get(gem_only)))
            wait(lambda output: "ParaMac scene: GEM exited" in output
                 and not green(colours(gem_only).get(gem_only)))
        except (RuntimeError, TimeoutError) as error:
            raise RuntimeError(f"{target}: {error}\n{qemu_log.read_text(errors='replace')}") from error
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
    print(f"{target}: native GEM and two independent ParaMac windows passed all lifecycle checks")


def key_edge(qmp, name, down):
    qmp("input-send-event", events=[
        {"type": "key", "data": {"key": {"type": "qcode", "data": name}, "down": down}}
    ])


def button_edge(qmp, down):
    qmp("input-send-event", events=[{"type": "btn", "data": {"button": "left", "down": down}}])

def move_pointer(qmp, log, wait, x, y):
    def location(output):
        positions = re.findall(r"ParaMac scene: pointer (\d+) (\d+)", output)
        return tuple(map(int, positions[-1])) if positions else None

    wait(location)
    for _ in range(32):
        here = location(log())
        if here == (x, y):
            return
        delta = [max(-100, min(100, next_value - current)) for next_value, current in zip((x, y), here)]
        qmp("input-send-event", events=[
            {"type": "rel", "data": {"axis": axis, "value": step}}
            for axis, step in zip(("x", "y"), delta) if step
        ])
        expected = tuple(current + step for current, step in zip(here, delta))
        wait(lambda output: location(output) == expected, seconds=4)
    raise RuntimeError(f"Pointer could not reach {(x, y)}")


def send_key(qmp, *keys):
    qmp("send-key", keys=[{"type": "qcode", "data": value} for value in keys], **{"hold-time": 80})


def verify_integration(qmp, log, wait, colours, screenshot, capture):
    def native(phase):
        wait(lambda output: "ParaMac integration: " + phase in output, seconds=35)

    def mac(stage):
        wait(lambda output: re.search(rf"SysBeep\(\s*{stage}\s*\)", output))

    gem_only, overlap = (290, 132), (231, 183)

    def select_gem():
        move_pointer(qmp, log, wait, *gem_only)
        button_edge(qmp, True)
        time.sleep(0.10)
        button_edge(qmp, False)
        wait(lambda _: colours(overlap)[overlap][1] > 100)

    native("discovered, GEM front")
    mac(91)  # The Apple Event handler inspected Finder info and the resource fork.
    wait(lambda _: colours(overlap)[overlap][1] > 100)
    send_key(qmp, "i")
    native("Mac front")
    mac(24)  # CUIS focus has reached the guest's keyboard event loop.
    wait(lambda _: colours(overlap)[overlap] == (0, 0, 255))
    if screenshot:
        shutil.copyfile(capture, screenshot)
    time.sleep(0.10)
    send_key(qmp, "c")
    mac(92)
    native("GEM replaced Mac text")
    send_key(qmp, "v")
    mac(93)
    select_gem()
    send_key(qmp, "i")
    native("GEM cleared text")
    send_key(qmp, "e")
    mac(95)
    select_gem()
    send_key(qmp, "q")
    native("shutdown and cleanup verified")


def verify_teradesk(qmp, log, wait, colours, screenshot, capture):
    wait(lambda output: "Native TeraDesk desktop ready" in output, seconds=45)
    background = (1000, 500)
    wait(lambda _: colours(background).get(background) == (0, 255, 0))
    document = (175, 164)
    move_pointer(qmp, log, wait, *document)
    for _ in range(2):
        button_edge(qmp, True)
        time.sleep(0.06)
        button_edge(qmp, False)
        time.sleep(0.06)
    wait(lambda output: re.search(r"SysBeep\(\s*91\s*\)", output), seconds=35)
    red, blue = (83, 91), (388, 212)
    wait(lambda _: colours(red, blue) == {red: (255, 0, 0), blue: (0, 0, 255)})
    if screenshot:
        shutil.copyfile(capture, screenshot)
    move_pointer(qmp, log, wait, *blue)
    button_edge(qmp, True)
    time.sleep(0.10)
    button_edge(qmp, False)
    send_key(qmp, "x")
    wait(lambda _: colours(red, blue).get(red) != (255, 0, 0)
         and colours(red, blue).get(blue) != (0, 0, 255))
    print("TeraDesk opened the associated Macintosh document", flush=True)



def verify_tracking_capture(target, qmp, wait, colours):
    def reached(phase):
        wait(lambda output: f"ParaMac focus tracking: {phase}\r" in output
             or f"ParaMac focus tracking: {phase}\n" in output)

    def move(dx):
        qmp("input-send-event", events=[{"type": "rel", "data": {"axis": "x", "value": dx}}])

    first, second = (35, 51), (75, 51)
    dark, inverted = (0x22,) * 3, (0xdd,) * 3
    reached("ready")
    key_edge(qmp, "shift", True)
    button_edge(qmp, True)
    reached("shown")
    wait(lambda _: colours(first, second) == {first: inverted, second: dark})
    key_edge(qmp, "ctrl", True)
    move(24)
    reached("motion with shift")
    key_edge(qmp, "shift", False)
    reached("stationary modifier")
    wait(lambda _: colours(first, second) == {first: dark, second: inverted})
    qmp("send-key", keys=[{"type": "qcode", "data": "b"}], **{"hold-time": 80})
    move(21)
    reached("motion with control")
    button_edge(qmp, False)
    reached("released")
    wait(lambda _: colours(second)[second] == dark)
    key_edge(qmp, "ctrl", False)

    reached("close ready")
    button_edge(qmp, True)
    reached("close shown")
    wait(lambda _: colours(first)[first] == inverted)
    key_edge(qmp, "shift", True)
    reached("closed")
    wait(lambda _: colours(first)[first] == dark)
    button_edge(qmp, False)
    key_edge(qmp, "shift", False)

    reached("exit ready")
    button_edge(qmp, True)
    reached("exit shown")
    wait(lambda _: colours(first)[first] == inverted)
    key_edge(qmp, "d", True)
    reached("exited")
    wait(lambda _: colours(first)[first] != inverted)
    button_edge(qmp, False)
    key_edge(qmp, "d", False)
    reached("PASS")
    print(f"{target}: pointer capture, modifiers, tracking preview and cleanup verified", flush=True)


def verify_window_focus(target, qmp, wait):
    for mode in ("windowed", "windowless"):
        def reached(phase):
            wait(lambda output: f"ParaMac focus {mode}: {phase}" in output)

        reached("ready")
        key_edge(qmp, "shift", True)
        key_edge(qmp, "a", True)
        reached("shown")
        qmp("input-send-event", events=[{"type": "rel", "data": {"axis": "x", "value": 1}}])
        key_edge(qmp, "b", True)
        key_edge(qmp, "b", False)
        reached("hovered")
        button_edge(qmp, True)
        reached("activated")
        button_edge(qmp, False)
        for name, down in (("a", False), ("shift", False), ("shift", True),
                           ("a", True), ("a", False), ("shift", False)):
            key_edge(qmp, name, down)
        reached("PASS")
        print(f"{target}: retained show preserved the {mode} keyboard context", flush=True)


def verify_input(target, qmp, log, wait, colours, screenshot, capture):
    def stage_count(number, output=None):
        return len(re.findall(rf"^\s*SysBeep\(\s*{number}\s*\)", log() if output is None else output,
                              re.MULTILINE))

    def stage(number, count=1):
        wait(lambda output: stage_count(number, output) >= count)
        print(f"{target}: input stage {number}", flush=True)

    def move(x, y):
        move_pointer(qmp, log, wait, x, y)

    def button(down):
        button_edge(qmp, down)

    def key(*keys):
        send_key(qmp, *keys)

    def tap(x, y):
        move(x, y)
        button(True)
        time.sleep(0.12)
        button(False)

    stage(20)
    tap(85, 95)
    stage(21)
    assert stage_count(30) == stage_count(31) == 0, "Activation generated a guest button event"
    if screenshot:
        colours((85, 95))
        shutil.copyfile(capture, screenshot)
    key("a")
    stage(40)
    key("shift", "a")
    stage(41)
    key_edge(qmp, "k", True)
    time.sleep(0.25)
    key_edge(qmp, "j", True)
    stage(71)
    key_edge(qmp, "k", False)
    key_edge(qmp, "j", False)
    key("u")
    stage(72)
    key("h")
    stage(42)
    cursor_area = tuple((x, y) for x in range(85, 101) for y in range(95, 111))
    red = (255, 0, 0)
    wait(lambda _: all(pixel == red for pixel in colours(*cursor_area).values()))
    key("s")
    stage(43)
    wait(lambda _: any(pixel != red for pixel in colours(*cursor_area).values()))
    for direction, delta in (("up", 1), ("down", -1)):
        qmp("input-send-event", events=[
            {"type": "btn", "data": {"button": f"wheel-{direction}", "down": down}}
            for down in (True, False)
        ])
        wait(lambda output: f"[wheel] EventSink dx=0 dy={delta} h=85 v=95" in output)
    tap(85, 95)
    stage(30)
    stage(31)

    # A title drag starts in the Mac window and releases over another owner.
    move(105, 53)
    button(True)
    stage(60)
    move(300, 112)
    key_edge(qmp, "ctrl", True)
    wait(lambda output: "ParaMac scene: GEM activated during capture" in output)
    drag_outline = tuple((x, y) for x in range(441, 447) for y in range(114, 157))
    wait(lambda _: any(pixel == (255, 255, 255) for pixel in colours(*drag_outline).values()))
    time.sleep(0.12)
    assert stage_count(61) == 0, "Losing keyboard focus ended the drag"
    button(False)
    stage(61)
    stage(23)
    key_edge(qmp, "ctrl", False)
    wait(lambda _: colours((370, 171))[(370, 171)] == (255, 0, 0))
    assert "ParaMac scene: GEM button" not in log(), "Drag leaked button input to GEM"
    tap(370, 171)
    stage(24, 2)
    # A short suspension can preserve the highlight. Wait for the
    # Window Manager's active title stripe before hitting the grow area.
    red_stripe = (417, 110)
    wait(lambda _: colours(red_stripe)[red_stripe] == (170, 170, 170))

    move(438, 268)
    button(True)
    stage(62)
    move(478, 302)
    grow_outline = tuple((x, y) for x in range(481, 486) for y in range(224, 266))
    wait(lambda _: any(pixel == (255, 255, 255) for pixel in colours(*grow_outline).values()))
    button(False)
    stage(63)

    key("m")
    stage(50)
    tap(380, 156)
    assert stage_count(51) == 0, "The dialog exited after a click in another window"
    tap(490, 140)
    stage(51)

    tap(245, 112)
    stage(64)
    stage(65)
    tap(200, 145)
    stage(23, 2)
    key("g")
    wait(lambda output: "ParaMac scene: GEM key 103" in output)
    gem_releases = log().count("ParaMac scene: GEM button 0")
    tap(200, 145)
    wait(lambda output: output.count("ParaMac scene: GEM button 0") > gem_releases)
    assert stage_count(40) == 1, "GEM key reached the Mac"

    tap(380, 212)
    stage(24, 3)
    blue_stripe = (395, 143)
    wait(lambda _: colours(blue_stripe)[blue_stripe] == (170, 170, 170))
    move(405, 146)
    button(True)
    stage(66)
    button(False)
    stage(67)

    # Destroy the focused surface mid-gesture. Its release belongs to the
    # retired capture, while subsequent keys must go to the native peer.
    move(470, 310)
    down = stage_count(30)
    gem_releases = log().count("ParaMac scene: GEM button 0")
    button(True)
    stage(30, down + 1)
    key("x")
    wait(lambda output: "ParaMac scene: guest exited" in output)
    button(False)
    key("v")
    wait(lambda output: "ParaMac scene: GEM key 118" in output)
    assert log().count("ParaMac scene: GEM button 0") == gem_releases
    wait(lambda output: "ParaMac scene: GEM exited" in output)
    print(f"{target}: CUIS input, modal tracking, focus and exit cleanup passed")


def verify_menus(target, qmp, log, wait, colours, screenshot, capture):
    def move(x, y):
        move_pointer(qmp, log, wait, x, y)

    def stage(number, count=1):
        wait(lambda output: len(re.findall(rf"^\s*SysBeep\(\s*{number}\s*\)", output, re.MULTILINE)) >= count)
        print(f"{target}: menu stage {number}", flush=True)

    def tap(x, y):
        move(x, y)
        button_edge(qmp, True)
        time.sleep(0.12)
        button_edge(qmp, False)

    # Sample outside either title so cursor and highlight changes do not
    # masquerade as an ownership change.
    bar = (700, 4)
    menu = (9, 23)
    stage(20)
    gem_bar = colours(bar)[bar]
    tap(85, 95)
    stage(21)
    wait(lambda _: colours(bar)[bar] != gem_bar)
    mac_bar = colours(bar)[bar]
    before = colours(menu)[menu]

    move(19, 9)
    button_edge(qmp, True)
    wait(lambda _: colours(menu)[menu] != before)
    if screenshot:
        shutil.copyfile(capture, screenshot)
    move(24, 27)
    button_edge(qmp, False)
    stage(81)
    wait(lambda _: colours(menu)[menu] == before)

    move(19, 9)
    button_edge(qmp, True)
    wait(lambda _: colours(menu)[menu] != before)
    submenu = tuple((x, y) for x in range(139, 158, 2) for y in range(32, 54, 2))
    # The Red document's title bar is behind the submenu. Require a new
    # black pixel so its existing lettering cannot satisfy the wait.
    before_submenu = colours(*submenu)
    move(45, 43)
    wait(lambda _: any(pixel == (0, 0, 0) and before_submenu[point] != pixel
                       for point, pixel in colours(*submenu).items()))
    move(162, 46)
    # The kernel pointer can reach the submenu before MenuSelect handles the
    # motion. Wait for the item's highlighted background before releasing.
    submenu_background = (140, 38)
    wait(lambda _: colours(submenu_background)[submenu_background] == (0, 0, 0))
    if screenshot:
        shutil.copyfile(capture, screenshot)
    button_edge(qmp, False)
    stage(82)
    wait(lambda _: colours(menu)[menu] == before)

    move(19, 9)
    button_edge(qmp, True)
    wait(lambda _: colours(menu)[menu] != before)
    send_key(qmp, "esc")
    stage(83)
    button_edge(qmp, False)
    wait(lambda _: colours(menu)[menu] == before)
    send_key(qmp, "alt", "o")
    stage(84)

    # A foreign display update keeps the old, shorter bar committed until
    # ParaMac can acquire the display and publish the replacement.
    move(620, 320)
    wait(lambda output: "ParaMac scene: GEM holds display" in output)
    send_key(qmp, "t")
    stage(87)
    assert "ParaMac scene: GEM released display" not in log()
    assert "ParaMac scene: menu height 26" not in log()
    qmp("input-send-event", events=[{"type": "rel", "data": {"axis": "x", "value": 1}}])
    wait(lambda output: "ParaMac scene: GEM released display" in output)
    wait(lambda output: "ParaMac scene: menu height 26" in output)
    # Use the position after the release motion for the next relative move.
    wait(lambda output: "ParaMac scene: pointer 621 320" in output)

    tap(310, 129)
    wait(lambda _: colours(bar)[bar] == gem_bar)
    tap(85, 95)
    wait(lambda _: colours(bar)[bar] == mac_bar)
    tap(310, 129)
    wait(lambda _: colours(bar)[bar] == gem_bar)
    tap(85, 95)
    wait(lambda _: colours(bar)[bar] == mac_bar)

    send_key(qmp, "w")
    stage(85)
    wait(lambda _: colours(bar)[bar] == gem_bar)
    send_key(qmp, "w")
    wait(lambda output: "ParaMac scene: windowless Mac activated" in output)
    wait(lambda _: colours(bar)[bar] == mac_bar)
    move(19, 9)
    button_edge(qmp, True)
    tall_menu = (9, 29)
    wait(lambda _: colours(tall_menu)[tall_menu] == (0, 0, 0))
    move(24, 34)
    button_edge(qmp, False)
    stage(81, 2)
    send_key(qmp, "alt", "o")
    stage(84, 2)
    send_key(qmp, "x")
    wait(lambda output: "ParaMac scene: guest exited" in output and colours(bar)[bar] == gem_bar)
    send_key(qmp, "v")
    wait(lambda output: "ParaMac scene: GEM exited" in output)
    print(f"{target}: menu tracking, cancellation and ownership verified", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGET_DRIVERS)
    parser.add_argument("kernel", type=Path)
    parser.add_argument("executor", type=Path)
    parser.add_argument("--screenshot", type=Path, help="save the interleaved scene as a PPM image")
    fixture = parser.add_mutually_exclusive_group()
    fixture.add_argument("--input", action="store_true", help="drive the interactive Toolbox fixture")
    fixture.add_argument("--menus", action="store_true", help="test the shared Macintosh and GEM menu bar")
    fixture.add_argument("--integration", action="store_true", help="test desktop launch, clipboard and quit")
    parser.add_argument("--paratos", type=Path, help="optional ParaTOS executable for the classic input test")
    parser.add_argument("--teradesk", type=Path, help="directory with the native TeraDesk program and resources")
    args = parser.parse_args()
    if args.paratos and not (args.input and args.teradesk):
        parser.error("--paratos requires --input and --teradesk")
    if args.teradesk and not (args.input or args.integration):
        parser.error("--teradesk requires --input or --integration")
    desktop = (args.paratos.resolve() if args.paratos else None,
               args.teradesk.resolve()) if args.teradesk else None

    def timeout(signum, frame):
        raise TimeoutError("Timed out waiting for the QEMU monitor")

    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(120)
    with tempfile.TemporaryDirectory(prefix="paramac-rootless-") as directory:
        run(args.target, args.kernel.resolve(), args.executor.resolve(), Path(directory),
            args.screenshot, args.input, desktop, menus=args.menus, integration=args.integration)
