cmake_minimum_required(VERSION 3.10)
project(ohscrcpy_server C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)

add_compile_options(-Wall -Wextra -O2)

# server_core.c 与 HAP 的 .so 构建共享（app/entry/src/main/cpp/CMakeLists.txt）；
# 该构建用 input_noop.c 替代 input_inject.c（HAP 内注入由 PC 侧 uitest 完成）。
add_executable(ohscrcpy_server
    main.c
    server_core.c
    protocol.c
    input_inject.c
    screen_capture.c
    audio_queue.c
    fake_stream.c
    aea_link.c
)

# _GNU_SOURCE is defined inside the sources that need it (main.c,
# input_inject.c, screen_capture.c, fake_stream.c); do not add it on the
# command line as well to avoid -Wmacro-redefined.

# 需验证：不同 OHOS SDK 版本的媒体库链接名可能不同。对照本地
# <sdk>/native/sysroot/usr/lib/<arch>/ 下的实际文件名（或 llvm/lib）确认：
#   libnative_avscreen_capture.so   AVScreenCapture
#   libnative_media_venc.so         视频编码
#   libnative_media_codecbase.so    编码器基础类型/OH_AVFormat/OH_AVBuffer
#   libnative_media_core.so         媒体核心类型
#   libnative_window.so             OHNativeWindow（编码器 Surface 输入）
#   libhilog_ndk.z.so               hilog 日志
# 若链接报 "cannot find -lnative_media_venc"，请在 SDK 中检索同名库并
# 修改下面的名字（例如部分版本为 native_avcodec / native_avscreen_capture）。
target_link_libraries(ohscrcpy_server PRIVATE
    native_avscreen_capture
    native_media_venc
    native_media_codecbase
    native_media_core
    native_window
    native_display_manager
    hilog_ndk.z
    pthread
    dl
    m
)

# 部分 SDK 需要显式指定 stub/sysroot 库路径；使用 ohos.toolchain.cmake 时
# 通常无需额外设置。若需要，取消注释并改为实际路径：
# target_link_directories(ohscrcpy_server PRIVATE
#     $ENV{OHOS_SDK}/native/sysroot/usr/lib/${OHOS_ARCH})

install(TARGETS ohscrcpy_server DESTINATION bin)
