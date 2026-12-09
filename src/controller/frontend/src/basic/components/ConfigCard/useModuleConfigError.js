import { useCallback, useEffect, useRef, useState } from "react";
import socket from "/src/socket";

// A refused save carries no module id when it came from a bulk action
// ("apply to all"); count it for this card only if the card just sent one.
const UNTARGETED_WINDOW_MS = 10000;

/**
 * The controller's refusal of a config change for this module
 * (`module_config_error`, e.g. "Cannot change settings while this module is
 * recording"). Call `noteSent()` when the card emits a save; `onRefused` runs
 * when the refusal arrives (the card puts its edits back to unsaved). The
 * returned `error` is shown until the next save.
 */
export function useModuleConfigError(moduleId, onRefused) {
  const [error, setError] = useState(null);
  const sentAt = useRef(0);
  const onRefusedRef = useRef(onRefused);
  onRefusedRef.current = onRefused;

  useEffect(() => {
    const handler = (data = {}) => {
      const forUs = data.module_id
        ? data.module_id === moduleId
        : Date.now() - sentAt.current < UNTARGETED_WINDOW_MS;
      if (!forUs) return;
      setError(data.error || "The controller refused this change.");
      onRefusedRef.current?.();
    };
    socket.on("module_config_error", handler);
    return () => socket.off("module_config_error", handler);
  }, [moduleId]);

  const noteSent = useCallback(() => {
    sentAt.current = Date.now();
    setError(null);
  }, []);

  return { error, noteSent };
}
