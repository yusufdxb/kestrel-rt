#include "kernel/ipc/mailbox.h"
#include "test_util.h"

typedef struct {
    uint32_t seq;
    float v[4];
} msg_t;

static msg_t data;
static kmb_state_t state;
static const kmailbox_t mb = {&state, (volatile uint8_t *)&data, sizeof(msg_t)};

int main(void)
{
    msg_t out;
    uint32_t s;
    CHECK(kmb_read(&mb, &out, &s) == KMB_EMPTY);
    for (uint32_t i = 1; i <= 1000; i++) {
        msg_t w = {i, {(float)i, 0, 0, 0}};
        kmb_write(&mb, &w);
        CHECK(kmb_read(&mb, &out, &s) == KMB_OK);
        CHECK(out.seq == i && s == 2u * i); /* latest value only; seq even, +2 per write */
    }
    /* A writer in progress (odd seq) makes readers retry, then report BUSY: bounded, never torn. */
    atomic_store(&state.seq, atomic_load(&state.seq) + 1u);
    CHECK(kmb_read(&mb, &out, &s) == KMB_BUSY);
    CHECK(atomic_load(&state.read_retries) == KMB_MAX_RETRIES);
    CHECK(atomic_load(&state.read_busy) == 1);
    DONE();
    return 0;
}
