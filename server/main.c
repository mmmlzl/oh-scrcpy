/*
 * OHScrcpy device-side server (standalone binary front end).
 *
 * The session/capture logic lives in server_core.c and is shared with
 * the HAP native library (app/). This file only parses argv and runs
 * the core. Root/工程机 设备部署用；零售机请走 HAP。
 */
#define _GNU_SOURCE
#include "server_core.h"

int main(int argc, char **argv)
{
    ohscrcpy_options_t opt;

    if (ohscrcpy_parse_args(argc, argv, &opt) != 0)
        return 2;
    return ohscrcpy_run(&opt);
}
