// kwin-input: inject pointer and keyboard input into KWin through the
// org_kde_kwin_fake_input Wayland protocol (plasma-wayland-protocols).
//
// This is the Wayland replacement for xdotool. KWin accepts fake input from
// any client because upstream's session sets KWIN_WAYLAND_NO_PERMISSION_CHECKS=1.
//
// usage: kwin-input COMMAND [ARGS] [COMMAND [ARGS] ...]
//   abs X Y          move pointer to absolute (global, logical) coordinates
//   rel DX DY        relative pointer motion
//   btn B 1|0        press/release button B (left|right|middle|<evdev code>)
//   click B N        N clicks of button B
//   axis v|h VALUE   scroll; 15 = one wheel notch, positive = down/right
//   key CODE 1|0     press/release evdev keycode CODE
//   tap CODE         press+release evdev keycode CODE
//   text STRING      type UTF-8 text. Uses keysyms (protocol v6), so it is
//                    layout-independent and handles non-ASCII; falls back to
//                    US-layout keycodes for ASCII on older KWin.
//   sleep MS         pause
//   size             print "WIDTH HEIGHT" of the first output
//   pos              print the last pointer position kwin-input set
// The last pointer position is kept in $XDG_RUNTIME_DIR/kwin-input.pos
// (fake input cannot query the cursor).
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>

#include "fake-input-client-protocol.h"

#define BTN_LEFT 0x110
#define BTN_RIGHT 0x111
#define BTN_MIDDLE 0x112
#define KEY_LEFTSHIFT 42

static struct org_kde_kwin_fake_input *fi;
static uint32_t fi_ver;
static struct wl_output *output;
static int out_w = -1, out_h = -1;
static double px, py;  // last known pointer position

static void out_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph,
			 int32_t sp, const char *make, const char *model, int32_t t) {}
static void out_mode(void *d, struct wl_output *o, uint32_t flags, int32_t w, int32_t h, int32_t r)
{
	if (flags & WL_OUTPUT_MODE_CURRENT) {
		out_w = w;
		out_h = h;
	}
}
static void out_done(void *d, struct wl_output *o) {}
static void out_scale(void *d, struct wl_output *o, int32_t f) {}
static const struct wl_output_listener out_listener = {
	.geometry = out_geometry, .mode = out_mode, .done = out_done, .scale = out_scale,
};

static void reg_global(void *d, struct wl_registry *r, uint32_t name, const char *iface, uint32_t ver)
{
	if (!strcmp(iface, org_kde_kwin_fake_input_interface.name)) {
		uint32_t max = (uint32_t)org_kde_kwin_fake_input_interface.version;
		fi_ver = ver < max ? ver : max;
		fi = wl_registry_bind(r, name, &org_kde_kwin_fake_input_interface, fi_ver);
	} else if (!strcmp(iface, wl_output_interface.name) && !output) {
		output = wl_registry_bind(r, name, &wl_output_interface, 2);
		wl_output_add_listener(output, &out_listener, NULL);
	}
}
static void reg_remove(void *d, struct wl_registry *r, uint32_t name) {}
static const struct wl_registry_listener reg_listener = { reg_global, reg_remove };

static uint32_t button_code(const char *s)
{
	if (!strcmp(s, "left") || !strcmp(s, "1"))
		return BTN_LEFT;
	if (!strcmp(s, "right") || !strcmp(s, "3"))
		return BTN_RIGHT;
	if (!strcmp(s, "middle") || !strcmp(s, "2"))
		return BTN_MIDDLE;
	return (uint32_t)strtoul(s, NULL, 0);
}

// US-layout keycodes for printable ASCII (index = char - 0x20): code | 0x100 if shift needed.
static const uint16_t ascii_keys[95] = {
	57, 2 | 0x100, 40 | 0x100, 4 | 0x100, 5 | 0x100, 6 | 0x100, 8 | 0x100, 40,     // space ! " # $ % & '
	10 | 0x100, 11 | 0x100, 9 | 0x100, 13 | 0x100, 51, 12, 52, 53,              // ( ) * + , - . /
	11, 2, 3, 4, 5, 6, 7, 8, 9, 10,                                             // 0-9
	39 | 0x100, 39, 51 | 0x100, 13, 52 | 0x100, 53 | 0x100, 3 | 0x100,          // : ; < = > ? @
	30 | 0x100, 48 | 0x100, 46 | 0x100, 32 | 0x100, 18 | 0x100, 33 | 0x100, 34 | 0x100, 35 | 0x100,
	23 | 0x100, 36 | 0x100, 37 | 0x100, 38 | 0x100, 50 | 0x100, 49 | 0x100, 24 | 0x100, 25 | 0x100,
	16 | 0x100, 19 | 0x100, 31 | 0x100, 20 | 0x100, 22 | 0x100, 47 | 0x100, 17 | 0x100, 45 | 0x100,
	21 | 0x100, 44 | 0x100,                                                     // A-Z
	26, 43, 27, 7 | 0x100, 12 | 0x100, 41,                                      // [ \ ] ^ _ `
	30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45,
	21, 44,                                                                     // a-z
	26 | 0x100, 43 | 0x100, 27 | 0x100, 41 | 0x100,                             // { | } ~
};

static void key(uint32_t code, uint32_t state)
{
	org_kde_kwin_fake_input_keyboard_key(fi, code, state);
}

static void sym(uint32_t keysym, uint32_t state)
{
	org_kde_kwin_fake_input_keyboard_keysym(fi, keysym, state);
}

static int type_text(struct wl_display *dpy, const char *s)
{
	const unsigned char *p = (const unsigned char *)s;

	while (*p) {
		uint32_t cp;
		int n;

		if (*p < 0x80) { cp = *p; n = 1; }
		else if ((*p & 0xe0) == 0xc0) { cp = *p & 0x1f; n = 2; }
		else if ((*p & 0xf0) == 0xe0) { cp = *p & 0x0f; n = 3; }
		else { cp = *p & 0x07; n = 4; }
		for (int i = 1; i < n; i++) {
			if ((p[i] & 0xc0) != 0x80)
				return -1;
			cp = (cp << 6) | (p[i] & 0x3f);
		}
		p += n;

		if (fi_ver >= 6) {
			// X keysyms: Latin-1 printable map 1:1, Return/Tab are function keysyms, everything
			// else uses the Unicode keysym range.
			uint32_t ks = cp == '\n' ? 0xff0d : cp == '\t' ? 0xff09 :
				      (cp >= 0x20 && cp <= 0x7e) || (cp >= 0xa0 && cp <= 0xff) ? cp : 0x01000000 | cp;
			sym(ks, 1);
			sym(ks, 0);
		} else if (cp == '\n' || cp == '\t') {
			key(cp == '\n' ? 28 : 15, 1);
			key(cp == '\n' ? 28 : 15, 0);
		} else if (cp >= 0x20 && cp <= 0x7e) {
			uint16_t k = ascii_keys[cp - 0x20];
			if (k & 0x100)
				key(KEY_LEFTSHIFT, 1);
			key(k & 0xff, 1);
			key(k & 0xff, 0);
			if (k & 0x100)
				key(KEY_LEFTSHIFT, 0);
		} else {
			fprintf(stderr, "kwin-input: U+%04X needs fake_input v6 (have v%u), skipped\n", cp, fi_ver);
		}
		wl_display_flush(dpy);
	}
	return 0;
}

static void pos_path(char *buf, size_t n)
{
	const char *rt = getenv("XDG_RUNTIME_DIR");
	snprintf(buf, n, "%s/kwin-input.pos", rt ? rt : "/tmp");
}

int main(int argc, char **argv)
{
	struct wl_display *dpy;
	struct wl_registry *reg;
	char path[512];
	FILE *f;
	int moved = 0;

	if (argc < 2) {
		fprintf(stderr, "usage: %s COMMAND [ARGS] ... (see source header)\n", argv[0]);
		return 2;
	}
	pos_path(path, sizeof path);
	if ((f = fopen(path, "r"))) {
		if (fscanf(f, "%lf %lf", &px, &py) != 2)
			px = py = 0;
		fclose(f);
	}
	if (!strcmp(argv[1], "pos")) {
		printf("%.0f %.0f\n", px, py);
		return 0;
	}
	dpy = wl_display_connect(NULL);
	if (!dpy) {
		fprintf(stderr, "kwin-input: cannot connect to WAYLAND_DISPLAY=%s\n", getenv("WAYLAND_DISPLAY"));
		return 1;
	}
	reg = wl_display_get_registry(dpy);
	wl_registry_add_listener(reg, &reg_listener, NULL);
	wl_display_roundtrip(dpy);
	wl_display_roundtrip(dpy);  // wl_output mode events
	if (!fi) {
		fprintf(stderr, "kwin-input: compositor has no org_kde_kwin_fake_input\n");
		return 1;
	}
	org_kde_kwin_fake_input_authenticate(fi, "kwin-input", "agent input");

	for (int i = 1; i < argc; i++) {
		const char *c = argv[i];
#define NEED(k) do { if (i + (k) >= argc) { fprintf(stderr, "kwin-input: %s needs %d args\n", c, k); return 2; } } while (0)
		if (!strcmp(c, "abs")) {
			NEED(2);
			px = atof(argv[++i]);
			py = atof(argv[++i]);
			org_kde_kwin_fake_input_pointer_motion_absolute(fi, wl_fixed_from_double(px), wl_fixed_from_double(py));
			moved = 1;
		} else if (!strcmp(c, "rel")) {
			NEED(2);
			double dx = atof(argv[++i]), dy = atof(argv[++i]);
			org_kde_kwin_fake_input_pointer_motion(fi, wl_fixed_from_double(dx), wl_fixed_from_double(dy));
			px += dx;
			py += dy;
			moved = 1;
		} else if (!strcmp(c, "btn")) {
			NEED(2);
			uint32_t b = button_code(argv[++i]);
			org_kde_kwin_fake_input_button(fi, b, (uint32_t)atoi(argv[++i]));
		} else if (!strcmp(c, "click")) {
			NEED(2);
			uint32_t b = button_code(argv[++i]);
			int n = atoi(argv[++i]);
			for (int k = 0; k < n; k++) {
				org_kde_kwin_fake_input_button(fi, b, 1);
				org_kde_kwin_fake_input_button(fi, b, 0);
				wl_display_flush(dpy);
				if (k + 1 < n)
					nanosleep(&(struct timespec){ 0, 60 * 1000000L }, NULL);  // within double-click time
			}
		} else if (!strcmp(c, "axis")) {
			NEED(2);
			uint32_t a = argv[++i][0] == 'h' ? 1 : 0;
			org_kde_kwin_fake_input_axis(fi, a, wl_fixed_from_double(atof(argv[++i])));
		} else if (!strcmp(c, "key")) {
			NEED(2);
			uint32_t code = (uint32_t)strtoul(argv[++i], NULL, 0);
			key(code, (uint32_t)atoi(argv[++i]));
		} else if (!strcmp(c, "tap")) {
			NEED(1);
			uint32_t code = (uint32_t)strtoul(argv[++i], NULL, 0);
			key(code, 1);
			key(code, 0);
		} else if (!strcmp(c, "text")) {
			NEED(1);
			if (type_text(dpy, argv[++i]) < 0) {
				fprintf(stderr, "kwin-input: invalid UTF-8\n");
				return 2;
			}
		} else if (!strcmp(c, "sleep")) {
			NEED(1);
			wl_display_flush(dpy);
			long ms = atol(argv[++i]);
			nanosleep(&(struct timespec){ ms / 1000, (ms % 1000) * 1000000L }, NULL);
		} else if (!strcmp(c, "size")) {
			printf("%d %d\n", out_w, out_h);
		} else {
			fprintf(stderr, "kwin-input: unknown command %s\n", c);
			return 2;
		}
		wl_display_flush(dpy);
	}
	wl_display_roundtrip(dpy);  // make sure KWin has processed everything before we exit
	if (moved && (f = fopen(path, "w"))) {
		fprintf(f, "%.0f %.0f\n", px, py);
		fclose(f);
	}
	wl_display_disconnect(dpy);
	return 0;
}
