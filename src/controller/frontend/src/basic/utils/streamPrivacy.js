/**
 * Rig-wide "black out camera frames when this browser window isn't in use"
 * switch (controller config `privacy.blank_streams_when_unfocused`, default
 * on).
 *
 * When on, every StreamImage clears to black as soon as the window loses
 * focus (the user clicks into another program, Alt-Tabs, or the page is
 * hidden) and redraws when it gets focus back.
 *
 * Why focus, not visibility: a hidden page is no longer painted, so a frame
 * cleared on `visibilitychange` never reaches the screen and the taskbar
 * thumbnail, Alt-Tab preview and Edge tab preview all keep the last camera
 * picture (the first version of this did exactly that). Focus goes a moment
 * earlier, while the window is still on screen and still being painted, so
 * the black frame is what those previews capture. Clicking the browser's own
 * minimise button can still race it (the window keeps focus until it's
 * already minimising). It can't stop a capture of a visible, focused page:
 * browser policy on viewing machines is the real control.
 *
 * A tiny external store: the setting arrives with `controller_config_response`
 * (useStreamPrivacyConfig, mounted once in ThemedApp); focus and visibility
 * come from window `blur`/`focus` and `visibilitychange`. On until the config
 * says otherwise.
 */
import { useEffect, useSyncExternalStore } from "react";
import socket from "/src/socket";

let enabled = true;
const listeners = new Set();
const notify = () => listeners.forEach((fn) => fn());

export function setBlankStreamsWhenUnfocused(value) {
  const next = value !== false;
  if (next !== enabled) {
    enabled = next;
    notify();
  }
}

const subscribe = (fn) => {
  listeners.add(fn);
  window.addEventListener("blur", fn);
  window.addEventListener("focus", fn);
  document.addEventListener("visibilitychange", fn);
  return () => {
    listeners.delete(fn);
    window.removeEventListener("blur", fn);
    window.removeEventListener("focus", fn);
    document.removeEventListener("visibilitychange", fn);
  };
};

/** True while camera frames must be black (setting on and window not in use). */
export const streamsBlanked = () =>
  enabled && (document.visibilityState === "hidden" || !document.hasFocus());

export function useStreamsBlanked() {
  return useSyncExternalStore(subscribe, streamsBlanked, () => false);
}

/** Keeps the setting in step with the controller config. Mount once. */
export function useStreamPrivacyConfig() {
  useEffect(() => {
    const onConfig = (data) =>
      setBlankStreamsWhenUnfocused(data?.config?.privacy?.blank_streams_when_unfocused);
    socket.on("controller_config_response", onConfig);
    return () => socket.off("controller_config_response", onConfig);
  }, []);
}
