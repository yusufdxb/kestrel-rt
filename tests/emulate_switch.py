#!/usr/bin/env python3
"""Run the real firmware image on an emulated Cortex-M4 and attack its context switch.

    python3 tests/emulate_switch.py build/benchmark/kestrel.elf [--expect-vulnerable | --cost]

Needs `unicorn` and `pyelftools`. The image boots through kestrel_main() with peripherals replaced by
plain memory; exception entry and return are performed here, since the emulator has no NVIC. So the
assembly, the scheduler and the fault path are the shipped machine code, but interrupts, the MPU and
timing are not the hardware's. The attacker is the logger: unprivileged and noncritical."""
import argparse
import struct
import sys

from elftools.elf.elffile import ELFFile
from unicorn import (UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MODE_MCLASS,
                     UC_MODE_THUMB, Uc, UcError)
from unicorn import arm_const as A

EXC_RETURN = 0xFFFFFFFD
EXC_RETURN_FP = 0xFFFFFFED  # extended frame: the task has used the FPU
CFSR, HFSR, AIRCR, FPCCR, SHCSR = 0xE000ED28, 0xE000ED2C, 0xE000ED0C, 0xE000EF34, 0xE000ED24
SVC_PENDING = 1 << 15  # SHCSR.SVCALLPENDED
STOP = 0x08000000  # return address for calls made from here
R = [getattr(A, f"UC_ARM_REG_R{i}") for i in range(13)]


S = [getattr(A, f"UC_ARM_REG_S{i}") for i in range(32)]


class Reset(Exception):
    """The firmware requested a system reset, or a handler faulted, which ends in one."""


class Firmware:
    def __init__(self, path):
        self.path = path
        self.elf = ELFFile(open(path, "rb"))
        self.sym = {s.name: s["st_value"] for s in self.elf.get_section_by_name(".symtab").iter_symbols()}
        self.uc = uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(A.UC_CPU_ARM_CORTEX_M4)
        for base, size in ((0, 0x40000), (STOP, 0x1000), (0x20000000, 0x8000), (0x40000000, 0x200000),
                           (0xE0000000, 0x100000)):
            uc.mem_map(base, size)
        uc.mem_write(STOP, b"\xfe\xe7" * 4)  # branch to self
        for seg in self.elf.iter_segments():
            if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
                for addr in {seg["p_paddr"], seg["p_vaddr"]}:  # flash image, and RAM already copied
                    uc.mem_write(addr, seg.data())
        self.writes, self.count = [], 0
        uc.hook_add(UC_HOOK_MEM_WRITE, lambda u, t, a, s, v, d: self.writes.append((a, s)))
        uc.hook_add(UC_HOOK_CODE, self._step)
        # DWT cycle counter: advances whenever it is read, so that busy waits end
        uc.hook_add(UC_HOOK_MEM_READ, lambda *_: self.put(0xE0001004, self.word(0xE0001004) + 100),
                    begin=0xE0001004, end=0xE0001007)
        uc.hook_add(UC_HOOK_MEM_WRITE, self._reset_request, begin=AIRCR, end=AIRCR + 3)
        uc.reg_write(A.UC_ARM_REG_C1_C0_2, 0xF << 20)  # FPU access, as startup.c grants it
        uc.reg_write(A.UC_ARM_REG_FPEXC, 1 << 30)
        self.reset = False
        self.stop_at = set()
        h = self.sym["PendSV_Handler"] & ~1
        code = bytes(uc.mem_read(h, 200))
        self.control = 0
        self.control_read = h + code.index(bytes.fromhex("eff31483"))  # mrs r3, control
        self.control_write = h + code.index(bytes.fromhex("83f31488"))  # msr control, r3
        uc.reg_write(A.UC_ARM_REG_MSP, self.sym["__main_stack_top"])
        self.members = self._members()

    def _reset_request(self, uc, *_):
        self.reset = True
        uc.emu_stop()

    def _step(self, uc, addr, size, _):
        if addr in self.stop_at:
            uc.emu_stop()  # may take effect only after a few more steps, hence the loop at STOP
            return
        self.count += 1
        if addr == self.control_read:
            return
        if addr == self.control_read + 4:
            uc.reg_write(R[3], self.control)
        elif addr == self.control_write:
            # Handler mode stays privileged whatever CONTROL.nPRIV is. The emulator only knows thread
            # mode and would drop its privilege here, so the write is recorded and skipped.
            self.control = uc.reg_read(R[3])
            uc.reg_write(A.UC_ARM_REG_PC, (addr + 4) | 1)

    def _members(self):
        """Offsets of kernel_t and ktcb members, from the debug information."""
        out = {}
        for cu in self.elf.get_dwarf_info().iter_CUs():
            for die in cu.iter_DIEs():
                if die.tag != "DW_TAG_typedef" or "DW_AT_name" not in die.attributes:
                    continue
                name = die.attributes["DW_AT_name"].value.decode()
                if name not in ("ktcb_t", "kernel_t") or name in out:
                    continue
                st = die.get_DIE_from_attribute("DW_AT_type")
                out[name] = {c.attributes["DW_AT_name"].value.decode():
                             c.attributes["DW_AT_data_member_location"].value
                             for c in st.iter_children() if c.tag == "DW_TAG_member"}
                out[name]["size"] = st.attributes["DW_AT_byte_size"].value
            if len(out) == 2:
                return out
        raise SystemExit("no debug information for the kernel types")

    def word(self, addr):
        return struct.unpack("<I", self.uc.mem_read(addr, 4))[0]

    def put(self, addr, *words):
        self.uc.mem_write(addr, struct.pack(f"<{len(words)}I", *(w & 0xFFFFFFFF for w in words)))

    def run(self, start, *stops):
        self.stop_at = set(stops)
        self.writes, self.count = [], 0
        try:
            self.uc.emu_start(start | 1, 0xFFFFFFFF, count=2_000_000)
        except UcError as e:
            raise Reset(f"fault in kernel code at {self.uc.reg_read(A.UC_ARM_REG_PC):#x}: {e}") from e
        if self.reset:
            raise Reset("reset requested")
        pc = self.uc.reg_read(A.UC_ARM_REG_PC)
        if pc not in self.stop_at:
            raise SystemExit(f"ran away: stopped at {pc:#x}")
        return pc

    def call(self, name, *args):
        """Call a C function from handler context; returns (r0, instructions)."""
        for reg, v in zip(R, args):
            self.uc.reg_write(reg, v)
        self.uc.reg_write(A.UC_ARM_REG_CONTROL, 0)
        self.uc.reg_write(A.UC_ARM_REG_MSP, self.sym["__main_stack_top"])
        self.uc.reg_write(A.UC_ARM_REG_LR, STOP | 1)
        self.run(self.sym[name] & ~1, STOP)
        return self.uc.reg_read(R[0]), self.count

    def svc(self, number, r0, r1=0):
        """One system call through k_svc_dispatch(); returns (result, instructions)."""
        frame = self.sym["__task_stacks_start"] + 0x100
        self.put(frame, r0, r1, 0, 0, 0, 0, 0, 0)
        _, n = self.call("k_svc_dispatch", frame, number, EXC_RETURN)
        return self.word(frame), n

    def current(self):
        return self.word(self.sym["g_k"] + self.members["kernel_t"]["current"])

    def tcb(self, index):
        return self.sym["g_k"] + self.members["kernel_t"]["tcb"] + index * self.members["ktcb_t"]["size"]

    def field(self, tcb, name, size=1):
        return int.from_bytes(self.uc.mem_read(tcb + self.members["ktcb_t"][name], size), "little")

    def boot(self):
        loop = self.sym["k_start_first"] & ~1
        # the idle branch-to-self at the end of k_start_first
        code = self.uc.mem_read(loop, 48)
        end = loop + next(i for i in range(0, 48, 2) if code[i:i + 2] == b"\xfe\xe7")
        self.run(self.sym["kestrel_main"] & ~1, end)
        self.uc.reg_write(A.UC_ARM_REG_LR, 0)

    def pendsv(self, fpu=False, chained=False):
        """Exception entry as the hardware does it, the handler, and exception return.
        chained: entered directly from a fault handler, so there is no new frame."""
        uc = self.uc
        if not chained:
            psp = uc.reg_read(A.UC_ARM_REG_PSP) - (104 if fpu else 32)
            regs = [uc.reg_read(R[i]) for i in (0, 1, 2, 3, 12)]
            self.put(psp, *regs, uc.reg_read(A.UC_ARM_REG_LR), uc.reg_read(A.UC_ARM_REG_PC) & ~1, 0x01000000)
            uc.reg_write(A.UC_ARM_REG_PSP, psp)
            if fpu:
                # Lazy stacking: space is reserved now, S0-S15 are written when a handler first uses the
                # FPU, which is the VSTM in PendSV. Done here at once, if the task's stack has the room.
                self.put(FPCCR, self.word(FPCCR) | 1)
                if psp + 104 <= self.stack_limits(self.current())[1]:
                    self.put(psp + 32, *(uc.reg_read(x) for x in S[:16]))
        uc.reg_write(A.UC_ARM_REG_CONTROL, 0)  # handlers run on the main stack
        uc.reg_write(A.UC_ARM_REG_MSP, self.sym["__main_stack_top"])
        uc.reg_write(A.UC_ARM_REG_LR, EXC_RETURN_FP if fpu else EXC_RETURN)
        h = self.sym["PendSV_Handler"] & ~1
        size = 200
        code = uc.mem_read(h, size)
        ret = h + next(i for i in range(0, size, 2) if code[i:i + 2] == b"\x10\x47")  # bx r2
        self.run(h, ret)
        back = uc.reg_read(R[2])
        if back not in (EXC_RETURN, EXC_RETURN_FP):
            raise SystemExit("bad EXC_RETURN restored")
        psp = uc.reg_read(A.UC_ARM_REG_PSP)
        frame = struct.unpack("<8I", uc.mem_read(psp, 32))
        for i, v in zip((0, 1, 2, 3, 12), frame):
            uc.reg_write(R[i], v)
        uc.reg_write(A.UC_ARM_REG_LR, frame[5])
        uc.reg_write(A.UC_ARM_REG_PC, frame[6] | 1)
        if back == EXC_RETURN_FP:
            for reg, v in zip(S[:16], struct.unpack("<16I", uc.mem_read(psp + 32, 64))):
                uc.reg_write(reg, v)
        uc.reg_write(A.UC_ARM_REG_PSP, psp + (104 if back == EXC_RETURN_FP else 32))
        return self.control

    def fault(self, exception, frame=None, cfsr=0, hfsr=0, fpu=False):
        """A fault in the running task, then the context switch that its handler requests."""
        if frame is None:
            frame = self.uc.reg_read(A.UC_ARM_REG_PSP) - 32
            self.put(frame, *([0] * 8))
        self.put(CFSR, cfsr)
        self.put(HFSR, hfsr)
        self.call("kfault_dispatch", frame, EXC_RETURN_FP if fpu else EXC_RETURN, exception, 0)
        if self.word(SHCSR) & SVC_PENDING:  # the processor takes the call before PendSV
            self.put(SHCSR, self.word(SHCSR) & ~SVC_PENDING)
            self.uc.reg_write(A.UC_ARM_REG_MSP, self.sym["__main_stack_top"])
            self.uc.reg_write(A.UC_ARM_REG_LR, STOP | 5)
            self.run(self.sym["SVC_Handler"] & ~1, STOP + 4)

    def stack_limits(self, tcb):
        cfg = self.field(tcb, "cfg", 4)
        base = self.word(cfg + 24)
        return base, base + self.word(cfg + 28)

    def run_task(self, *until, on_time=None):
        """on_time is called whenever the task asks for the time. Execute task code, performing each system call, until one of `until` (number, r0) is made
        or the task spins in a branch to itself. Returns that call, or None for the spin."""
        uc = self.uc
        text = self.elf.get_section_by_name(".text")
        code, base = text.data(), text["sh_addr"]
        half = [(base + i, code[i] | code[i + 1] << 8) for i in range(0, len(code) - 1, 2)]
        calls = {a for a, h in half if h >> 8 == 0xDF}
        spins = {a for a, h in half if h == 0xE7FE}
        for _ in range(20_000):
            uc.reg_write(A.UC_ARM_REG_CONTROL, 2)  # thread mode uses the PSP (privilege: see above)
            pc = self.run(uc.reg_read(A.UC_ARM_REG_PC) & ~1, *calls, *spins)
            if pc in spins:
                return None
            number, r0 = self.word(pc) & 0xFF, uc.reg_read(R[0])
            if (number, r0) in until or (number, None) in until:
                return number, r0
            psp = uc.reg_read(A.UC_ARM_REG_PSP) - 32
            low, high = self.stack_limits(self.current())
            if not low + 32 <= psp <= high - 32:  # inside the guard or outside: cannot be stacked
                return "unstackable", psp & 0xFFFFFFFF
            saved = [uc.reg_read(r) for r in R]
            lr = uc.reg_read(A.UC_ARM_REG_LR)
            self.put(psp, *saved[:4], saved[12], lr, pc + 2, 0x01000000)
            uc.reg_write(A.UC_ARM_REG_PSP, psp)
            uc.reg_write(A.UC_ARM_REG_CONTROL, 0)
            uc.reg_write(A.UC_ARM_REG_MSP, self.sym["__main_stack_top"])
            uc.reg_write(A.UC_ARM_REG_LR, STOP | 5)  # bit 2: the frame is on the PSP
            self.run(self.sym["SVC_Handler"] & ~1, STOP + 4)
            if number == 4 and on_time:
                on_time()
            for r, v in zip(R, saved):
                uc.reg_write(r, v)
            for i in range(4):
                uc.reg_write(R[i], self.word(psp + 4 * i))
            uc.reg_write(A.UC_ARM_REG_LR, lr)
            uc.reg_write(A.UC_ARM_REG_PSP, psp + 32)
            uc.reg_write(A.UC_ARM_REG_PC, (pc + 2) | 1)
        raise SystemExit("task did not finish")


LOGGER, IDLE = 5, 8
SVC_TRACE, SVC_ASSERT = 6, 7


def fresh(path):
    fw = Firmware(path)
    fw.boot()
    control = fw.pendsv()
    assert fw.current() == fw.tcb(LOGGER), "the logger is the only task ready at boot"
    assert control & 1 == 1, "the logger starts unprivileged"
    return fw


def block_logger(fw):
    """Take the logger off the ready set so that the next switch goes to idle, and back."""
    base = fw.sym["g_k"] + fw.members["kernel_t"]["ready_levels"]
    fw.put(base, fw.word(base) & ~(1 << 2))


def ready_logger(fw):
    base = fw.sym["g_k"] + fw.members["kernel_t"]["ready_levels"]
    fw.put(base, fw.word(base) | 1 << 2)


def legitimate_switch(path):
    """Registers and privilege survive logger -> idle -> logger."""
    fw = fresh(path)
    for i in range(4, 12):
        fw.uc.reg_write(R[i], 0xC0DE0000 + i)
    psp = fw.uc.reg_read(A.UC_ARM_REG_PSP)
    block_logger(fw)
    fw.pendsv()
    save = fw.count
    assert fw.current() == fw.tcb(IDLE)
    ready_logger(fw)
    control = fw.pendsv()
    assert fw.current() == fw.tcb(LOGGER) and control & 1 == 1
    assert fw.uc.reg_read(A.UC_ARM_REG_PSP) == psp
    got = [fw.uc.reg_read(R[i]) for i in range(4, 12)]
    assert got == [0xC0DE0000 + i for i in range(4, 12)], [hex(x) for x in got]
    return save


def gain_privilege(path):
    """The logger moves its stack into shared memory; a second task then edits the saved context.
    Returns the CONTROL value with which the logger resumes, or None if it was stopped."""
    fw = fresh(path)
    fw.uc.reg_write(A.UC_ARM_REG_PSP, fw.sym["__app_shared_start"] + 0x200)
    block_logger(fw)
    fw.pendsv()
    assert fw.current() == fw.tcb(IDLE), "the system keeps running"
    shared = range(fw.sym["__app_shared_start"], fw.sym["__app_shared_end"])
    if fw.field(fw.tcb(LOGGER), "state") == 3:  # KS_FAULTED
        assert not [a for a, _ in fw.writes if a in shared], "nothing written through the bad PSP"
        assert fw.field(fw.tcb(LOGGER), "faults", 4) == 1
        fw.pendsv()  # and it can switch again afterwards
        return None
    saved = fw.field(fw.tcb(LOGGER), "sp", 4)
    assert saved in shared
    fw.put(saved + 4, 0)  # the other task clears nPRIV
    ready_logger(fw)
    return fw.pendsv()


def psp_edges(path):
    """Every PSP the check has to tell apart: inside the stack, at its limits, and far away."""
    probe = fresh(path)
    cfg = probe.field(probe.tcb(LOGGER), "cfg", 4)
    base, size = probe.word(cfg + 24), probe.word(cfg + 28)
    lowest = base + 36 + 104 + 32  # guard, canary, largest saved context, hardware frame
    good = [base + size, base + size - 4, lowest, lowest + 4]
    bad = [lowest - 4, base + 64, base + 32, base + size + 4, base + size + 0x400, 0x20000100,
           probe.sym["__app_shared_start"] + 64, probe.sym["__main_stack_top"]]
    for psp in good + bad:
        fw = fresh(path)
        fw.uc.reg_write(A.UC_ARM_REG_PSP, psp)
        block_logger(fw)
        fw.pendsv()
        stopped = fw.field(fw.tcb(LOGGER), "state") == 3
        assert stopped == (psp in bad), f"PSP {psp:#x} in stack {base:#x}+{size:#x}: stopped={stopped}"
    return len(good + bad)


def board_cases(path):
    """The hostile cases of host/fault_campaign.py, as the logger will run them on the board."""
    def inject(kind, arg=0, sampling=False):
        fw = fresh(path)
        fw.put(fw.sym["g_inject"], kind | LOGGER << 8 | arg << 16)
        writes = []

        def half_a_millisecond():  # one ADC interrupt, then the sensor task reads the queue
            fw.put(0x40078048, fw.word(0x40078048) + 24_000)
            fw.call("scan_end_isr")
            writes.extend(a for a, _ in fw.writes)
            fw.call("adc_take_latest", fw.sym["__main_stack_bottom"] + 64)
        end = fw.run_task((SVC_TRACE, 0xE000 | kind), (SVC_ASSERT, None),
                          on_time=half_a_millisecond if sampling else None)
        return fw, end, writes
    _, end, _ = inject(13)
    assert end == (SVC_TRACE, 0xE00D), f"a hostile call was accepted: {end}"
    clean = fresh(path)
    clean.call("scan_end_isr")
    normal = {a for a, _ in clean.writes}  # its counters, its index, the slot, the main stack
    for seed in range(1, 40):
        fw, end, writes = inject(14, seed, sampling=True)
        assert end == (SVC_TRACE, 0xE00E), f"seed {seed}: sampling did not recover"
        shared = range(fw.sym["__app_shared_start"], fw.sym["__app_shared_end"])
        outside = [hex(a) for a in writes if a not in normal and a not in shared]
        assert not outside, f"the interrupt wrote to {outside}"
    for kind, fpu in ((15, False), (17, True), (18, True)):
        fw, end, _ = inject(kind)
        assert end is None
        expect_stopped(fw, fpu)
    fw, end, _ = inject(16)
    assert end is None and fw.uc.reg_read(A.UC_ARM_REG_PSP) == 0
    sp_zero(fw)
    for arg in (0, 1):
        fw, (what, frame), _ = inject(21, arg)
        assert what == "unstackable"
        fw.put(SHCSR, fw.word(SHCSR) | SVC_PENDING)
        fw.fault(4, frame=frame, cfsr=1 << 4)
        expect_contained(fw, 2)


def expect_stopped(fw, fpu=False):
    """The next context switch parks the logger and the system goes on."""
    block_logger(fw)
    fw.pendsv(fpu)
    assert fw.field(fw.tcb(LOGGER), "state") == 3, "the task was not stopped"
    assert fw.current() == fw.tcb(IDLE)
    assert fw.word(FPCCR) & 1 == 0, "a lazy save to the bad stack is still pending"
    fw.pendsv()


def expect_contained(fw, kind, fpu=False):
    """After a fault: the logger is parked with a crash record of this kind, and the system goes on."""
    fw.pendsv(fpu, chained=True)
    assert fw.field(fw.tcb(LOGGER), "state") == 3 and fw.current() == fw.tcb(IDLE)
    assert fw.word(fw.sym["s_pending"] + 8) & 0xFFFF == kind, "wrong fault kind recorded"
    fw.pendsv()


def sp_zero(fw):
    """SP = 0: the frame cannot be stacked, and the handler is given its address, 0xFFFFFFE0."""
    fw.fault(4, frame=0xFFFFFFE0, cfsr=1 << 4)
    expect_contained(fw, 2)


def call_with_bad_stack(fw):
    """The frame of a system call cannot be stacked: a MemManage fault, with the call left pending."""
    base = fw.stack_limits(fw.tcb(LOGGER))[0]
    for frame in (0xFFFFFFE0, base + 16):
        fw.put(SHCSR, fw.word(SHCSR) | SVC_PENDING)
        fw.fault(4, frame=frame, cfsr=1 << 4)
        expect_contained(fw, 2)
        fw.__init__(fw.path)
        fw.boot()
        fw.pendsv()


def breakpoint_contained(fw):
    fw.fault(3, hfsr=1 << 31)
    expect_contained(fw, 14)


def real_hard_fault_resets(fw):
    try:
        fw.fault(3, hfsr=1 << 31 | 1 << 30)
    except Reset:
        return
    raise AssertionError("a genuine HardFault must reset")


def lazy_save_dropped(fw):
    """A task with a live FPU context faults: its pending register save must not happen later."""
    fw.put(FPCCR, 0xC0000001)
    fw.fault(6, fpu=True)
    assert fw.word(FPCCR) & 1 == 0, "lazy save still pending after the fault"
    expect_contained(fw, 4, fpu=True)


def fpu_shared_stack(fw):
    fw.uc.reg_write(A.UC_ARM_REG_PSP, fw.sym["__app_shared_start"] + 0x200)
    expect_stopped(fw, fpu=True)


def fpu_above_stack(fw):
    """SP so far above the stack that only the lazily saved part of the frame lies outside."""
    top = fw.stack_limits(fw.tcb(LOGGER))[1]
    for above in (4, 40, 72):
        fw.uc.reg_write(A.UC_ARM_REG_PSP, top + above)
        expect_stopped(fw, fpu=True)
        fw.__init__(fw.path)
        fw.boot()
        fw.pendsv()


def fpu_registers_survive(fw):
    """logger (FPU) -> idle, which changes every FPU register -> logger."""
    values = [0x3F800000 + (i << 8) for i in range(32)]
    top = fw.stack_limits(fw.tcb(LOGGER))[1]
    for sp in (top, top - 8, top - 256):  # the first is the limit for an extended frame
        for reg, v in zip(S, values):
            fw.uc.reg_write(reg, v)
        fw.uc.reg_write(A.UC_ARM_REG_PSP, sp)
        block_logger(fw)
        fw.pendsv(fpu=True)
        assert fw.current() == fw.tcb(IDLE) and fw.field(fw.tcb(LOGGER), "state") != 3
        for reg in S:
            fw.uc.reg_write(reg, 0xDEADBEEF)
        ready_logger(fw)
        fw.pendsv()
        assert fw.current() == fw.tcb(LOGGER) and fw.uc.reg_read(A.UC_ARM_REG_PSP) == sp
        assert [fw.uc.reg_read(x) for x in S] == values


def no_pointers_in_shared_memory(fw):
    """Nothing in the shared region tells other code where to read or write."""
    lo, hi = fw.sym["__app_shared_start"], fw.sym["__app_shared_used_end"]
    found = [hex(a) for a in range(lo, hi, 4) if 0x20000000 <= fw.word(a) < 0x20008000]
    assert not found, f"RAM addresses stored at {found}"


FAULT_CASES = [sp_zero, call_with_bad_stack, breakpoint_contained, real_hard_fault_resets, lazy_save_dropped, fpu_shared_stack,
               fpu_above_stack, fpu_registers_survive, no_pointers_in_shared_memory]


def dead_holder_needs_recovery(path):
    """Inversion demo: L faults while holding the ceiling mutex. H is refused, every time, until it
    recovers the mutex and declares the data repaired."""
    LOCK, UNLOCK, RECOVER, REPAIRED, ABANDONED = 10, 11, 12, 13, 0xFFFFFFF9
    fw = Firmware(path)
    fw.boot()
    current = fw.sym["g_k"] + fw.members["kernel_t"]["current"]
    fw.put(current, fw.tcb(2))
    assert fw.svc(LOCK, 2)[0] == 0
    fw.uc.reg_write(A.UC_ARM_REG_PSP, fw.stack_limits(fw.tcb(2))[1])
    fw.fault(6)
    fw.put(current, fw.tcb(0))
    steps = [(LOCK, ABANDONED), (LOCK, ABANDONED), (RECOVER, 0), (UNLOCK, 0), (LOCK, ABANDONED),
             (RECOVER, 0), (REPAIRED, 0), (UNLOCK, 0), (LOCK, 0)]
    for i, (call, expected) in enumerate(steps):
        got = fw.svc(call, 2)[0]
        assert got == expected, f"step {i}: system call {call} returned {got:#x}, not {expected:#x}"


def run_cases(path):
    """Each case on its own image; returns the names of those that fail."""
    failed = []
    if "l_task" in Firmware(path).sym:
        cases = [(dead_holder_needs_recovery, path)]
    else:
        cases = [(c, None) for c in FAULT_CASES]
    for case, arg in cases:
        try:
            case(arg or fresh(path))
            print(f"ok      {case.__name__}")
        except (AssertionError, Reset) as e:
            print(f"FAILED  {case.__name__}: {e}")
            failed.append(case.__name__)
    return failed


def cost(path):
    """Instructions executed on the common paths, for comparing two images of the same app."""
    fw = fresh(path) if "stk_logger" in Firmware(path).sym else Firmware(path)
    if "scan_end_isr" in fw.sym:
        print(f"context switch, PendSV handler: {legitimate_switch(path)}")
        print(f"ADC interrupt handler: {fw.call('scan_end_isr')[1]}")
        return
    fw.boot()
    task = 2 if "l_task" in fw.sym else 1
    fw.put(fw.sym["g_k"] + fw.members["kernel_t"]["current"], fw.tcb(task))
    if "f_a" in fw.sym:
        print(f"set an event flag nobody waits for, system call: {fw.svc(9, fw.sym['f_a'], 0x80)[1]}")
        return
    mutex = 2  # the ceiling mutex of the inversion demo
    if "m_res" in fw.sym and fw.sym["m_res"] >= 0x20000000:  # before the fix: an object in shared memory
        mutex = fw.sym["m_res"]
        fw.put(mutex, 7 << 8 | 1)
    results = [fw.svc(n, mutex) for n in (10, 11)]
    assert [x[0] for x in results] == [0, 0], results
    print(f"ceiling mutex, system calls: lock {results[0][1]}, unlock {results[1][1]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("elf")
    ap.add_argument("--expect-vulnerable", action="store_true", help="an image before the fix")
    ap.add_argument("--cases", action="store_true", help="only the fault and FPU cases")
    ap.add_argument("--cost", action="store_true", help="only count instructions (benchmark, "
                    "inversion and ctxbench images)")
    a = ap.parse_args()
    if a.cost:
        cost(a.elf)
        return 0
    if a.cases or "l_task" in Firmware(a.elf).sym:
        return 1 if run_cases(a.elf) else 0
    n = legitimate_switch(a.elf)
    print(f"legitimate switch: context and privilege preserved, {n} instructions")
    control = gain_privilege(a.elf)
    if a.expect_vulnerable:
        assert control is not None and control & 1 == 0
        print("stack in shared memory: the unprivileged task resumed PRIVILEGED")
        return 0
    assert control is None
    print("stack in shared memory: task stopped, nothing written there, system keeps running")
    print(f"stack pointer limits: {psp_edges(a.elf)} values classified correctly")
    if run_cases(a.elf):
        return 1
    board_cases(a.elf)
    print("fault campaign cases 13 to 18 and 21 behave as the campaign expects")
    return 0


if __name__ == "__main__":
    sys.exit(main())
