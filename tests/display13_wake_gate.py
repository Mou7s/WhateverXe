#!/usr/bin/env python3
"""Production Display13 wake gate and canonical lock-order contract test.

Extracts the real production Display13WakeGateOps, Display13WakeGateGuard,
prepareDisplay13Wake, wrapAlderLakeNPowerRestore, stopDisplay13Engine, and
wrapAlderLakeNPowerOverride bodies from WhateverXe/kern_xe.cpp and executes
them under a strict lock-order, refcount, and contention harness.

Also verifies four semantic mutations (missing c.lock drop, single-shot gate
acquisition, missing BAR0 settle wait, and missing post-wait workLoop
re-validation) fail this contract.
"""
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "WhateverXe/kern_xe.cpp").read_text()


def extract_block(text: str, pattern: str) -> str:
    m = re.search(pattern, text, re.S)
    assert m is not None, f"Failed to extract pattern: {pattern}"
    return m.group(0)


HELPERS = extract_block(
    SOURCE,
    r"struct Display13WakeGateOps \{.*?static void display13WakeStatsPublish\(uint32_t \(&rec\)\[12\]\) \{.*?\n\}",
)
STOP_ENGINE = extract_block(SOURCE, r"void XE::stopDisplay13Engine\(void \*power,bool systemSuspend\) \{.*?\n\}")
POWER_OVERRIDE = extract_block(SOURCE, r"void XE::wrapAlderLakeNPowerOverride\(void \*power,bool enable\) \{.*?\n\}")
PREPARE_WAKE = extract_block(SOURCE, r"bool XE::prepareDisplay13Wake\(IOService \*fb\) \{.*?\n\}")
POWER_RESTORE = extract_block(SOURCE, r"void XE::wrapAlderLakeNPowerRestore\(void \*power,bool waking\) \{.*?\n\}")

HARNESS = r'''
#include "kern_display13_wake_gate.hpp"
#include "kern_display13_fb_memory.hpp"
#include "kern_display13_fb_irq.hpp"
#include "kern_display13_dbuf.hpp"
#include "kern_display13_clock.hpp"
#include "kern_display13_power.hpp"
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <new>
#include <vector>

using mach_vm_address_t = uintptr_t;

struct IOLock {
    int held {0};
};
static IOLock gOwnerLock;
static bool gAllowLockOrderViolation = false;
static unsigned gLockOrderViolations = 0;
static unsigned gDelayCalls = 0;
static unsigned gSleepCalls = 0;
static unsigned gPublishCalls = 0;
static uint32_t gLastWakeStats[12] {};

static void IOLockLock(IOLock *l) { assert(l && l->held == 0); l->held = 1; }
static void IOLockUnlock(IOLock *l) { assert(l && l->held == 1); l->held = 0; }

static void checkNotHoldingOwnerLock() {
    if (gOwnerLock.held != 0) {
        ++gLockOrderViolations;
        if (!gAllowLockOrderViolation) assert(false && "canonical lock order violated: c.lock held");
    }
}

static void IODelay(unsigned) { checkNotHoldingOwnerLock(); ++gDelayCalls; }
static void IOSleep(unsigned) { checkNotHoldingOwnerLock(); ++gSleepCalls; }
static void IOLog(const char *, ...) {}

struct OSMetaClass {
    size_t sz;
    size_t getClassSize() const { return sz; }
};
struct IOService {
    OSMetaClass meta {0x4B90};
    alignas(8) uint8_t storage[0x4B90] {};
    const OSMetaClass *getMetaClass() const { return &meta; }
};
struct IOWorkLoop {
    int refs {1};
    bool gateHeld {false};
    unsigned failTries {0};
    unsigned tryCalls {0};
    unsigned openCalls {0};
    bool mutateLoopOnTry {false};
    IOWorkLoop *replacementLoop {nullptr};
    void retain() { ++refs; }
    void release() { assert(refs > 0); --refs; }
};
struct IOMemoryMap {
    int refs {1};
    std::vector<uint32_t> regs = std::vector<uint32_t>(0x400000);
    unsigned invalidDriverReads {0};
    unsigned driverReads {0};
    void retain() { ++refs; }
    void release() { assert(refs > 0); --refs; }
    uintptr_t getVirtualAddress() { return reinterpret_cast<uintptr_t>(regs.data()); }
};

struct IORegistryEntry {
    static IORegistryEntry *getRegistryRoot() { static IORegistryEntry r; return &r; }
    void setProperty(const char *key, const void *data, unsigned len) {
        if (!std::strcmp(key, "WEXDisplay13WakeGate")) {
            checkNotHoldingOwnerLock();
            assert(len == sizeof(gLastWakeStats));
            std::memcpy(gLastWakeStats, data, len);
            ++gPublishCalls;
        }
    }
};

struct Display13FBBootIO {
    IOMemoryMap *map;
    bool readable(uint32_t r) const { return map && r < 0x1000000; }
    uint32_t read(uint32_t r) const {
        if (!map || r >= 0x1000000) return UINT32_MAX;
        if (r == Display13Power::Driver) {
            ++map->driverReads;
            if (map->driverReads <= map->invalidDriverReads) return UINT32_MAX;
        }
        return map->regs[r / 4];
    }
    void write(uint32_t r, uint32_t v) const { if (map && r < 0x1000000) map->regs[r / 4] = v; }
    void delayUs(unsigned) const {}
};
using Display13FBPowerIO = Display13FBBootIO;
using Display13FBDBUFIO = Display13FBBootIO;
using Display13FBClockIO = Display13FBBootIO;
struct Display13FBIRQIO {
    uintptr_t base {};
    bool readable(uint32_t) const { return true; }
    uint32_t read(uint32_t) const { return 0; }
    void write(uint32_t, uint32_t) const {}
};

namespace Display13FBTopology {
struct Wiring { bool multi {true}; };
static bool multiOutputWiring(const Wiring &w) { return w.multi; }
}

namespace TGLFBBinding {
enum class Status { None, Complete };
struct Binding { Status status {Status::None}; uint32_t ddi {0}; };
struct Path { Binding binding; };
}

namespace Display13WM {
template<class T>
static uint32_t busyPipes(const T &) { return 0; }
}

struct PipeCtx {
    IOService *memoryFramebuffer {};
    TGLFBBinding::Path powerPath;
};

struct FakeBridge {
    bool begun {true};
    bool bootAdopted {true};
    Display13Power::State state {};
    bool auxBusy() const { return false; }
    Display13Power::Result suspend(Display13FBPowerIO &) {
        Display13Power::Result r;
        state.suspended = true;
        r.status = Display13Power::Status::Complete;
        return r;
    }
};

struct Context {
    IOLock *lock {&gOwnerLock};
    void *power {};
    void *controller {};
    IOMemoryMap *map {};
    IOWorkLoop *workLoop {};
    FakeBridge bridge;
    Display13Power::Lease engine;
    Display13DBUF::State dbuf;
    Display13Clock::Readout clock;
    bool clockFaulted {false}, clockStopped {true}, engineEnabled {false};
    bool restorePending {false};
    uint64_t resumeClockHz {652800000};
    uint32_t writes {0}, firstFaultLine {0};
    PipeCtx pipe[3];
    struct { bool restorePending {false}; } tcMode[4];
    Display13Wake::Stats wakeStats {};
} display13FBPower;

struct {
    void *lock {};
    uintptr_t base {};
    unsigned handlers {0}, softwareHandlers {0};
    struct { unsigned total {0}, display {0}; } scopes;
    Display13FBIRQ::State state {};
    bool quiescing {false};
    uint32_t blockedPipes {0};
} display13FBIRQ;

static unsigned IOSimpleLockLockDisableInterrupt(void *) { return 0; }
static void IOSimpleLockUnlockEnableInterrupt(void *, unsigned) {}
static bool adlnIRQOwner(IOService *) { return true; }
static void adlnFault(bool &flag, unsigned line) { flag = true; display13FBPower.firstFaultLine = line; }
static void adlnInvalidateWM() {}
struct Display13FBClockGuard {};
static bool adlnBeginClockGuard(Display13FBClockGuard &) { return true; }
static void adlnEndClockGuard(Display13FBClockGuard &, bool) {}
static Display13Clock::Variant display13ClockVariant() { return Display13Clock::Variant::ADLP; }
static void display13FBPowerRecord(uint64_t *, unsigned, bool, const Display13Power::Result &) {}
static void adlnPublishPowerRecord(const char *, uint64_t *) {}
static bool display13RetainedEngine(bool) { return true; }
static void finishDisplay13TCShutdown(void *) {}
static void finishDisplay13PanelShutdown(void *) {}

namespace Display13FBMemory {
static unsigned boundPipe(const PipeCtx (&)[3], IOService *) { return 3; }
}

static unsigned gRestoreCalls = 0;
static bool gRestoreResult = true;
static unsigned gPortRestoreCalls = 0;
static bool gPortRestoreResult = true;
static bool gSawGateHeldInRestore = false;

struct XE {
    bool display13FBLifecycleHooksReady {true};
    Display13FBTopology::Wiring adlnOutputWiring {true};
    uintptr_t adlnWorkLoopInGate {0}, adlnWorkLoopTryClose {0}, adlnWorkLoopOpen {0};
    uintptr_t display13ShutdownPowerCaller {0};

    static bool restoreDisplay13ResourcesLocked(void *power, bool waking) {
        assert(gOwnerLock.held == 1);
        auto *loop = display13FBPower.workLoop;
        gSawGateHeldInRestore = loop && loop->gateHeld;
        ++gRestoreCalls;
        (void)power; (void)waking;
        if (gRestoreResult) {
            display13FBPower.bridge.state.suspended = false;
            display13FBPower.restorePending = false;
            display13FBPower.engineEnabled = true;
            display13FBPower.clockStopped = false;
        }
        return gRestoreResult;
    }
    static bool restoreDisplay13Ports(IOService *, unsigned = UINT32_MAX) {
        checkNotHoldingOwnerLock();
        if (display13FBPower.workLoop) assert(!display13FBPower.workLoop->gateHeld);
        ++gPortRestoreCalls;
        return gPortRestoreResult;
    }
    static void stopDisplay13Engine(void *power, bool systemSuspend);
    static void wrapAlderLakeNPowerOverride(void *power, bool enable);
    static bool prepareDisplay13Wake(IOService *fb);
    static void wrapAlderLakeNPowerRestore(void *power, bool waking);
};
static XE *callbackXE = nullptr;

static bool mockInGate(const IOWorkLoop *l) { return l && l->gateHeld; }
static bool mockTryClose(IOWorkLoop *l) {
    checkNotHoldingOwnerLock();
    assert(l);
    ++l->tryCalls;
    if (l->mutateLoopOnTry && l->tryCalls == 1) {
        display13FBPower.workLoop = l->replacementLoop;
    }
    if (l->tryCalls > l->failTries) {
        l->gateHeld = true;
        return true;
    }
    return false;
}
static void mockOpenGate(IOWorkLoop *l) {
    checkNotHoldingOwnerLock();
    assert(l && l->gateHeld);
    l->gateHeld = false;
    ++l->openCalls;
}

HELPERS
STOP_ENGINE
POWER_OVERRIDE
PREPARE_WAKE
POWER_RESTORE

struct Fixture {
    XE xe;
    IOService fb;
    alignas(8) uint8_t ctl[0x1C20] {};
    alignas(8) uint8_t power[0x80] {};
    IOWorkLoop loop;
    IOWorkLoop otherLoop;
    IOMemoryMap map;

    Fixture() {
        callbackXE = &xe;
        xe.adlnWorkLoopInGate = reinterpret_cast<uintptr_t>(mockInGate);
        xe.adlnWorkLoopTryClose = reinterpret_cast<uintptr_t>(mockTryClose);
        xe.adlnWorkLoopOpen = reinterpret_cast<uintptr_t>(mockOpenGate);

        auto *fbBytes = reinterpret_cast<uint8_t *>(&fb);
        std::memcpy(fbBytes + 0x1D0, &ctlPtr, sizeof(ctlPtr));
        uint32_t fbIdx = 0;
        std::memcpy(fbBytes + 0x1DC, &fbIdx, sizeof(fbIdx));

        void *pLoop = &loop;
        std::memcpy(ctl + 0xE00, &pLoop, sizeof(pLoop));
        void *pPower = power;
        std::memcpy(ctl + 0xC8, &pPower, sizeof(pPower));
        std::memcpy(ctl + 0xC40, &pPower, sizeof(pPower));
        void *pCtl = ctl;
        std::memcpy(power + 0x10, &pCtl, sizeof(pCtl));

        auto &c = display13FBPower;
        c.~Context();
        new (&c) Context;
        c.lock = &gOwnerLock;
        c.power = power;
        c.controller = ctl;
        c.map = &map;
        c.workLoop = &loop;
        c.bridge.begun = true;
        c.bridge.state.ready = true;
        c.bridge.state.suspended = true;
        c.bridge.state.allowed = 1;
        c.restorePending = true;
        map.regs[Display13Power::Driver / 4] = 0x3;

        gOwnerLock.held = 0;
        gLockOrderViolations = 0;
        gDelayCalls = 0;
        gSleepCalls = 0;
        gPublishCalls = 0;
        gRestoreCalls = 0;
        gRestoreResult = true;
        gPortRestoreCalls = 0;
        gPortRestoreResult = true;
        gSawGateHeldInRestore = false;
        std::memset(gLastWakeStats, 0, sizeof(gLastWakeStats));
    }

    void *ctlPtr = ctl;
};

int main() {
    // 1. prepareDisplay13Wake: contention retry succeeds (8 failed tries -> 9th succeeds).
    {
        Fixture f;
        f.loop.failTries = 8;
        const bool ok = XE::prepareDisplay13Wake(&f.fb);
        assert(ok);
        assert(gRestoreCalls == 1 && gSawGateHeldInRestore);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 1);
        assert(gLockOrderViolations == 0 && gDelayCalls == Display13Wake::DefaultFastSpins && gSleepCalls == 3);
        assert(gPublishCalls == 1 && gLastWakeStats[1] == 1 && gLastWakeStats[2] == 8 && gLastWakeStats[4] == 0);
    }

    // 2. prepareDisplay13Wake: gate timeout fails closed without leaking lock/refcount.
    {
        Fixture f;
        f.loop.failTries = 999999;
        const bool ok = XE::prepareDisplay13Wake(&f.fb);
        assert(!ok);
        assert(gRestoreCalls == 0);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 0);
        assert(gLockOrderViolations == 0);
        assert(gPublishCalls == 1 && gLastWakeStats[4] == 1 && gLastWakeStats[9] == 1 && gLastWakeStats[10] == 2);
    }

    // 3. prepareDisplay13Wake: transient BAR0 0xFFFFFFFF settles after 5 ms (outside c.lock).
    {
        Fixture f;
        f.map.invalidDriverReads = 7; // initial + post-gate + waitBarReady initial + 4 sleeps -> settles on 5th sleep
        const bool ok = XE::prepareDisplay13Wake(&f.fb);
        assert(ok);
        assert(gRestoreCalls == 1 && gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.map.refs == 1);
        assert(gLockOrderViolations == 0 && gSleepCalls == 5);
        assert(gLastWakeStats[5] == 5 && gLastWakeStats[6] == 0);
    }

    // 4. prepareDisplay13Wake: persistent BAR0 0xFFFFFFFF times out cleanly.
    {
        Fixture f;
        f.map.invalidDriverReads = 9999;
        const bool ok = XE::prepareDisplay13Wake(&f.fb);
        assert(!ok);
        assert(gRestoreCalls == 0 && gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.map.refs == 1);
        assert(gLockOrderViolations == 0);
        assert(gLastWakeStats[6] == 1 && gLastWakeStats[9] == 1 && gLastWakeStats[10] == 3);
    }

    // 5. prepareDisplay13Wake: c.workLoop mutated while c.lock dropped -> fail closed.
    {
        Fixture f;
        f.loop.mutateLoopOnTry = true;
        f.loop.replacementLoop = &f.otherLoop;
        const bool ok = XE::prepareDisplay13Wake(&f.fb);
        assert(!ok);
        assert(gRestoreCalls == 0 && gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 1);
        assert(gLastWakeStats[9] == 1 && gLastWakeStats[10] == 2 && gLastWakeStats[11] == 2);
    }

    // 6. wrapAlderLakeNPowerRestore: contention retry succeeds, gate released before restoreDisplay13Ports.
    {
        Fixture f;
        f.loop.failTries = 4;
        XE::wrapAlderLakeNPowerRestore(f.power, true);
        assert(gRestoreCalls == 1 && gSawGateHeldInRestore && gPortRestoreCalls == 1);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 1);
        assert(gLockOrderViolations == 0 && gDelayCalls == 4);
    }

    // 7. wrapAlderLakeNPowerRestore: gate timeout fails closed without calling restore or ports.
    {
        Fixture f;
        f.loop.failTries = 999999;
        XE::wrapAlderLakeNPowerRestore(f.power, false);
        assert(gRestoreCalls == 0 && gPortRestoreCalls == 0);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 0);
        assert(gLockOrderViolations == 0 && gLastWakeStats[4] == 1);
    }

    // 8. stopDisplay13Engine: acquires contended gate outside c.lock and releases cleanly.
    {
        Fixture f;
        display13FBPower.bridge.state.suspended = false;
        display13FBPower.engineEnabled = false;
        display13FBPower.clockStopped = true;
        f.loop.failTries = 3;
        XE::stopDisplay13Engine(f.power, false);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls == 1);
        assert(gLockOrderViolations == 0 && gDelayCalls == 3);
    }

    // 9. wrapAlderLakeNPowerOverride(false): acquires contended gate outside c.lock and suspends cleanly.
    {
        Fixture f;
        display13FBPower.bridge.state.suspended = false;
        display13FBPower.engineEnabled = false;
        display13FBPower.clockStopped = true;
        f.loop.failTries = 2;
        XE::wrapAlderLakeNPowerOverride(f.power, false);
        assert(gOwnerLock.held == 0 && !f.loop.gateHeld && f.loop.refs == 1 && f.loop.openCalls >= 1);
        assert(gLockOrderViolations == 0);
    }

    std::puts("PASS production display13_wake_gate: canonical lock order, bounded retries, BAR0 settle, and fail-closed re-validation");
    return 0;
}
'''


def build_and_run(prepare_src: str, expect_ok: bool, label: str) -> None:
    code = (
        HARNESS
        .replace("HELPERS", HELPERS)
        .replace("STOP_ENGINE", STOP_ENGINE)
        .replace("POWER_OVERRIDE", POWER_OVERRIDE)
        .replace("PREPARE_WAKE", prepare_src)
        .replace("POWER_RESTORE", POWER_RESTORE)
    )
    with tempfile.TemporaryDirectory(prefix="d13-wake-gate-") as d:
        p = Path(d)
        (p / "test.cpp").write_text(code)
        subprocess.run(
            [
                "clang++", "-std=c++17", "-O1", "-g",
                "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                "-I" + str(ROOT / "WhateverXe"),
                str(p / "test.cpp"), "-o", str(p / "test"),
            ],
            check=True,
        )
        proc = subprocess.run([str(p / "test")], capture_output=True, text=True)
        if expect_ok:
            assert proc.returncode == 0, f"{label} unexpectedly failed:\n{proc.stdout}\n{proc.stderr}"
            print(proc.stdout.strip())
        else:
            assert proc.returncode != 0, f"mutation '{label}' unexpectedly PASSED!"


def main() -> None:
    build_and_run(PREPARE_WAKE, True, "production")

    # Semantic mutations: each must fail the production contract.
    m1 = PREPARE_WAKE.replace("IOLockUnlock(c.lock);\n        Display13WakeGateOps", "Display13WakeGateOps", 1)
    assert m1 != PREPARE_WAKE
    build_and_run(m1, False, "missing-c-lock-drop")

    m2 = PREPARE_WAKE.replace(
        "const auto gateResult=Display13Wake::acquireGate(gateOps);",
        "const Display13Wake::GateResult gateResult{gateOps.tryCloseGate(),true,false,0};",
        1,
    )
    assert m2 != PREPARE_WAKE
    build_and_run(m2, False, "single-shot-tryCloseGate")

    m3 = PREPARE_WAKE.replace(
        "const auto barResult=Display13Wake::waitBarReady(barIO,Display13Power::Driver,driver);",
        "const Display13Wake::WaitResult barResult{false,0};",
        1,
    )
    assert m3 != PREPARE_WAKE
    build_and_run(m3, False, "missing-bar0-wait")

    m4 = PREPARE_WAKE.replace("if(c.workLoop!=loop || ", "if(false && ", 1)
    assert m4 != PREPARE_WAKE
    build_and_run(m4, False, "missing-workloop-revalidation")

    print("PASS display13_wake_gate: 4/4 semantic mutations rejected")


if __name__ == "__main__":
    main()
