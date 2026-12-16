/*
 * NAPI bridge for the OHScrcpy server core (.so loaded by the HAP).
 *
 * JS thread only marshals options into ohscrcpy_options_t and starts a
 * plain std::thread running ohscrcpy_run(); no napi_env escapes that
 * thread (no TSFN). Observable state is polled via getStats().
 */
#include <napi/native_api.h>

#include <string>
#include <thread>

#include "aea_link.h"
#include "screen_capture.h"
#include "server_core.h"

namespace {

double GetNumber(napi_env env, napi_value obj, const char *key, double def)
{
    napi_value v = nullptr;
    bool has = false;
    napi_valuetype t = napi_undefined;

    if (napi_has_named_property(env, obj, key, &has) != napi_ok || !has)
        return def;
    if (napi_get_named_property(env, obj, key, &v) != napi_ok)
        return def;
    if (napi_typeof(env, v, &t) != napi_ok || t != napi_number)
        return def;
    double d = def;
    napi_get_value_double(env, v, &d);
    return d;
}

bool GetBool(napi_env env, napi_value obj, const char *key, bool def)
{
    napi_value v = nullptr;
    bool has = false;
    napi_valuetype t = napi_undefined;

    if (napi_has_named_property(env, obj, key, &has) != napi_ok || !has)
        return def;
    if (napi_get_named_property(env, obj, key, &v) != napi_ok)
        return def;
    if (napi_typeof(env, v, &t) != napi_ok || t != napi_boolean)
        return def;
    bool b = def;
    napi_get_value_bool(env, v, &b);
    return b;
}

std::string GetString(napi_env env, napi_value obj, const char *key,
                      const char *def)
{
    napi_value v = nullptr;
    bool has = false;
    napi_valuetype t = napi_undefined;
    size_t len = 0;

    if (napi_has_named_property(env, obj, key, &has) != napi_ok || !has)
        return def;
    if (napi_get_named_property(env, obj, key, &v) != napi_ok)
        return def;
    if (napi_typeof(env, v, &t) != napi_ok || t != napi_string)
        return def;
    if (napi_get_value_string_utf8(env, v, nullptr, 0, &len) != napi_ok)
        return def;
    std::string s(len, '\0');
    napi_get_value_string_utf8(env, v, &s[0], len + 1, &len);
    return s;
}

void SetNumber(napi_env env, napi_value obj, const char *key, double v)
{
    napi_value n = nullptr;
    napi_create_double(env, v, &n);
    napi_set_named_property(env, obj, key, n);
}

void SetBool(napi_env env, napi_value obj, const char *key, bool v)
{
    napi_value b = nullptr;
    napi_get_boolean(env, v, &b);
    napi_set_named_property(env, obj, key, b);
}

napi_value MakeInt(napi_env env, int32_t v)
{
    napi_value n = nullptr;
    napi_create_int32(env, v, &n);
    return n;
}

napi_value Start(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    ohscrcpy_options_t opt;

    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);

    ohscrcpy_options_init(&opt);
    /* HAP 模式：0x10 控制包由 PC 侧 uitest 注入；设备端无障碍扩展
     * (AEA) 连接后可由客户端 0x2F 显式启用设备内注入。 */
    opt.ignore_control = 1;
    opt.aea_port = 1235;
    /* 跟随默认显示方向：旋转时按新宽高重启采集并重发 0x02。 */
    opt.follow_display = 1;

    if (argc >= 1 && args[0] != nullptr) {
        napi_valuetype t = napi_undefined;
        napi_typeof(env, args[0], &t);
        if (t == napi_object) {
            opt.port = (int)GetNumber(env, args[0], "port", opt.port);
            opt.fps = (int)GetNumber(env, args[0], "fps", opt.fps);
            opt.bitrate = (int)GetNumber(env, args[0], "bitrate", opt.bitrate);
            opt.width = (int)GetNumber(env, args[0], "width", opt.width);
            opt.height = (int)GetNumber(env, args[0], "height", opt.height);
            opt.audio = GetBool(env, args[0], "audio", opt.audio != 0) ? 1 : 0;
            opt.fake = GetBool(env, args[0], "fake", false) ? 1 : 0;
            std::string src = GetString(env, args[0], "audioSource", "playback");
            opt.audio_source = (src == "mic") ? OHSCRCPY_AUDIO_SOURCE_MIC
                                              : OHSCRCPY_AUDIO_SOURCE_PLAYBACK;
            opt.aea_port = (int)GetNumber(env, args[0], "aeaPort", 1235);
        }
    }

    if (ohscrcpy_is_running())
        return MakeInt(env, 0);

    std::thread([](ohscrcpy_options_t o) { ohscrcpy_run(&o); }, opt).detach();
    return MakeInt(env, 0);
}

napi_value Stop(napi_env env, napi_callback_info info)
{
    (void)env;
    (void)info;
    ohscrcpy_request_stop();
    return nullptr;
}

napi_value IsRunning(napi_env env, napi_callback_info info)
{
    napi_value result = nullptr;
    (void)info;
    napi_get_boolean(env, ohscrcpy_is_running() != 0, &result);
    return result;
}

napi_value GetStats(napi_env env, napi_callback_info info)
{
    ohscrcpy_stats_t st;
    napi_value obj = nullptr;
    (void)info;

    ohscrcpy_get_stats(&st);
    napi_create_object(env, &obj);
    SetBool(env, obj, "running", st.running != 0);
    SetBool(env, obj, "clientConnected", st.client_connected != 0);
    SetNumber(env, obj, "width", (double)st.width);
    SetNumber(env, obj, "height", (double)st.height);
    SetNumber(env, obj, "audioSource", (double)st.audio_source);
    SetNumber(env, obj, "framesSent", (double)st.frames_sent);
    SetNumber(env, obj, "bytesSent", (double)st.bytes_sent);
    SetNumber(env, obj, "audioChunksSent", (double)st.audio_chunks_sent);
    SetNumber(env, obj, "audioBytesSent", (double)st.audio_bytes_sent);
    /* 实时扩展连接状态（stats 只在会话中更新，页面需要随时可读）。 */
    SetNumber(env, obj, "aeaCaps", (double)aea_link_caps());
    return obj;
}

napi_value Init(napi_env env, napi_value exports)
{
    napi_property_descriptor desc[] = {
        {"start", nullptr, Start, nullptr, nullptr, nullptr, napi_default,
         nullptr},
        {"stop", nullptr, Stop, nullptr, nullptr, nullptr, napi_default,
         nullptr},
        {"isRunning", nullptr, IsRunning, nullptr, nullptr, nullptr,
         napi_default, nullptr},
        {"getStats", nullptr, GetStats, nullptr, nullptr, nullptr,
         napi_default, nullptr},
    };
    napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
    return exports;
}

} // namespace

static napi_module g_ohscrcpy_module = {
    .nm_version = 1,
    .nm_flags = 0,
    .nm_filename = nullptr,
    .nm_register_func = Init,
    .nm_modname = "ohscrcpy",
    .nm_priv = nullptr,
    .reserved = {0},
};

extern "C" __attribute__((constructor)) void RegisterOHScrcpyModule(void)
{
    napi_module_register(&g_ohscrcpy_module);
}
