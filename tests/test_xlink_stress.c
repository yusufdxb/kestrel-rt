/* Overload burst, timestamp wraparound, retired-session eviction, and boundary tests for
 * link/xlink.c (Phase 2 trust boundary). */
#include "link/xlink.h"
#include "test_util.h"

#include <string.h>

static xl_frame_t make_hello(uint32_t epoch, uint16_t session, uint32_t seq)
{
    xl_frame_t f;
    memset(&f, 0, sizeof(f));
    f.type = XL_HELLO;
    f.session = session;
    f.seq = seq;
    f.len = 8u;
    xl_put32(&f.payload[0], epoch);
    xl_put32(&f.payload[4], session);
    return f;
}

static xl_frame_t make_ping(uint16_t session, uint32_t seq)
{
    xl_frame_t f;
    memset(&f, 0, sizeof(f));
    f.type = XL_PING;
    f.session = session;
    f.seq = seq;
    f.len = 4u;
    xl_put32(&f.payload[0], seq);
    return f;
}

static void test_retired_session_ring_eviction(void)
{
    xl_rx_t r;
    uint32_t now = 1000u;
    xl_rx_init(&r, 0xCAFEBABEu, now);

    /* Open XL_RETIRED_SLOTS + 5 distinct sessions (simulating >32 ESP reboots in one RA4 epoch) */
    for (uint16_t s = 1u; s <= (uint16_t)(XL_RETIRED_SLOTS + 5u); s++) {
        now += 100u; /* plenty of token refill */
        xl_frame_t h = make_hello(0xCAFEBABEu, s, 1u);
        CHECK(xl_rx_accept(&r, &h, now) == XLR_NEW_SESSION);
        CHECK(r.session == s);
    }
    /* Current session (37) and all last 32 retired sessions (5..36) must be rejected on replay */
    for (uint16_t s = 5u; s <= (uint16_t)(XL_RETIRED_SLOTS + 5u); s++) {
        now += 100u;
        xl_frame_t h = make_hello(0xCAFEBABEu, s, 1u);
        CHECK(xl_rx_accept(&r, &h, now) == XLR_RETIRED);
    }
    /* Session 1 was evicted from the 32-slot ring (known bounded memory behavior) */
    CHECK(r.n_retired == XL_RETIRED_SLOTS + 4u);
}

static void test_ms_clock_wraparound_token_bucket(void)
{
    xl_rx_t r;
    /* Start 5 ms before 32-bit ms wrap (~49.7 days uptime) */
    uint32_t t0 = 0xFFFFFFFBu;
    xl_rx_init(&r, 0x42u, t0);
    xl_frame_t h = make_hello(0x42u, 10u, 1u);
    CHECK(xl_rx_accept(&r, &h, t0) == XLR_NEW_SESSION);

    /* Exhaust burst completely at t0 */
    uint32_t seq = 2u;
    uint32_t accepted = 0u;
    for (uint32_t i = 0u; i < XL_RATE_BURST + 5u; i++) {
        xl_frame_t p = make_ping(10u, seq);
        if (xl_rx_accept(&r, &p, t0) == XLR_ACCEPT) {
            accepted++;
            seq++;
        }
    }
    CHECK(accepted == XL_RATE_BURST - 1u);

    /* Advance 10 ms across 0xFFFFFFFF -> 0x00000005: must refill 4 tokens (400/s * 0.01 s = 4) */
    uint32_t t1 = t0 + 10u; /* wraps cleanly in uint32_t */
    uint32_t refilled_ok = 0u;
    for (uint32_t i = 0u; i < 10u; i++) {
        xl_frame_t p = make_ping(10u, seq);
        if (xl_rx_accept(&r, &p, t1) == XLR_ACCEPT) {
            refilled_ok++;
            seq++;
        }
    }
    CHECK(refilled_ok == 4u);
}

static void test_exact_sequence_jump_and_overload_burst(void)
{
    xl_rx_t r;
    uint32_t t = 500u;
    xl_rx_init(&r, 0x99u, t);
    xl_frame_t h = make_hello(0x99u, 12u, 1u);
    CHECK(xl_rx_accept(&r, &h, t) == XLR_NEW_SESSION);

    /* Exact boundary: delta == XL_MAX_SEQ_JUMP accepted, delta == XL_MAX_SEQ_JUMP + 1 rejected */
    xl_frame_t p_ok = make_ping(12u, 1u + XL_MAX_SEQ_JUMP);
    CHECK(xl_rx_accept(&r, &p_ok, t) == XLR_ACCEPT);
    xl_frame_t p_bad = make_ping(12u, r.last_seq + XL_MAX_SEQ_JUMP + 1u);
    CHECK(xl_rx_accept(&r, &p_bad, t) == XLR_JUMP);

    /* Overload burst: 10,000 valid frames encoded & fed in a single millisecond */
    xl_decoder_t dec;
    xl_decoder_init(&dec);
    uint8_t wire[64];
    uint32_t decoded = 0u, rate_rej = 0u, acc = 0u;
    uint32_t s = r.last_seq + 1u;
    for (uint32_t i = 0u; i < 10000u; i++) {
        uint8_t pl[4];
        xl_put32(pl, i);
        size_t n = xl_encode(wire, sizeof(wire), XL_PING, 12u, s, pl, 4u);
        CHECK(n == 18u);
        for (size_t b = 0u; b < n; b++) {
            if (xl_decode_byte(&dec, wire[b]) == XLD_FRAME) {
                decoded++;
                xl_verdict_t v = xl_rx_accept(&r, &dec.f, t);
                if (v == XLR_ACCEPT) {
                    acc++;
                    s++;
                } else if (v == XLR_RATE) {
                    rate_rej++;
                }
            }
        }
    }
    CHECK(decoded == 10000u);
    CHECK(acc == XL_RATE_BURST - 3u); /* 3 tokens already spent above at same ms */
    CHECK(rate_rej == 10000u - acc);
}

int main(void)
{
    test_retired_session_ring_eviction();
    test_ms_clock_wraparound_token_bucket();
    test_exact_sequence_jump_and_overload_burst();
    DONE();
    return 0;
}
