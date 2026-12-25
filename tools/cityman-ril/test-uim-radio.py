#!/usr/bin/env python3
"""Host test for the radio line of cityman-uim-bootstrap --activate-radio.

Runs the whole helper against a simulated modem and a simulated clock: the
primary subscription has to be on whenever the modem is online, also without a
card or before its PIN, or there are no emergency calls. No device access."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DRIVER = r'''
#include <setjmp.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* The helper sees these names instead of the C library's. */
#define main helper_main
#define dlopen sim_dlopen
#define dlsym sim_dlsym
#define sleep sim_sleep
#define usleep sim_usleep
#define clock_gettime sim_clock_gettime
#include "cityman-uim-bootstrap.c"
#undef main

/* ---- scenario, from the command line ---- */
static double end = 600, online_at = 20, offline_at = -1, online_again = -1;
static double pin_at = -1, restart_at = -1, ready_at = -1;
static int card, dual, refuse, lose_mask, services_late, second_card;
static uint64_t mask;

static double now;
static jmp_buf out;
static int state = -1, state2 = -1, generation, sets, gets, dms, uims, opened;
static int sub_ok_sent;

static void event(const char *what) { printf("%.2f %s mask=%llu\n", now, what, (unsigned long long)mask); }

static int online(void)
{
	if (now < online_at) return 0;
	if (offline_at >= 0 && now >= offline_at && (online_again < 0 || now < online_again)) return 0;
	return 1;
}

static int was_online;
static void tick(double dt)
{
	double before = now;
	now += dt;
	if (now >= end) longjmp(out, 1);
	if (was_online && !online() && lose_mask) mask = 0;
	was_online = online();
	if (restart_at >= 0 && before < restart_at && now >= restart_at) {
		generation++; mask = 0; event("restart");
		state = -1; sub_ok_sent = 0;
	}
	/* the card: DETECTED at 1 s, then as the helper and the user drive it */
	if (card && state < 0 && now >= 1) state = 1;
	if (second_card && state2 < 0 && now >= 1) state2 = 7;
	if (state == 2 && pin_at >= 0 && now >= pin_at) { state = 4; event("pin"); }
	if (state == 4 && sub_ok_sent && now >= ready_at) { state = 7; event("ready"); }
}

unsigned int sim_sleep(unsigned int s) { tick(s); return 0; }
int sim_usleep(useconds_t us) { tick(us / 1e6); return 0; }
int sim_clock_gettime(clockid_t id, struct timespec *ts)
{
	(void)id; ts->tv_sec = (time_t)now; ts->tv_nsec = 0; return 0;
}

int __android_log_print(int l, const char *t, const char *f, ...) { (void)l; (void)t; (void)f; return 0; }
int __system_property_get(const char *k, char *v)
{
	v[0] = 0;
	if (!strcmp(k, "ro.boot.hardware") || !strcmp(k, "ro.hardware")) strcpy(v, "talkman");
	if (dual && !strcmp(k, "persist.radio.multisim.config")) strcpy(v, "dsds");
	return (int)strlen(v);
}

/* ---- modem ---- */
struct client { char kind; int generation; };
static int obj_uim, obj_nas, obj_dms;

static int sim_init(void *object, unsigned int i, void *a, void *b, void *p, unsigned int ms, void **c)
{
	struct client *k;
	(void)i; (void)a; (void)b; (void)p;
	/* NAS and DMS may come up after UIM: the call waits for them */
	if (object != &obj_uim && now < services_late) { tick(ms / 1000.0); return -2; }
	k = calloc(1, sizeof(*k));
	k->kind = object == &obj_uim ? 'u' : object == &obj_nas ? 'n' : 'd';
	k->generation = generation;
	opened++;
	*c = k;
	return 0;
}
static int sim_release(void *c) { opened--; free(c); return 0; }

static unsigned int put(uint8_t *r, unsigned int n, unsigned int tag, const void *d, unsigned int len)
{
	r[n] = tag; r[n + 1] = len; r[n + 2] = len >> 8; memcpy(r + n + 3, d, len);
	return n + 3 + len;
}
static unsigned int put_card(uint8_t *p, int st)
{
	uint8_t head[6] = { st > 0, 0, 0, 0, 0, st > 0 };
	unsigned int n = 0;
	memcpy(p, head, 6); n = 6;
	if (st > 0) {
		uint8_t app[7] = { 2, st, st >= 4 ? 2 : 0, 0, 0, 0, 16 };
		memcpy(p + n, app, 7); n += 7;
		memset(p + n, 0xa0, 16); n += 16;
		uint8_t pin[7] = { 0, st == 2 ? 1 : st >= 4 ? 2 : 0, 3, 10, 0, 3, 10 };
		memcpy(p + n, pin, 7); n += 7;
	}
	return n;
}
static int sim_send(void *c, unsigned int msg, void *d, unsigned int len, void *resp, unsigned int size,
		    unsigned int *got, unsigned int ms)
{
	struct client *k = c;
	uint8_t *r = resp, ok[4] = { 0 }, bad[4] = { 1, 0, 94, 0 };
	const uint8_t *q = d;
	unsigned int n;
	(void)size; (void)ms;
	tick(0.005);
	if (k->generation != generation) return -2;
	n = put(r, 0, 2, ok, 4);
	if (msg == 0x002f && k->kind == 'u') {
		uint8_t p[256]; unsigned int m = 9;
		uint16_t none = 0xffff, idx = state >= 2 ? 0 : 0xffff, idx2 = state2 >= 2 ? 0x100 : 0xffff;
		uims++;
		memcpy(p, &idx, 2); memcpy(p + 2, &none, 2); memcpy(p + 4, &idx2, 2); memcpy(p + 6, &none, 2);
		p[8] = dual ? 2 : 1;
		m += put_card(p + m, state);
		if (dual) m += put_card(p + m, state2);
		n = put(r, n, 0x10, p, m);
	} else if (msg == 0x0038 && k->kind == 'u') {
		state = pin_at == -2 ? 4 : 2; event("session");
	} else if (msg == 0x0040 && k->kind == 'u') {
		if (!sub_ok_sent) { ready_at = now + 0.3; event("subscription-ok"); }
		sub_ok_sent = 1;
	} else if (msg == 0x002d && k->kind == 'd') {
		uint8_t mode = online() ? 0 : 1;
		dms++; n = put(r, n, 1, &mode, 1);
	} else if (msg == 0x005c && k->kind == 'n') {
		gets++; n = put(r, n, 0x15, &mask, 8);
	} else if (msg == 0x004b && k->kind == 'n') {
		sets++;
		if (len != 11 || q[0] != 0x14 || !online()) { event("BAD-SET"); return -1; }
		if (refuse > 0) { refuse--; n = put(r, 0, 2, bad, 4); event("refused"); }
		else { memcpy(&mask, q + 3, 8); event("line"); }
	} else {
		event("UNKNOWN"); return -1;
	}
	*got = n;
	return 0;
}

void *sim_dlopen(const char *f, int m) { (void)m; return (void *)f; }
void *sim_dlsym(void *h, const char *s)
{
	(void)h;
	if (!strcmp(s, "qmi_client_init_instance")) return (void *)sim_init;
	if (!strcmp(s, "qmi_client_send_raw_msg_sync")) return (void *)sim_send;
	if (!strcmp(s, "qmi_client_release")) return (void *)sim_release;
	if (!strcmp(s, "uim_qmi_idl_service_object_v01")) return &obj_uim;
	if (!strcmp(s, "nas_qmi_idl_service_object_v01")) return &obj_nas;
	if (!strcmp(s, "dms_qmi_idl_service_object_v01")) return &obj_dms;
	return NULL;
}

int main(int argc, char **argv)
{
	char *args[] = { "helper", "--activate-radio", NULL };
	int i;
	for (i = 1; i + 1 < argc; i += 2) {
		double v = atof(argv[i + 1]);
		const char *k = argv[i];
		if (!strcmp(k, "end")) end = v;
		else if (!strcmp(k, "online")) online_at = v;
		else if (!strcmp(k, "offline")) offline_at = v;
		else if (!strcmp(k, "online2")) online_again = v;
		else if (!strcmp(k, "pin")) pin_at = v;
		else if (!strcmp(k, "restart")) restart_at = v;
		else if (!strcmp(k, "card")) card = (int)v;
		else if (!strcmp(k, "card2")) second_card = (int)v;
		else if (!strcmp(k, "dual")) dual = (int)v;
		else if (!strcmp(k, "refuse")) refuse = (int)v;
		else if (!strcmp(k, "lose")) lose_mask = (int)v;
		else if (!strcmp(k, "late")) services_late = (int)v;
		else if (!strcmp(k, "mask")) mask = (uint64_t)v;
		else return 3;
	}
	if (!freopen("/dev/null", "w", stderr)) return 3;
	if (!setjmp(out)) {
		int ret = helper_main(2, args);
		printf("%.2f EXIT %d\n", now, ret);
	}
	printf("%.2f end mask=%llu sets=%d gets=%d dms=%d uim=%d clients=%d\n", now,
	       (unsigned long long)mask, sets, gets, dms, uims, opened);
	return 0;
}
'''


def build(work: Path, source: Path) -> Path:
    (work / "include/android").mkdir(parents=True)
    (work / "include/sys").mkdir()
    (work / "include/android/log.h").write_text(
        "#define ANDROID_LOG_INFO 4\n"
        "int __android_log_print(int, const char *, const char *, ...);\n")
    (work / "include/sys/system_properties.h").write_text(
        "#define PROP_VALUE_MAX 92\n"
        "int __system_property_get(const char *, char *);\n")
    (work / "driver.c").write_text(DRIVER)
    exe = work / "driver"
    subprocess.run(["cc", "-D_GNU_SOURCE", "-Wall", "-Wextra", "-Werror", "-Wno-pedantic",
                    "-I", str(work / "include"), "-I", str(source),
                    str(work / "driver.c"), "-o", str(exe)], check=True)
    return exe


def main():
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
    failed = 0
    with tempfile.TemporaryDirectory(prefix="cityman-uim-radio-") as temp:
        exe = build(Path(temp), source)

        def run(**scenario):
            args = [str(x) for kv in scenario.items() for x in kv]
            text = subprocess.run([str(exe), *args], capture_output=True, check=True, text=True,
                                  timeout=20).stdout
            events = [(float(l.split()[0]), l.split()[1]) for l in text.splitlines()]
            totals = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", text.splitlines()[-1])}
            return events, totals, text

        def first(events, name, after=0.0):
            return next((t for t, e in events if e == name and t >= after), None)

        def check(label, ok, text):
            nonlocal failed
            print(("PASS: " if ok else "FAIL: ") + label)
            if not ok:
                failed += 1
                print("      " + "\n      ".join(text.splitlines()[:12] + text.splitlines()[-1:]))

        ev, tot, text = run(online=20)
        t = first(ev, "line")
        check("no card: line on soon after the modem goes online", t is not None and t <= 27 and tot["mask"] == 1, text)
        check("no card: the modem is asked once, then only its mode every 10 s",
              tot["sets"] == 1 and tot["gets"] == 1 and tot["dms"] <= 70, text)

        ev, tot, text = run(card=1, pin=120, online=10)
        t = first(ev, "line")
        check("PIN not entered: line on before the PIN", t is not None and t <= 20, text)
        check("PIN entered later: the card is confirmed at once",
              first(ev, "subscription-ok") is not None and first(ev, "subscription-ok") - first(ev, "pin") < 1.0, text)
        check("PIN entered later: line still on, no second request", tot["mask"] == 1 and tot["sets"] == 1, text)
        check("PIN typed slowly: the mode is asked every 5 s, not at every turn", tot["dms"] < 60, text)

        ev, tot, text = run(card=1, pin=-2, online=0)
        ready, line = first(ev, "ready"), first(ev, "line")
        check("card without PIN: line on when the card is ready", ready is not None and line is not None and line - ready < 1.0, text)

        ev, tot, text = run(card=1, pin=-2, online=0, late=30)
        ready = first(ev, "ready")
        check("NAS and DMS late: the card does not wait for them", ready is not None and ready < 10, text)

        ev, tot, text = run(online=20, offline=100, online2=300, lose=1)
        t = first(ev, "line", 300)
        check("airplane mode off, mask lost: line on again", t is not None and t <= 312, text)

        ev, tot, text = run(online=20, offline=100, online2=300)
        check("airplane mode off, mask kept: nothing to send", tot["sets"] == 1 and tot["mask"] == 1, text)

        ev, tot, text = run(online=20, refuse=2)
        t = first(ev, "line")
        check("refused twice: line on at the third try", t is not None and t <= 60 and tot["mask"] == 1, text)

        ev, tot, text = run(online=20, refuse=99)
        check("always refused: three tries, then only observed", tot["sets"] == 3, text)

        ev, tot, text = run(online=20, restart=200)
        t = first(ev, "line", 200)
        check("modem restarted: line on again", t is not None and t <= 225 and tot["mask"] == 1, text)
        check("modem restarted: no client left behind", tot["clients"] == 3, text)

        ev, tot, text = run(card=1, pin=-2, online=5, mask=256)
        check("other bits of the mask are kept", tot["mask"] == 257, text)

        ev, tot, text = run(dual=1, card2=1, online=5)
        check("dual SIM, card in slot 2 only: only the second line", tot["mask"] == 2, text)

        ev, tot, text = run(dual=1, online=5)
        check("dual SIM without cards: primary line on", tot["mask"] == 1, text)

        bad = [l for l in text.splitlines() if "BAD-SET" in l or "UNKNOWN" in l or "EXIT" in l]
        check("no unexpected request, no exit", not bad, text)
    if failed:
        sys.exit(f"{failed} checks failed")
    print("All radio checks passed on a simulated modem.")


if __name__ == "__main__":
    main()
