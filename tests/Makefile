# Host tests for portable Kestrel components. ASan+UBSan for everything, TSan for the lock-free
# SPSC queue under real concurrency. `make -C tests` from the repo root.
CC ?= cc
ROOT := ..
CFLAGS := -std=c17 -O1 -g -Wall -Wextra $(WERROR) -Wconversion -Wshadow -I$(ROOT) -DKESTREL_HOST_TEST
SAN := -fsanitize=address,undefined -fno-omit-frame-pointer -fno-sanitize-recover=all
BUILD := build
WERROR := -Werror

PORTABLE := $(ROOT)/trace/frame.c $(ROOT)/trace/crc16.c $(ROOT)/safety/crashlog/crc32.c $(ROOT)/link/xlink.c
TESTS := test_spsc test_mailbox test_frame test_crc test_timebase test_khist test_xlink \
         test_timebase_stress test_xlink_stress
KERNEL_TESTS := test_mutex_ipcp test_supervisor_stack test_timebase_hw test_task_create

all: run

# Tests that link the real kernel sources against simulated hardware (host_stubs/). ARM-only pointer
# casts in task.c need a non-PIE link so that static objects have 32-bit addresses.
KERNEL_SRC := $(addprefix $(ROOT)/,kernel/scheduler/sched.c kernel/ipc/mutex.c kernel/task/task.c \
              kernel/watchdog/supervisor.c kernel/stats.c safety/stack/stack.c) $(BUILD)/timebase_host.c
HOST_HW := host_stubs/host_hw.c host_stubs/arch/armv7m/cpu.h
# timebase.c verbatim except the one ARM asm statement, in the CPU speed diagnostic kt_diag_cpu().
$(BUILD)/timebase_host.c: $(ROOT)/kernel/time/timebase.c
	@mkdir -p $(BUILD)
	sed '/__asm volatile("mov r0/d' $< > $@
$(BUILD)/test_mutex_ipcp: SRC := $(filter %/sched.c %/mutex.c %/stats.c %/timebase_host.c,$(KERNEL_SRC))
$(BUILD)/test_supervisor_stack: SRC := $(filter %/supervisor.c %/stack.c,$(KERNEL_SRC))
$(BUILD)/test_timebase_hw: SRC := $(filter %/timebase_host.c %/stats.c,$(KERNEL_SRC))
$(BUILD)/kernel_sim $(BUILD)/test_task_create: SRC := $(KERNEL_SRC)
$(addprefix $(BUILD)/,$(KERNEL_TESTS) kernel_sim): $(BUILD)/%: %.c $(KERNEL_SRC) $(HOST_HW) test_util.h
	@mkdir -p $(BUILD)
	$(CC) -Ihost_stubs $(CFLAGS) $(SAN) -no-pie $< $(SRC) host_stubs/host_hw.c -o $@

# The same simulator with the experimental single-alarm change compiled in.
$(BUILD)/kernel_sim_single_alarm: kernel_sim.c $(KERNEL_SRC) $(HOST_HW)
	$(CC) -DKESTREL_EXP_SINGLE_ALARM -Ihost_stubs $(CFLAGS) $(SAN) -no-pie $< $(KERNEL_SRC) host_stubs/host_hw.c -o $@

$(BUILD)/%: %.c $(PORTABLE) test_util.h
	@mkdir -p $(BUILD)
	$(CC) $(CFLAGS) $(SAN) $< $(PORTABLE) -o $@ -lpthread

$(BUILD)/test_spsc_tsan: test_spsc_threads.c
	@mkdir -p $(BUILD)
	$(CC) $(CFLAGS) -fsanitize=thread $< -o $@ -lpthread

run: $(addprefix $(BUILD)/,$(TESTS) $(KERNEL_TESTS)) $(BUILD)/test_spsc_tsan
	@set -e; for t in $(TESTS) $(KERNEL_TESTS); do echo "== $$t"; ./$(BUILD)/$$t; done
	@echo "== test_spsc_tsan"
	@if command -v setarch >/dev/null 2>&1; then setarch $$(uname -m) -R ./$(BUILD)/test_spsc_tsan; else ./$(BUILD)/test_spsc_tsan; fi
	@echo "ALL HOST TESTS PASSED"

clean:
	rm -rf $(BUILD)

mutation-test:
	python3 mutate.py

.PHONY: all run clean mutation-test
