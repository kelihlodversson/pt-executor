# ParaMac on MMU pTOS/m68k

The m68k host build produces a native pTOS ELF for the headless and
CUIS/CDIS frontends. It runs 68k Macintosh code through syn68k and PowerPC
code through PowerCore. Both cores share the existing translated
Macintosh address space, including its low-memory globals and Toolbox
callbacks.

Use the [host generators](ptos-m1.md#build-host-generators) and install
`ptos-sdk-m68k` and `ptos-cxx-m68k` from the
[SDK 1.0.7 release](https://github.com/kelihlodversson/pTOS-toolchain/releases/tag/v1.0.7).
Use the public headers from the revision of pTOS that CI builds.

```sh
cmake -S . -B build/ptos-m68k -G Ninja \
  -DCMAKE_TOOLCHAIN_FILE=cmake/ptos-m68k.cmake \
  -DPTOS_SDK_ROOT=/opt/ptos/m68k \
  -DPTOS_NATIVE_INCLUDE_DIR=/path/to/ptos/include \
  -DPARAMAC_HOST_TOOLS_DIR="$PWD/build/host-tools/install/bin" \
  -DFRONT_ENDS="ptos;headless"
cmake --build build/ptos-m68k --target executor-ptos executor-headless
```

CI uses QEMU `virt` with a 68040 and the `virt-m68k-desktop` kernel
configuration. The headless test launches a 68k application, checks Toolbox
calls and exit status, then launches a PowerPC PEF. The PEF checks a
big-endian memory access and calls `SysBeep` through a CFM import. The
desktop tests exercise independent Mac and GEM windows, the legacy
framebuffer, input, menus, and the native TeraDesk document association.

## Direct 68k guest execution

Direct execution of Macintosh instructions remains part of
[M9](https://github.com/kelihlodversson/pt-executor/issues/9). On MMU m68k,
pTOS `Mmap` with `MAP_FIXED_NOREPLACE` can reserve private pages in
`0x6000`–`0xffff`, below the ordinary allocation floor of `0x10000`.
OrthoTOS uses the page starting at `0x6000` for the PRG basepage at
`0x6f00` and starts TEXT at `0x7000`. Addresses below `0x6000` are
supervisor-only. [pTOS mapping ABI](https://github.com/kelihlodversson/pTOS/blob/dfe163ab26ea084eaf327545ebc10ff1e7d53280/doc/mmap.txt#L68-L81),
[OrthoTOS PRG layout](https://github.com/SapionAps/ParaTos/blob/953e9dd2a037a0c3639d16d6fe2c2f9deda5b79d/README.md#L121-L127).

ParaTOS on x32 and ARM keeps addresses below `0x10000` in a private
buffer and identity-maps ordinary guest RAM from `0x10000`. OrthoTOS on
m68k runs ordinary PRG code on the CPU and switches to Musashi on
`Super()` and `Supexec()`. Musashi resolves selected supervisor-only
addresses in guest-local storage and shares the application mappings
across the switch. [ParaTOS memory](https://github.com/SapionAps/ParaTos/blob/953e9dd2a037a0c3639d16d6fe2c2f9deda5b79d/host/ptos/memory.c),
[OrthoTOS CPU bridge](https://github.com/SapionAps/ParaTos/blob/953e9dd2a037a0c3639d16d6fe2c2f9deda5b79d/host/orthotos/virtual_cpu.c).

ParaMac can use identity mappings from `0x6000` where its guest layout
needs them. A first native execution path can enter an explicitly selected
guest routine in executable memory, share its RAM and stack with syn68k,
and use process-local `Psetunimpl` A-line dispatch for Toolbox calls. The
transition must preserve the guest registers, condition codes, stack and
continuation, including across Toolbox callbacks. [pTOS trap ABI](https://github.com/kelihlodversson/pTOS/blob/beb1cdc614ff7d2f452081badde91008623a8867/doc/psetunimpl.txt).

Classic Macintosh code can read or write globals such as `KeyMap` at
`0x174` with ordinary instructions. Those accesses have no `Super()`
boundary and do not enter the A-line handler. Code that can touch such
addresses must reach the interpreter or another translated path before
the access. ParaMac's `LM()` and both guest CPU cores must continue to
see the same low-memory backing. The current host build uses syn68k for
all 68k guest code.
