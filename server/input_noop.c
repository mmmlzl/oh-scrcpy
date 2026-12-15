/*
 * No-op input backend for the HAP (.so) build.
 *
 * Inside a sandboxed HAP the /dev/uinput, /dev/input/event* and uitest
 * backends are unavailable (they need root/shell). In HAP mode 0x10
 * control packets are injected by the PC side via
 * `hdc shell uitest uiInput ...`; the device core just logs and drops
 * them (see ignore_control in server_core.c).
 */
#include "input_inject.h"

int input_init(const char *backend, int screen_w, int screen_h)
{
    (void)backend;
    (void)screen_w;
    (void)screen_h;
    return 0;
}

void input_shutdown(void)
{
}

const char *input_backend_name(void)
{
    return "noop";
}

int input_get_touch_space(int *max_x, int *max_y)
{
    (void)max_x;
    (void)max_y;
    return -1;
}

int input_probe_touch_space(int *max_x, int *max_y)
{
    (void)max_x;
    (void)max_y;
    return -1;
}

int input_touch(int action, float nx, float ny)
{
    (void)action;
    (void)nx;
    (void)ny;
    return 0;
}

int input_key(int action, uint32_t code)
{
    (void)action;
    (void)code;
    return 0;
}
