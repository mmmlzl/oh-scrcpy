#define _GNU_SOURCE
#include "input_inject.h"

#include "log.h"
#include "protocol.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <unistd.h>

typedef enum {
    BACKEND_NONE = 0,
    BACKEND_FAKE,
    BACKEND_UINPUT,
    BACKEND_EVENT,
    BACKEND_UITEST
} Backend;

static Backend g_backend = BACKEND_NONE;
static int g_fd = -1;
static char g_dev_path[128] = "";
static int g_space_max_x = 0;
static int g_space_max_y = 0;
static int g_screen_w = 0;
static int g_screen_h = 0;
static int g_tracking_id = 100;
static int g_move_log_budget = 0;

/* uitest gesture accumulation */
static int g_gesture_start_x = -1;
static int g_gesture_start_y = -1;
static int g_gesture_last_x = -1;
static int g_gesture_last_y = -1;
static int g_gesture_moved = 0;

static int g_uitest_state = -1; /* -1 unknown, 0 missing, 1 available */

/* ------------------------------------------------------------------ */
/* generic helpers                                                     */
/* ------------------------------------------------------------------ */

static int clamp_int(int v, int lo, int hi)
{
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

static void clamp_norm(float *v)
{
    if (*v < 0.0f) *v = 0.0f;
    if (*v > 1.0f) *v = 1.0f;
    if (*v != *v) *v = 0.0f; /* NaN guard */
}

static int write_event(int type, int code, int value)
{
    struct input_event ev;
    ssize_t n;

    memset(&ev, 0, sizeof(ev));
    gettimeofday(&ev.time, NULL);
    ev.type = (uint16_t)type;
    ev.code = (uint16_t)code;
    ev.value = value;

    n = write(g_fd, &ev, sizeof(ev));
    if (n != (ssize_t)sizeof(ev)) {
        int err = (n < 0) ? errno : EIO;
        return -err;
    }
    return 0;
}

static int sync_event(void)
{
    return write_event(EV_SYN, SYN_REPORT, 0);
}

static int test_bit(int bit, const unsigned char *buf)
{
    return (buf[bit / 8] >> (bit % 8)) & 1;
}

static int run_command(const char *cmd, char *out, size_t out_len)
{
    FILE *fp;
    int status;
    char line[256];

    if (out != NULL && out_len > 0)
        out[0] = '\0';

    fp = popen(cmd, "r");
    if (fp == NULL)
        return -errno;

    while (fgets(line, sizeof(line), fp) != NULL) {
        if (out != NULL && out_len > 0) {
            size_t used = strlen(out);
            size_t n = strlen(line);
            if (n > out_len - used - 1)
                n = out_len - used - 1;
            if (n > 0) {
                memcpy(out + used, line, n);
                out[used + n] = '\0';
            }
        }
    }

    status = pclose(fp);
    if (status == -1)
        return -errno;
    if (WIFEXITED(status))
        return WEXITSTATUS(status);
    return -EIO;
}

static int uitest_available(void)
{
    if (g_uitest_state >= 0)
        return g_uitest_state;

    if (access("/system/bin/uitest", X_OK) == 0 ||
        access("/usr/bin/uitest", X_OK) == 0) {
        g_uitest_state = 1;
        return 1;
    }
    {
        char out[256];
        int rc = run_command("command -v uitest 2>/dev/null", out, sizeof(out));
        g_uitest_state = (rc == 0 && out[0] != '\0') ? 1 : 0;
    }
    LOGI("uitest 探测结果: %s", g_uitest_state ? "可用" : "不可用");
    return g_uitest_state;
}

/* ------------------------------------------------------------------ */
/* uinput backend                                                      */
/* ------------------------------------------------------------------ */

static int uinput_try(int screen_w, int screen_h)
{
    static const char *const paths[] = { "/dev/uinput", "/dev/input/uinput" };
    struct uinput_user_dev dev;
    size_t i;
    int fd = -1;
    int code;

    for (i = 0; i < sizeof(paths) / sizeof(paths[0]); i++) {
        fd = open(paths[i], O_RDWR | O_NONBLOCK);
        if (fd >= 0) {
            snprintf(g_dev_path, sizeof(g_dev_path), "%s", paths[i]);
            break;
        }
    }
    if (fd < 0) {
        LOGW("uinput: 无法打开 /dev/uinput (%s)", strerror(errno));
        return -1;
    }

    if (ioctl(fd, UI_SET_EVBIT, EV_SYN) < 0 ||
        ioctl(fd, UI_SET_EVBIT, EV_KEY) < 0 ||
        ioctl(fd, UI_SET_EVBIT, EV_ABS) < 0) {
        LOGW("uinput: UI_SET_EVBIT 失败 (%s)", strerror(errno));
        close(fd);
        return -1;
    }
    ioctl(fd, UI_SET_KEYBIT, BTN_TOUCH);
    for (code = 1; code < KEY_MAX && code < 768; code++)
        ioctl(fd, UI_SET_KEYBIT, code);

    ioctl(fd, UI_SET_ABSBIT, ABS_MT_SLOT);
    ioctl(fd, UI_SET_ABSBIT, ABS_MT_TRACKING_ID);
    ioctl(fd, UI_SET_ABSBIT, ABS_MT_POSITION_X);
    ioctl(fd, UI_SET_ABSBIT, ABS_MT_POSITION_Y);
    ioctl(fd, UI_SET_ABSBIT, ABS_X);
    ioctl(fd, UI_SET_ABSBIT, ABS_Y);

    memset(&dev, 0, sizeof(dev));
    snprintf(dev.name, sizeof(dev.name), "OHScrcpy Virtual Input");
    dev.id.bustype = BUS_VIRTUAL;
    dev.id.vendor = 0x0F0F;
    dev.id.product = 0x0001;
    dev.id.version = 1;
    dev.absmin[ABS_MT_SLOT] = 0;
    dev.absmax[ABS_MT_SLOT] = 9;
    dev.absmin[ABS_MT_TRACKING_ID] = 0;
    dev.absmax[ABS_MT_TRACKING_ID] = 65535;
    dev.absmin[ABS_MT_POSITION_X] = 0;
    dev.absmax[ABS_MT_POSITION_X] = screen_w - 1;
    dev.absmin[ABS_MT_POSITION_Y] = 0;
    dev.absmax[ABS_MT_POSITION_Y] = screen_h - 1;
    dev.absmin[ABS_X] = 0;
    dev.absmax[ABS_X] = screen_w - 1;
    dev.absmin[ABS_Y] = 0;
    dev.absmax[ABS_Y] = screen_h - 1;

    if (write(fd, &dev, sizeof(dev)) != (ssize_t)sizeof(dev)) {
        LOGW("uinput: 写入设备描述失败 (%s)", strerror(errno));
        close(fd);
        return -1;
    }
    if (ioctl(fd, UI_DEV_CREATE) < 0) {
        LOGW("uinput: UI_DEV_CREATE 失败 (%s)", strerror(errno));
        close(fd);
        return -1;
    }
    /* Let userspace (input subsystem) pick up the new node. */
    usleep(150 * 1000);

    g_fd = fd;
    g_space_max_x = screen_w - 1;
    g_space_max_y = screen_h - 1;
    return 0;
}

static void uinput_destroy(void)
{
    if (g_fd >= 0 && g_backend == BACKEND_UINPUT) {
        ioctl(g_fd, UI_DEV_DESTROY);
        close(g_fd);
        g_fd = -1;
    }
}

/* ------------------------------------------------------------------ */
/* existing /dev/input/eventN touchscreen backend                      */
/* ------------------------------------------------------------------ */

static int event_scan(int *max_x, int *max_y, char *path_out,
                      size_t path_len)
{
    DIR *dir;
    struct dirent *entry;

    dir = opendir("/dev/input");
    if (dir == NULL) {
        LOGW("event: 无法打开 /dev/input (%s)", strerror(errno));
        return -1;
    }

    while ((entry = readdir(dir)) != NULL) {
        char path[160];
        unsigned char ev_bits[8];
        unsigned char abs_bits[8];
        struct input_absinfo xinfo;
        struct input_absinfo yinfo;
        int fd;

        if (strncmp(entry->d_name, "event", 5) != 0)
            continue;
        snprintf(path, sizeof(path), "/dev/input/%s", entry->d_name);

        fd = open(path, O_RDWR | O_NONBLOCK);
        if (fd < 0)
            continue; /* not writable for us */

        memset(ev_bits, 0, sizeof(ev_bits));
        memset(abs_bits, 0, sizeof(abs_bits));
        if (ioctl(fd, EVIOCGBIT(0, sizeof(ev_bits)), ev_bits) < 0 ||
            !test_bit(EV_ABS, ev_bits) ||
            ioctl(fd, EVIOCGBIT(EV_ABS, sizeof(abs_bits)), abs_bits) < 0 ||
            !test_bit(ABS_MT_POSITION_X, abs_bits) ||
            !test_bit(ABS_MT_POSITION_Y, abs_bits)) {
            close(fd);
            continue;
        }

        memset(&xinfo, 0, sizeof(xinfo));
        memset(&yinfo, 0, sizeof(yinfo));
        if (ioctl(fd, EVIOCGABS(ABS_MT_POSITION_X), &xinfo) < 0 ||
            ioctl(fd, EVIOCGABS(ABS_MT_POSITION_Y), &yinfo) < 0 ||
            xinfo.maximum <= 0 || yinfo.maximum <= 0) {
            close(fd);
            continue;
        }

        *max_x = xinfo.maximum;
        *max_y = yinfo.maximum;
        if (path_out != NULL && path_len > 0)
            snprintf(path_out, path_len, "%s", path);
        closedir(dir);
        return fd;
    }

    closedir(dir);
    LOGW("event: 未找到可写的多点触控设备（需要 root 写 /dev/input/event*）");
    return -1;
}

static int event_try(int *max_x, int *max_y)
{
    char path[160];
    int fd = event_scan(max_x, max_y, path, sizeof(path));

    if (fd < 0)
        return -1;
    g_fd = fd;
    snprintf(g_dev_path, sizeof(g_dev_path), "%s", path);
    return 0;
}

/* Probe the touch panel's real coordinate space without claiming it.
 * Used to resolve the capture resolution when neither --width/--height
 * nor environment variables are provided. */
int input_probe_touch_space(int *max_x, int *max_y)
{
    char path[160];
    int fd;

    if (max_x == NULL || max_y == NULL)
        return -1;
    fd = event_scan(max_x, max_y, path, sizeof(path));
    if (fd < 0)
        return -1;
    LOGI("触摸设备探测: %s 坐标上限 %dx%d", path, *max_x, *max_y);
    close(fd);
    return 0;
}

/* ------------------------------------------------------------------ */
/* uitest backend                                                      */
/* ------------------------------------------------------------------ */

/* OH KeyCode 数值 —— 需验证。
 * 候选来源: @ohos.multimodalInput.keyCode 文档
 * (KEYCODE_HOME=1, KEYCODE_BACK=2, KEYCODE_VOLUME_UP=16,
 *  KEYCODE_VOLUME_DOWN=17, KEYCODE_POWER=18)。 */
static int resolve_uitest_key(uint32_t code)
{
    switch (code) {
    case PROTO_KEY_HOME: return 1;
    case PROTO_KEY_BACK: return 2;
    case PROTO_KEY_VOLUME_UP: return 16;
    case PROTO_KEY_VOLUME_DOWN: return 17;
    case PROTO_KEY_POWER: return 18;
    default: return -1;
    }
}

static int uitest_run(char *const argv[])
{
    char cmd[512];
    char out[512];
    size_t used = 0;
    size_t i;
    int rc;

    cmd[0] = '\0';
    for (i = 0; argv[i] != NULL && used + 2 < sizeof(cmd); i++) {
        size_t n = strlen(argv[i]);
        if (used > 0 && used + 1 < sizeof(cmd))
            cmd[used++] = ' ';
        if (n > sizeof(cmd) - used - 1)
            n = sizeof(cmd) - used - 1;
        memcpy(cmd + used, argv[i], n);
        used += n;
        cmd[used] = '\0';
    }

    LOGD("uitest 执行: %s", cmd);
    rc = run_command(cmd, out, sizeof(out));
    if (rc != 0) {
        LOGW("uitest 失败 (退出码 %d): %s | 输出: %s", rc, cmd, out);
        return -EIO;
    }
    return 0;
}

/* `uitest uiInput click|swipe|keyEvent` 语法 需验证 (OH 5.0 uitest 工具). */
static int uitest_tap(int px, int py)
{
    char x[16], y[16];
    char *argv[] = { "uitest", "uiInput", "click", x, y, NULL };
    snprintf(x, sizeof(x), "%d", px);
    snprintf(y, sizeof(y), "%d", py);
    return uitest_run(argv);
}

static int uitest_swipe(int x1, int y1, int x2, int y2)
{
    char sx1[16], sy1[16], sx2[16], sy2[16];
    char *argv[] = { "uitest", "uiInput", "swipe", sx1, sy1, sx2, sy2, "200", NULL };
    snprintf(sx1, sizeof(sx1), "%d", x1);
    snprintf(sy1, sizeof(sy1), "%d", y1);
    snprintf(sx2, sizeof(sx2), "%d", x2);
    snprintf(sy2, sizeof(sy2), "%d", y2);
    return uitest_run(argv);
}

static int uitest_key(int action, int oh_code)
{
    char code[16];
    char *argv[] = { "uitest", "uiInput", "keyEvent", code, NULL };
    snprintf(code, sizeof(code), "%d", oh_code);
    if (action == INPUT_KEY_DOWN)
        LOGW("uitest 后端不支持独立按下事件，将在 up 时整发（keyCode=%d）", oh_code);
    return uitest_run(argv);
}

/* ------------------------------------------------------------------ */
/* touch dispatch                                                      */
/* ------------------------------------------------------------------ */

static int touch_to_pixels(float nx, float ny, int *px, int *py)
{
    int max_x = g_space_max_x > 0 ? g_space_max_x : g_screen_w - 1;
    int max_y = g_space_max_y > 0 ? g_space_max_y : g_screen_h - 1;

    if (max_x <= 0 || max_y <= 0)
        return -EINVAL;

    *px = clamp_int((int)(nx * (float)max_x + 0.5f), 0, max_x);
    *py = clamp_int((int)(ny * (float)max_y + 0.5f), 0, max_y);
    return 0;
}

static int touch_uinput(int action, int px, int py)
{
    int rc;

    if (action == INPUT_TOUCH_DOWN) {
        g_tracking_id = (g_tracking_id + 1) & 0x7FFFFFFF;
        rc = write_event(EV_ABS, ABS_MT_SLOT, 0);
        rc |= write_event(EV_ABS, ABS_MT_TRACKING_ID, g_tracking_id);
        rc |= write_event(EV_ABS, ABS_MT_POSITION_X, px);
        rc |= write_event(EV_ABS, ABS_MT_POSITION_Y, py);
        rc |= write_event(EV_ABS, ABS_X, px);
        rc |= write_event(EV_ABS, ABS_Y, py);
        rc |= write_event(EV_KEY, BTN_TOUCH, 1);
        rc |= sync_event();
    } else if (action == INPUT_TOUCH_MOVE) {
        rc = write_event(EV_ABS, ABS_MT_SLOT, 0);
        rc |= write_event(EV_ABS, ABS_MT_POSITION_X, px);
        rc |= write_event(EV_ABS, ABS_MT_POSITION_Y, py);
        rc |= write_event(EV_ABS, ABS_X, px);
        rc |= write_event(EV_ABS, ABS_Y, py);
        rc |= sync_event();
    } else {
        rc = write_event(EV_ABS, ABS_MT_SLOT, 0);
        rc |= write_event(EV_ABS, ABS_MT_TRACKING_ID, -1);
        rc |= write_event(EV_KEY, BTN_TOUCH, 0);
        rc |= sync_event();
    }
    return rc;
}

static int touch_uitest(int action, int px, int py)
{
    if (action == INPUT_TOUCH_DOWN) {
        g_gesture_start_x = px;
        g_gesture_start_y = py;
        g_gesture_last_x = px;
        g_gesture_last_y = py;
        g_gesture_moved = 0;
        return 0; /* actual command issued on UP */
    }
    if (action == INPUT_TOUCH_MOVE) {
        if (px != g_gesture_last_x || py != g_gesture_last_y)
            g_gesture_moved = 1;
        g_gesture_last_x = px;
        g_gesture_last_y = py;
        return 0;
    }
    /* UP */
    if (g_gesture_start_x < 0)
        return -EINVAL;
    if (g_gesture_moved) {
        LOGW("uitest 后端：拖拽降级为 swipe 手势（起点→终点，200ms）");
        return uitest_swipe(g_gesture_start_x, g_gesture_start_y,
                            g_gesture_last_x, g_gesture_last_y);
    }
    return uitest_tap(g_gesture_last_x, g_gesture_last_y);
}

/* ------------------------------------------------------------------ */
/* public API                                                          */
/* ------------------------------------------------------------------ */

const char *input_backend_name(void)
{
    switch (g_backend) {
    case BACKEND_FAKE: return "fake";
    case BACKEND_UINPUT: return "uinput";
    case BACKEND_EVENT: return "event";
    case BACKEND_UITEST: return "uitest";
    default: return "none";
    }
}

int input_get_touch_space(int *max_x, int *max_y)
{
    if (max_x == NULL || max_y == NULL || g_space_max_x <= 0 || g_space_max_y <= 0)
        return -1;
    *max_x = g_space_max_x;
    *max_y = g_space_max_y;
    return 0;
}

static void set_fake_backend(const char *why)
{
    g_backend = BACKEND_FAKE;
    g_space_max_x = g_screen_w > 0 ? g_screen_w - 1 : 0;
    g_space_max_y = g_screen_h > 0 ? g_screen_h - 1 : 0;
    LOGW("输入后端回退为 fake（%s）：注入只打印日志，不产生真实事件", why);
}

static int is_named(const char *name, const char *expect)
{
    return name != NULL && strcmp(name, expect) == 0;
}

int input_init(const char *backend, int screen_w, int screen_h)
{
    int auto_mode = (backend == NULL || backend[0] == '\0' ||
                     is_named(backend, "auto"));

    g_screen_w = screen_w > 0 ? screen_w : 0;
    g_screen_h = screen_h > 0 ? screen_h : 0;

    if (is_named(backend, "fake")) {
        set_fake_backend("显式指定 fake");
        LOGI("输入后端: fake (坐标空间 %dx%d)", g_space_max_x + 1, g_space_max_y + 1);
        return 0;
    }

    if (is_named(backend, "uitest")) {
        if (uitest_available()) {
            g_backend = BACKEND_UITEST;
            g_space_max_x = g_screen_w > 0 ? g_screen_w - 1 : 0;
            g_space_max_y = g_screen_h > 0 ? g_screen_h - 1 : 0;
            LOGI("输入后端: uitest (坐标空间 %dx%d)", g_space_max_x + 1, g_space_max_y + 1);
            return 0;
        }
        set_fake_backend("uitest 不可用");
        return 0;
    }

    if (is_named(backend, "uinput") || auto_mode) {
        if (g_screen_w > 0 && g_screen_h > 0 && uinput_try(g_screen_w, g_screen_h) == 0) {
            g_backend = BACKEND_UINPUT;
            LOGI("输入后端: uinput (设备 %s, 坐标空间 %dx%d)",
                 g_dev_path, g_space_max_x + 1, g_space_max_y + 1);
            return 0;
        }
        if (!auto_mode) {
            set_fake_backend("uinput 初始化失败");
            return 0;
        }
    }

    if (is_named(backend, "event") || auto_mode) {
        int max_x = 0;
        int max_y = 0;
        if (event_try(&max_x, &max_y) == 0) {
            g_backend = BACKEND_EVENT;
            g_space_max_x = max_x;
            g_space_max_y = max_y;
            LOGI("输入后端: event (设备 %s, 坐标空间 %dx%d)",
                 g_dev_path, max_x + 1, max_y + 1);
            return 0;
        }
        if (!auto_mode) {
            set_fake_backend("event 探测失败");
            return 0;
        }
    }

    if (auto_mode && uitest_available()) {
        g_backend = BACKEND_UITEST;
        g_space_max_x = g_screen_w > 0 ? g_screen_w - 1 : 0;
        g_space_max_y = g_screen_h > 0 ? g_screen_h - 1 : 0;
        LOGI("输入后端: uitest (坐标空间 %dx%d)", g_space_max_x + 1, g_space_max_y + 1);
        return 0;
    }

    set_fake_backend("未找到可用注入路径（需要 root 写 /dev/uinput 或 /dev/input）");
    return 0;
}

void input_shutdown(void)
{
    uinput_destroy();
    if (g_backend == BACKEND_EVENT && g_fd >= 0) {
        close(g_fd);
        g_fd = -1;
    }
    g_backend = BACKEND_NONE;
}

int input_touch(int action, float nx, float ny)
{
    int px = 0;
    int py = 0;
    int rc;

    clamp_norm(&nx);
    clamp_norm(&ny);

    if (action != INPUT_TOUCH_DOWN && action != INPUT_TOUCH_MOVE &&
        action != INPUT_TOUCH_UP)
        return -EINVAL;

    if (g_backend == BACKEND_NONE)
        return -EINVAL;

    rc = touch_to_pixels(nx, ny, &px, &py);
    if (rc != 0) {
        LOGE("输入注入失败: 无有效坐标空间（先探测分辨率或用 --width/--height 指定），code=%d", rc);
        return rc;
    }

    switch (g_backend) {
    case BACKEND_FAKE:
        if (action == INPUT_TOUCH_DOWN) {
            g_move_log_budget = 3;
            LOGI("[fake-input] TOUCH_DOWN norm=(%.3f, %.3f) px=(%d, %d)", nx, ny, px, py);
        } else if (action == INPUT_TOUCH_MOVE) {
            if (g_move_log_budget > 0) {
                g_move_log_budget--;
                LOGI("[fake-input] TOUCH_MOVE norm=(%.3f, %.3f) px=(%d, %d)", nx, ny, px, py);
            }
        } else {
            g_move_log_budget = 0;
            LOGI("[fake-input] TOUCH_UP   norm=(%.3f, %.3f) px=(%d, %d)", nx, ny, px, py);
        }
        return 0;
    case BACKEND_UINPUT:
    case BACKEND_EVENT:
        rc = touch_uinput(action, px, py);
        if (rc != 0)
            LOGE("输入注入失败: %s 写入事件错误 code=%d (%s)",
                 input_backend_name(), rc, strerror(-rc));
        return rc;
    case BACKEND_UITEST:
        rc = touch_uitest(action, px, py);
        if (rc != 0)
            LOGE("uitest 注入失败 code=%d (业务错误码 201=权限不足, 401=参数错误；需验证)",
                 rc);
        return rc;
    default:
        return -EINVAL;
    }
}

static int resolve_evdev_key(uint32_t code)
{
    switch (code) {
    case PROTO_KEY_BACK: return KEY_BACK;          /* 158 */
    /* 需验证: OH 输入子系统通常用 KEY_HOMEPAGE(172) 映射 Home
     * (与 Android 一致)，而不是 KEY_HOME(102)。 */
    case PROTO_KEY_HOME: return KEY_HOMEPAGE;      /* 172 */
    case PROTO_KEY_POWER: return KEY_POWER;        /* 116 */
    case PROTO_KEY_VOLUME_UP: return KEY_VOLUMEUP; /* 115 */
    case PROTO_KEY_VOLUME_DOWN: return KEY_VOLUMEDOWN; /* 114 */
    default:
        if (code >= PROTO_KEY_PASSTHROUGH_BASE)
            return (int)(code - PROTO_KEY_PASSTHROUGH_BASE);
        return -1;
    }
}

int input_key(int action, uint32_t code)
{
    int ev_code;
    int rc;

    if (action != INPUT_KEY_DOWN && action != INPUT_KEY_UP)
        return -EINVAL;
    if (g_backend == BACKEND_NONE)
        return -EINVAL;

    if (g_backend == BACKEND_FAKE) {
        LOGI("[fake-input] KEY_%s code=0x%x", action == INPUT_KEY_DOWN ? "DOWN" : "UP", code);
        return 0;
    }

    if (g_backend == BACKEND_UITEST) {
        int oh_code = resolve_uitest_key(code);
        if (oh_code < 0) {
            LOGW("uitest 后端不支持 Linux 键码 0x%x（仅支持 BACK/HOME/POWER/VOL±），已忽略", code);
            return -ENOTSUP;
        }
        return uitest_key(action, oh_code);
    }

    if (g_backend == BACKEND_EVENT) {
        /* The touchscreen node has no keyboard capabilities, so injected
         * EV_KEY events for unknown codes are dropped by the input core.
         * Route keys through uitest when possible. */
        int oh_code = resolve_uitest_key(code);
        if (oh_code >= 0 && uitest_available())
            return uitest_key(action, oh_code);
        LOGW("event 后端不支持按键注入（触摸节点无键盘能力），已忽略 "
             "code=0x%x；请使用 --input-backend uinput 或确保 uitest 可用",
             code);
        return -ENOTSUP;
    }

    /* uinput / event */
    ev_code = resolve_evdev_key(code);
    if (ev_code < 0) {
        LOGW("无法解析键码 0x%x，已忽略", code);
        return -EINVAL;
    }
    rc = write_event(EV_KEY, ev_code, action == INPUT_KEY_DOWN ? 1 : 0);
    rc |= sync_event();
    if (rc != 0)
        LOGE("键盘注入失败 code=%d key=0x%x (%s)",
             rc, code, strerror(-rc));
    return rc;
}
