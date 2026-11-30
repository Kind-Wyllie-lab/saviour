/**
 * Rig-wide "blank camera frames when this tab is hidden" switch
 * (controller config `privacy.blank_streams_when_hidden`, default on).
 *
 * When on, every StreamImage clears to black as soon as the page is hidden
 * (another tab selected, window minimised) and redraws when it is shown, so a
 * frame isn't left sitting in a background tab for tab previews, task-switcher
 * thumbnails or capture tools. It can't stop a capture of a visible page:
 * browser policy on viewing machines is the real control.
 *
 * A tiny external store: the setting arrives with `controller_config_response`
 * (useStreamPrivacyConfig, mounted once in ThemedApp); visibility comes from
 * `visibilitychange`. Defaults to on until the config says otherwise.
 */
import { useEffect, useSyncExternalStore } from "react";
import socket from "/src/socket";

let enabled = true;
const listeners = new Set();
const notify = () => listeners.forEach((fn) => fn());

export function setBlankStreamsWhenHidden(value) {
  const next = value !== false;
  if (next !== enabled) {
    enabled = next;
    notify();
  }
}

const subscribe = (fn) => {
  listeners.add(fn);
  document.addEventListener("visibilitychange", fn);
  return () => {
    listeners.delete(fn);
    document.removeEventListener("visibilitychange", fn);
  };
};

/** True while camera frames must be blank (setting on and page hidden). */
export const streamsBlanked = () => enabled && document.visibilityState === "hidden";

export function useStreamsBlanked() {
  return useSyncExternalStore(subscribe, streamsBlanked, () => false);
}

/** Keeps the setting in step with the controller config. Mount once. */
export function useStreamPrivacyConfig() {
  useEffect(() => {
    const onConfig = (data) =>
      setBlankStreamsWhenHidden(data?.config?.privacy?.blank_streams_when_hidden);
    socket.on("controller_config_response", onConfig);
    return () => socket.off("controller_config_response", onConfig);
  }, []);
}
