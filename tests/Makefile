# Host tests for portable Kestrel components. ASan+UBSan for everything, TSan for the lock-free
# SPSC queue under real concurrency. `make -C tests` from the repo root.
CC ?= cc
ROOT := ..
CFLAGS := -std=c17 -O1 -g -Wall -Wextra -Werror -Wconversion -Wshadow -I$(ROOT) -DKESTREL_HOST_TEST
SAN := -fsanitize=address,undefined -fno-omit-frame-pointer -fno-sanitize-recover=all
BUILD := build

PORTABLE := $(ROOT)/trace/frame.c $(ROOT)/trace/crc16.c $(ROOT)/safety/crashlog/crc32.c $(ROOT)/link/xlink.c
TESTS := test_spsc test_mailbox test_frame test_crc test_timebase test_khist test_xlink \
         test_timebase_stress test_xlink_stress
KERNEL_TESTS := test_mutex_ipcp test_supervisor_stack

all: run

$(BUILD)/test_mutex_ipcp: test_mutex_ipcp.c $(ROOT)/kernel/ipc/mutex.c host_stubs/arch/armv7m/cpu.h test_util.h
	@mkdir -p $(BUILD)
	$(CC) -Ihost_stubs $(CFLAGS) $(SAN) $< $(ROOT)/kernel/ipc/mutex.c -o $@ -lpthread

$(BUILD)/test_supervisor_stack: test_supervisor_stack.c $(ROOT)/kernel/watchdog/supervisor.c $(ROOT)/safety/stack/stack.c host_stubs/arch/armv7m/cpu.h test_util.h
	@mkdir -p $(BUILD)
	$(CC) -Ihost_stubs $(CFLAGS) $(SAN) $< $(ROOT)/kernel/watchdog/supervisor.c $(ROOT)/safety/stack/stack.c -o $@ -lpthread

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
