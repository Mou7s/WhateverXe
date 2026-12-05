#!/usr/bin/env python3
"""Exercise opt-in -wex-noccs installation and exact donor CCS consumers.

Expectations come from Intel Gen12/12.5 RCU_MODE (0x14800, bit 0 CCS_ENABLE,
write-mask bit 16) and the fixed TGL donor's EnableMultiContext (bit 33 of
IntelAccelerator+0x1190) producer and consumers. Without -wex-noccs the
installer performs no lookup or write and preserves native behavior. Hardware
forcewake, MMIO timing, scheduler lifecycle and live GPU stability remain
outside CPU execution.
"""
import ctypes as C
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
source = (root / 'WhateverXe/kern_xe.cpp').read_text()
installer = re.search(r'static bool installTGLNoCCS\(.*?\n}', source, re.S)[0]
assert 'const bool noCCSReady=installTGLNoCCS(patcher,currentGraphics,index,address,size,noCCSApplied);' in source
assert 'IORegistryEntry::getRegistryRoot()->setProperty("TGLNoCCSReady",noCCSApplied);' in source
assert re.search(r'tglAcceleratorReady = .*&& noCCSReady &&', source)

PINNED_DONORS = {
    '6c8ab6cce50b9529679ee4fdf5b1c37d091677d945076f41cb4b7f8196c51449',
    'b4893d74f6a52ba01bcf7c18b019445c61f39b754a7cfab62d9d97ff5b5338a0',
    'bd1a21f5e622aadabdab6441f6b5c38ed73fa3053c783fdf0fb7e4b309f273d0',
}

ENABLE_BLOCK = bytes.fromhex(
    '488d3537d60600 4c89e7 31d2 e80d0c0000 21d8 48c1e021 '
    '48b9fffffffffdffffff 49238c2490110000 4809c1 49898c2490110000'
)
RCU_MODE_BLOCK = bytes.fromhex(
    'b9fefffeff 238800480100 488b9790110000 48c1ea21 83e201 '
    '8d8c1100000100 898800480100 7414'
)
ENABLE_STRING = b'EnableMultiContext\x00'


def run_cpu_mode():
    fixture = r'''
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <string>
#include <vector>

using mach_vm_address_t = uintptr_t;
static bool optIn = false;
static unsigned argQueries = 0;
bool checkKernelArgument(const char *arg) {
    assert(!strcmp(arg, "-wex-noccs"));
    ++argQueries;
    return optIn;
}

struct KernelPatcher {
    struct KextInfo {};
    enum class Error { NoError, Failed };
    struct LookupPatch { void *info; const uint8_t *find, *replace; size_t size, count; };
    std::map<std::string, uintptr_t> symbols;
    Error error = Error::NoError;
    unsigned solves = 0, writes = 0, fail = 0;
    bool afterWrite = false;
    template<class T> T solveSymbol(size_t, const char *name, uintptr_t, size_t) {
        ++solves;
        auto it = symbols.find(name);
        if (it == symbols.end() || !it->second) { error = Error::Failed; return 0; }
        return static_cast<T>(it->second);
    }
    void clearError() { error = Error::NoError; }
    Error getError() { return error; }
    void applyLookupPatch(LookupPatch *p, uint8_t *site, size_t range) {
        ++writes;
        if (range != p->size + 1 || memcmp(site, p->find, p->size)) {
            error = Error::Failed;
            return;
        }
        if (writes != fail || afterWrite) memcpy(site, p->replace, p->size);
        if (writes == fail) error = Error::Failed;
    }
};

// INSTALLER

static std::vector<uint8_t> makeSynthetic() {
    static const uint8_t enable[] = {ENABLE_BYTES};
    static const uint8_t rcu[] = {RCU_BYTES};
    std::vector<uint8_t> mem(0x95000, 0xA5);
    memcpy(mem.data() + 0x27488, enable, sizeof(enable));
    memcpy(mem.data() + 0x28E7E, rcu, sizeof(rcu));
    memcpy(mem.data() + 0x94AC6, "EnableMultiContext", 19);
    return mem;
}

static KernelPatcher makePatcher(uintptr_t base) {
    KernelPatcher p;
    p.symbols["__ZN16IntelAccelerator19populateAccelConfigEP13IOAccelConfig"] = base + 0x270E8;
    p.symbols["__ZN16IntelAccelerator17initModeRegistersEv"] = base + 0x28E1A;
    return p;
}

int main() {
    // 1. Without -wex-noccs: complete no-op and admission stays ready, even on
    // mismatched or truncated images.
    for (int shape = 0; shape < 2; ++shape) {
        auto mem = shape == 0 ? makeSynthetic() : std::vector<uint8_t>(0x100, 0x5A);
        const auto before = mem;
        KernelPatcher p = shape == 0 ? makePatcher(reinterpret_cast<uintptr_t>(mem.data())) : KernelPatcher{};
        optIn = false; argQueries = 0;
        bool applied = true;
        const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), mem.size(), applied);
        assert(ready && !applied && argQueries == 1 && p.solves == 0 && p.writes == 0);
        assert(mem == before && p.getError() == KernelPatcher::Error::NoError);
    }

    // 2. With -wex-noccs on valid image: patches only 0x27499..0x2749A (21 D8 -> 31 C0).
    {
        auto mem = makeSynthetic();
        const auto before = mem;
        auto p = makePatcher(reinterpret_cast<uintptr_t>(mem.data()));
        optIn = true; argQueries = 0;
        bool applied = false;
        const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), mem.size(), applied);
        assert(ready && applied && argQueries == 1 && p.writes == 1 && p.getError() == KernelPatcher::Error::NoError);
        assert(mem[0x27499] == 0x31 && mem[0x2749A] == 0xC0);
        size_t diffCount = 0;
        for (size_t i = 0; i < mem.size(); ++i) {
            if (mem[i] != before[i]) {
                assert(i == 0x27499 || i == 0x2749A);
                ++diffCount;
            }
        }
        assert(diffCount == 2);
    }

    // 3. Every guarded byte flip must fail closed and leave image untouched.
    const struct { size_t offset, length; } regions[] = {
        {0x94AC6, 19}, {0x27488, 52}, {0x28E7E, 40}
    };
    unsigned flips = 0;
    for (const auto &r : regions) {
        for (size_t i = 0; i < r.length; ++i) {
            auto mem = makeSynthetic();
            mem[r.offset + i] ^= 1;
            const auto before = mem;
            auto p = makePatcher(reinterpret_cast<uintptr_t>(mem.data()));
            optIn = true;
            bool applied = true;
            const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), mem.size(), applied);
            assert(!ready && !applied && p.writes == 0 && mem == before && p.getError() == KernelPatcher::Error::NoError);
            ++flips;
        }
    }
    assert(flips == 111);

    // 4. Symbol and size guard failures must fail closed without writes.
    for (const char *sym : {
        "__ZN16IntelAccelerator19populateAccelConfigEP13IOAccelConfig",
        "__ZN16IntelAccelerator17initModeRegistersEv"
    }) {
        for (uintptr_t delta : {uintptr_t(0), uintptr_t(1)}) {
            auto mem = makeSynthetic();
            const auto before = mem;
            auto p = makePatcher(reinterpret_cast<uintptr_t>(mem.data()));
            p.symbols[sym] = delta ? (p.symbols[sym] + delta) : 0;
            optIn = true;
            bool applied = true;
            const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), mem.size(), applied);
            assert(!ready && !applied && p.writes == 0 && mem == before && p.getError() == KernelPatcher::Error::NoError);
        }
    }
    for (size_t badSize : {size_t(0), size_t(0x94AD9)}) {
        auto mem = makeSynthetic();
        const auto before = mem;
        auto p = makePatcher(reinterpret_cast<uintptr_t>(mem.data()));
        optIn = true;
        bool applied = true;
        const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), badSize, applied);
        assert(!ready && !applied && p.writes == 0 && mem == before && p.getError() == KernelPatcher::Error::NoError);
    }

    // 5. Pre-write and post-write patcher failures must preserve the entire image.
    for (bool after : {false, true}) {
        auto mem = makeSynthetic();
        const auto before = mem;
        auto p = makePatcher(reinterpret_cast<uintptr_t>(mem.data()));
        p.fail = 1;
        p.afterWrite = after;
        optIn = true;
        bool applied = true;
        const bool ready = installTGLNoCCS(p, nullptr, 0, reinterpret_cast<uintptr_t>(mem.data()), mem.size(), applied);
        assert(!ready && !applied && mem == before && p.getError() == KernelPatcher::Error::NoError);
        assert(p.writes == (after ? 2U : 1U));
    }

    printf("PASS CPU tgl_noccs: opt-in gating, %u byte guards, symbol/size guards and rollback verified\n", flips);
}
'''
    fixture = fixture.replace('ENABLE_BYTES', ','.join(str(b) for b in ENABLE_BLOCK))
    fixture = fixture.replace('RCU_BYTES', ','.join(str(b) for b in RCU_MODE_BLOCK))

    mutations = [
        ('lost_opt_in', 'if (!checkKernelArgument("-wex-noccs")) return true;', 'if (false) return true;'),
        ('wrong_patch_byte', 'patchReplace[] {0x31,0xC0}', 'patchReplace[] {0x21,0xD8}'),
        ('missing_config_symbol', 'patcher.solveSymbol<mach_vm_address_t>(index,configSymbol,address,size) != address+0x270E8 ||', 'false ||'),
        ('missing_mode_symbol', 'patcher.solveSymbol<mach_vm_address_t>(index,modeSymbol,address,size) != address+0x28E1A', 'false'),
        ('missing_string_guard', 'memcmp(reinterpret_cast<const void *>(address+0x94AC6),"EnableMultiContext",19) ||', 'false ||'),
        ('missing_rcu_guard', 'memcmp(reinterpret_cast<const void *>(address+0x28E7E),rcuModeBlock,sizeof(rcuModeBlock))', '0'),
        ('omit_rollback', 'if (!ready && !memcmp(patchSite,patchReplace,sizeof(patchReplace)))', 'if (false)'),
    ]

    with tempfile.TemporaryDirectory(prefix='tgl-noccs-cpu-') as directory:
        d = Path(directory)

        def exercise(name, body):
            cpp = d / f'{name}.cpp'
            exe = d / name
            cpp.write_text(fixture.replace('// INSTALLER', body))
            subprocess.run(
                ['clang++', '-std=c++17', '-O1', '-g', '-fsanitize=address,undefined',
                 '-fno-omit-frame-pointer', str(cpp), '-o', str(exe)],
                check=True,
            )
            return subprocess.run([str(exe)], capture_output=True, text=True)

        result = exercise('production', installer)
        if result.returncode:
            print(result.stderr, end='')
            raise SystemExit(result.returncode)
        print(result.stdout, end='')
        for name, old, new in mutations:
            assert installer.count(old) == 1, (name, 'mutation target missing or ambiguous')
            result = exercise(name, installer.replace(old, new))
            assert result.returncode != 0 and 'Assertion failed' in result.stderr, (name, result.stdout, result.stderr)
            print('DETECTED:', name)


def run_native_mode(donor_path):
    from native_macho import Image, address, get, put

    donor = Path(donor_path)
    assert hashlib.sha256(donor.read_bytes()).hexdigest() in PINNED_DONORS

    harness = r'''
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <map>
#include <string>

using mach_vm_address_t = uintptr_t;
static bool optIn = false;
static unsigned argQueries = 0;
static bool checkKernelArgument(const char *arg) {
    if (strcmp(arg, "-wex-noccs")) return false;
    ++argQueries;
    return optIn;
}

struct KernelPatcher {
    struct KextInfo {};
    enum class Error { NoError, Failed };
    struct LookupPatch { void *info; const uint8_t *find, *replace; size_t size, count; };
    std::map<std::string, uintptr_t> symbols;
    Error error = Error::NoError;
    unsigned solves = 0, writes = 0, fail = 0;
    bool afterWrite = false;
    template<class T> T solveSymbol(size_t, const char *name, uintptr_t, size_t) {
        ++solves;
        auto it = symbols.find(name);
        if (it == symbols.end() || !it->second) { error = Error::Failed; return 0; }
        return static_cast<T>(it->second);
    }
    void clearError() { error = Error::NoError; }
    Error getError() { return error; }
    void applyLookupPatch(LookupPatch *p, uint8_t *site, size_t range) {
        ++writes;
        if (range != p->size + 1 || memcmp(site, p->find, p->size)) {
            error = Error::Failed;
            return;
        }
        if (writes != fail || afterWrite) memcpy(site, p->replace, p->size);
        if (writes == fail) error = Error::Failed;
    }
};

// INSTALLER

static KernelPatcher patcher;
extern "C" void reset_symbols() { patcher.symbols.clear(); }
extern "C" void set_symbol(const char *name, uintptr_t value) { patcher.symbols[name] = value; }
extern "C" bool run_install(uintptr_t base, size_t size, bool enableOptIn, unsigned fail, bool afterWrite, bool *appliedOut, unsigned *solvesOut, unsigned *writesOut) {
    optIn = enableOptIn;
    argQueries = 0;
    patcher.solves = 0;
    patcher.writes = 0;
    patcher.fail = fail;
    patcher.afterWrite = afterWrite;
    patcher.clearError();
    bool applied = true;
    const bool ok = installTGLNoCCS(patcher, nullptr, 0, base, size, applied);
    *appliedOut = applied;
    *solvesOut = patcher.solves;
    *writesOut = patcher.writes;
    return ok && patcher.getError() == KernelPatcher::Error::NoError;
}

extern "C" __attribute__((naked)) uint64_t run_enable_multicontext(void *entry, void *accel, uint32_t propVal, uint32_t maskVal) {
    asm("pushq %rbx\n pushq %r12\n"
        "movq %rdi, %r10\n movq %rsi, %r12\n movl %edx, %eax\n movl %ecx, %ebx\n"
        "callq *%r10\n"
        "movq %rbx, %rax\n"
        "popq %r12\n popq %rbx\n retq\n");
}

extern "C" __attribute__((naked)) void run_start_engine_mask(void *entry, void *accel, void *flagsPtr) {
    asm("pushq %r13\n pushq %r14\n"
        "movq %rdi, %r10\n movq %rsi, %r13\n movq %rdx, %r14\n"
        "callq *%r10\n"
        "popq %r14\n popq %r13\n retq\n");
}

extern "C" __attribute__((naked)) void run_init_mode_rcu(void *entry, void *accel, void *mmio) {
    asm("movq %rdi, %r10\n movq %rsi, %rdi\n movq %rdx, %rax\n jmpq *%r10\n");
}

extern "C" __attribute__((naked)) uintptr_t run_new_cl_select(void *entry, void *accel) {
    asm("subq $8, %rsp\n movq %rdi, %r10\n movq %rsi, %rdi\n callq *%r10\n movq %rsi, %rax\n addq $8, %rsp\n retq\n");
}

extern "C" __attribute__((naked)) uintptr_t run_queue_compute_select(void *entry, void *accel) {
    asm("subq $8, %rsp\n movq %rdi, %r10\n movq %rsi, %rax\n callq *%r10\n movq %rcx, %rax\n addq $8, %rsp\n retq\n");
}
'''.replace('// INSTALLER', installer)

    with tempfile.TemporaryDirectory(prefix='tgl-noccs-native-') as temporary:
        directory = Path(temporary)
        (directory / 'check.cpp').write_text(harness)
        subprocess.run(
            ['clang++', '-arch', 'x86_64', '-std=c++17', '-O1', '-dynamiclib',
             str(directory / 'check.cpp'), '-o', str(directory / 'check.dylib')],
            check=True,
        )
        lib = C.CDLL(str(directory / 'check.dylib'))
        lib.reset_symbols.argtypes = []
        lib.set_symbol.argtypes = [C.c_char_p, C.c_uint64]
        lib.run_install.argtypes = [
            C.c_uint64, C.c_size_t, C.c_bool, C.c_uint, C.c_bool,
            C.POINTER(C.c_bool), C.POINTER(C.c_uint), C.POINTER(C.c_uint),
        ]
        lib.run_install.restype = C.c_bool
        lib.run_enable_multicontext.argtypes = [C.c_void_p, C.c_void_p, C.c_uint32, C.c_uint32]
        lib.run_enable_multicontext.restype = C.c_uint64
        lib.run_start_engine_mask.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
        lib.run_init_mode_rcu.argtypes = [C.c_void_p, C.c_void_p, C.c_void_p]
        lib.run_new_cl_select.argtypes = [C.c_void_p, C.c_void_p]
        lib.run_new_cl_select.restype = C.c_uint64
        lib.run_queue_compute_select.argtypes = [C.c_void_p, C.c_void_p]
        lib.run_queue_compute_select.restype = C.c_uint64

        def configured():
            image = Image(donor)
            lib.reset_symbols()
            for name, offset in image.symbols.items():
                lib.set_symbol(name.encode(), image.base + offset)
            return image

        def invoke(image, opt_in=True, size=None, fail=0, after_write=False):
            applied = C.c_bool(True)
            solves = C.c_uint(99)
            writes = C.c_uint(99)
            ok = lib.run_install(
                image.base, len(image.mem) if size is None else size,
                opt_in, fail, after_write, C.byref(applied), C.byref(solves), C.byref(writes),
            )
            return ok, applied.value, solves.value, writes.value

        # 1. Opt-in disabled leaves pinned donor untouched with zero lookups/writes.
        image = configured()
        before = image.mem[:]
        ok, applied, solves, writes = invoke(image, opt_in=False)
        assert ok and not applied and solves == 0 and writes == 0 and image.mem[:] == before

        # 2. Every guarded byte flip, missing symbol, size limit and write failure preserves donor image.
        for site, length in ((0x94AC6, 19), (0x27488, 52), (0x28E7E, 40)):
            for byte in range(length):
                image = configured()
                image.mem[site + byte] ^= 1
                before = image.mem[:]
                ok, applied, _, writes = invoke(image, opt_in=True)
                assert not ok and not applied and writes == 0 and image.mem[:] == before

        for sym in (
            b'__ZN16IntelAccelerator19populateAccelConfigEP13IOAccelConfig',
            b'__ZN16IntelAccelerator17initModeRegistersEv',
        ):
            image = configured()
            lib.set_symbol(sym, 0)
            before = image.mem[:]
            ok, applied, _, writes = invoke(image, opt_in=True)
            assert not ok and not applied and writes == 0 and image.mem[:] == before

        image = configured()
        before = image.mem[:]
        ok, applied, _, writes = invoke(image, opt_in=True, size=0x94AD9)
        assert not ok and not applied and writes == 0 and image.mem[:] == before

        for after_write in (False, True):
            image = configured()
            before = image.mem[:]
            ok, applied, _, writes = invoke(image, opt_in=True, fail=1, after_write=after_write)
            assert not ok and not applied and image.mem[:] == before
            assert writes == (2 if after_write else 1)

        print('PASS native guards, opt-in preservation and rollback on pinned donor')

        # 3. Execute real donor x86-64 producer & consumer blocks in RAM (unpatched vs patched).
        cases = 0
        for patched in (False, True):
            image = configured()
            before = image.mem[:]
            if patched:
                ok, applied, _, writes = invoke(image, opt_in=True)
                assert ok and applied and writes == 1
                changed = {i for i, (a, b) in enumerate(zip(before, image.mem[:])) if a != b}
                assert changed == {0x27499, 0x2749A}, changed
                assert image.mem[0x27499:0x2749B] == b'\x31\xc0'

            # Terminate each inspected donor block with retq after verifying guards.
            for stop in (0x274BC, 0x240F5, 0x28EBA, 0x28C1C, 0x2FDD5):
                image.mem[stop:stop + 1] = b'\xc3'

            accel = C.create_string_buffer(0x2000)
            mmio = C.create_string_buffer(0x15000)
            for prop_val in (0, 1, 0xFFFFFFFE, 0xFFFFFFFF):
                for init_flags in (
                    0,
                    1 << 33,
                    0xFFFFFFFFFFFFFFFF,
                    (1 << 34) | (1 << 63) | 0xA5A5A5A5,
                    (1 << 33) | (1 << 34) | (1 << 63) | 0x5A5A5A5A,
                ):
                    for prior_rcu in (0, 1, 0x10001, 0x00000014):
                        for wa_bit1c in (False, True):
                            for prior_ce90 in (0, 0x20):
                                C.memset(accel, 0, len(accel))
                                C.memset(mmio, 0x5A, len(mmio))
                                put(accel, 0x1190, init_flags, 'Q')
                                put(accel, 0x1300, 0x3F, 'Q')
                                put(accel, 0xFE6, (1 << 0x1C) if wa_bit1c else 0, 'I')
                                put(mmio, 0x14800, prior_rcu, 'I')
                                put(mmio, 0xCE90, prior_ce90, 'I')
                                mmio_expected = bytearray(mmio.raw)

                                # (a) populateAccelConfig EnableMultiContext bit-33 store
                                rbx_after = lib.run_enable_multicontext(
                                    image.base + 0x27499, address(accel), prop_val, 1
                                )
                                assert rbx_after == 1
                                effective = 0 if patched else (prop_val & 1)
                                expected_flags = (init_flags & ~(1 << 33)) | (effective << 33)
                                got_flags = get(accel, 0x1190, 'Q')
                                assert got_flags == expected_flags, (patched, prop_val, hex(init_flags), hex(got_flags))

                                # (b) IntelAccelerator::start clears bit 1 (CCS0) in +0x1300 iff bit 33 == 0
                                lib.run_start_engine_mask(
                                    image.base + 0x240E6, address(accel), address(accel) + 0x1190
                                )
                                assert get(accel, 0x1300, 'Q') == (0x3F if effective else 0x3D)

                                # (c) IntelAccelerator::initModeRegisters RCU_MODE (0x14800) + 0xCE90 WA
                                lib.run_init_mode_rcu(image.base + 0x28E7E, address(accel), address(mmio))
                                expected_rcu = (prior_rcu & 0xFFFEFFFE) | 0x10000 | effective
                                expected_ce90 = (prior_ce90 | 0x10001) if (effective and wa_bit1c) else prior_ce90
                                put(mmio_expected, 0x14800, expected_rcu, 'I')
                                put(mmio_expected, 0xCE90, expected_ce90, 'I')
                                assert mmio.raw == bytes(mmio_expected), (
                                    patched, effective, wa_bit1c, hex(get(mmio, 0x14800, 'I')), hex(get(mmio, 0xCE90, 'I'))
                                )

                                # (d) Compute context params: engine 0 (RCS0) when disabled, engine 1 (CCS0) when enabled
                                cl_params = lib.run_new_cl_select(image.base + 0x28C01, address(accel)) - image.base
                                q_params = lib.run_queue_compute_select(image.base + 0x2FDBA, address(accel)) - image.base
                                assert cl_params == (0xB098C if effective else 0xB0998)
                                assert q_params == (0xB0BCC if effective else 0xB0BD8)
                                assert image.mem[cl_params] == effective and image.mem[q_params] == effective
                                cases += 1

        print(f'PASS native donor execution: {cases} end-to-end EnableMultiContext -> start/RCU_MODE/compute cases')


if len(sys.argv) > 1:
    run_native_mode(sys.argv[1])
else:
    run_cpu_mode()
