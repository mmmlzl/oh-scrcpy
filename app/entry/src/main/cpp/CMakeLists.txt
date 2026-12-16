cmake_minimum_required(VERSION 3.5.0)
project(ohscrcpy)

set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

set(SERVER_DIR ${CMAKE_CURRENT_SOURCE_DIR}/../../../../../server)

# 单份源码：server/ 同时供二进制（input_inject.c）与本 .so（input_noop.c）构建。
add_library(ohscrcpy SHARED
    napi_init.cpp
    ${SERVER_DIR}/server_core.c
    ${SERVER_DIR}/protocol.c
    ${SERVER_DIR}/screen_capture.c
    ${SERVER_DIR}/audio_queue.c
    ${SERVER_DIR}/fake_stream.c
    ${SERVER_DIR}/input_noop.c
    ${SERVER_DIR}/aea_link.c
)

include_directories(${SERVER_DIR})

target_link_libraries(ohscrcpy PUBLIC
    libace_napi.z.so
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
