/*
 * Input injection backends.
 *
 * IMPORTANT: @ohos.multimodalInput.inputEventClient (injectTouchEvent /
 * injectKeyEvent) is an ArkTS-only API; a standalone C executable cannot
 * call it. It belongs to the HAP fallback path (see README). The binary
 * server therefore injects through, in order of preference:
 *
 *   uinput  - create a virtual touch+keyboard device via /dev/uinput
 *             (root required; needs kernel CONFIG_INPUT_UINPUT)
 *   event   - write multi-touch events into an existing writable
 *             /dev/input/eventN touchscreen (root required); key events
 *             fall back to the `uitest` CLI if present
 *   uitest  - execute `uitest uiInput click/swipe/keyEvent` commands
 *             (syntax and availability 需验证 on OH 5.0; drags degrade
 *             to a swipe gesture)
 *   fake    - log only (protocol/loopback validation, --fake mode)
 *
 * Coordinates arrive normalized 0..1 from the client and are scaled to
 * the backend's real coordinate space (touchscreen abs maximum for the
 * `event` backend, pixel size for `uinput`); nothing is hard-coded.
 */
#ifndef OHSCRCPY_INPUT_INJECT_H
#define OHSCRCPY_INPUT_INJECT_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define INPUT_TOUCH_DOWN 0
#define INPUT_TOUCH_MOVE 1
#define INPUT_TOUCH_UP 2
#define INPUT_KEY_DOWN 3
#define INPUT_KEY_UP 4

/* backend: NULL/"auto" or one of fake|uinput|event|uitest.
 * screen_w/h: display pixels used as the uinput coordinate space.
 * Returns 0; the effective backend is queryable via input_backend_name(). */
int input_init(const char *backend, int screen_w, int screen_h);
void input_shutdown(void);

const char *input_backend_name(void);

/* Returns the backend's touch coordinate space (inclusive max), or 0. */
int input_get_touch_space(int *max_x, int *max_y);

/* Scans /dev/input for a writable MT touchscreen and reports its ABS
 * maximum (inclusive). Closes the device again; returns 0/-1. */
int input_probe_touch_space(int *max_x, int *max_y);

/* action: INPUT_TOUCH_*; nx/ny normalized 0..1. Returns 0 on success,
 * negative errno-like value on failure (message already logged). */
int input_touch(int action, float nx, float ny);

/* action: INPUT_KEY_DOWN or INPUT_KEY_UP; code uses the protocol key space:
 * 1..5 = BACK/HOME/POWER/VOLUME_UP/VOLUME_DOWN,
 * >=0x100 = Linux evdev code + 0x100 passthrough. */
int input_key(int action, uint32_t code);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_INPUT_INJECT_H */
