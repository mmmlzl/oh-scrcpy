/*
 * Accessibility-extension bridge (AEA).
 *
 * The HAP ignores 0x10 control packets today; in AEA mode the native
 * server instead listens on a loopback-only port (127.0.0.1) that the
 * bundled AccessibilityExtAbility connects to. Raw touch events are
 * folded here (tap / long / swipe) and forwarded as one GESTURE message;
 * the extension replays it with injectGestureSync(). See
 * app/entry/src/main/ets/accessibility/AeaExtAbility.ets for the other
 * end.
 *
 * Folding rules mirror client/input_hdc.py so both backends feel the
 * same: <300ms & no travel -> tap, >=300ms & no travel -> long press,
 * travel -> swipe clamped to [50, 400]ms.
 *
 * All functions are safe to call from the session thread; the listener
 * runs its own thread. Arming is per-client-session: only a client that
 * sent 0x2F AEA_ARM gets its touch events forwarded, so an old GUI that
 * injects through `hdc shell uitest` cannot double-inject.
 */
#ifndef OHSCRCPY_AEA_LINK_H
#define OHSCRCPY_AEA_LINK_H

#include <stdint.h>

#include "protocol.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Starts the loopback listener on 127.0.0.1:port (0 = disabled).
 * screen_w/h are the capture pixels used to scale normalized coords.
 * Returns 0 on success, -1 on socket errors (logged, AEA disabled). */
int aea_link_start(int port, int screen_w, int screen_h);
void aea_link_stop(void);

/* bit0 = touch injection ready (extension connected). */
int aea_link_caps(void);
/* 0 ready, 1 no extension, 2 last injection failed. */
int aea_link_reason(void);

/* Called when the client sends 0x2F AEA_ARM. */
void aea_link_arm(void);
/* Session teardown: disarm and drop any half-folded gesture. */
void aea_link_session_end(void);

/* Folds and forwards one touch event. Returns 0 when handled (forwarded
 * or folded), -1 when AEA is unavailable/not armed/key event. */
int aea_link_on_control(const ProtoControlEvent *ev);

#ifdef __cplusplus
}
#endif

#endif /* OHSCRCPY_AEA_LINK_H */
