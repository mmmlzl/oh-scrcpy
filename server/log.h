/*
 * Logging helper: every message goes to stderr (visible when the binary
 * runs in the foreground through `hdc shell`, or via nohup redirect) and
 * to hilog when the OHOS hilog header is available.
 */
#ifndef OHSCRCPY_LOG_H
#define OHSCRCPY_LOG_H

#include <stdarg.h>
#include <stdio.h>
#include <time.h>

#if defined(__has_include)
#if __has_include(<hilog/log.h>)
#include <hilog/log.h>
#define OHSCRCPY_HAVE_HILOG 1
#endif
#endif

#define OHSCRCPY_TAG "OHScrcpy"
/* 需验证: hilog domain 只影响过滤习惯，任意 32 位值均可打印。
 * 观察日志: hdc shell hilog | grep OHScrcpy */
#define OHSCRCPY_DOMAIN 0xD003F00u

enum {
    OHSCRCPY_LVL_DEBUG = 3,
    OHSCRCPY_LVL_INFO = 4,
    OHSCRCPY_LVL_WARN = 5,
    OHSCRCPY_LVL_ERROR = 6
};

static inline void ohscrcpy_log(int level, const char *fmt, ...)
{
    char msg[2048];
    va_list ap;
    struct timespec ts;
    long ms;
    const char *level_name;

    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);

    clock_gettime(CLOCK_REALTIME, &ts);
    ms = ts.tv_nsec / 1000000L;
    level_name = (level >= OHSCRCPY_LVL_ERROR) ? "ERROR"
               : (level >= OHSCRCPY_LVL_WARN)  ? "WARN"
               : (level >= OHSCRCPY_LVL_INFO)  ? "INFO"
                                               : "DEBUG";
    fprintf(stderr, "%02d:%02d:%02d.%03ld [%s] %s\n",
            (int)((ts.tv_sec / 3600) % 24),
            (int)((ts.tv_sec / 60) % 60),
            (int)(ts.tv_sec % 60),
            ms, level_name, msg);
    fflush(stderr);

#ifdef OHSCRCPY_HAVE_HILOG
    OH_LOG_Print(LOG_APP, (LogLevel)level, OHSCRCPY_DOMAIN,
                 OHSCRCPY_TAG, "%{public}s", msg);
#else
    (void)level;
#endif
}

#define LOGD(fmt, ...) ohscrcpy_log(OHSCRCPY_LVL_DEBUG, fmt, ##__VA_ARGS__)
#define LOGI(fmt, ...) ohscrcpy_log(OHSCRCPY_LVL_INFO, fmt, ##__VA_ARGS__)
#define LOGW(fmt, ...) ohscrcpy_log(OHSCRCPY_LVL_WARN, fmt, ##__VA_ARGS__)
#define LOGE(fmt, ...) ohscrcpy_log(OHSCRCPY_LVL_ERROR, fmt, ##__VA_ARGS__)

#endif /* OHSCRCPY_LOG_H */
