import { useCallback, useEffect, useState } from "react";
import socket from "/src/socket";
import { updateAvailable, parseVersion } from "/src/basic/utils/versions";

// Checks the release site (plans/rig-updates.md) for the newest SAVIOUR
// release *from this browser*, so a rig without internet can still be told
// about (and fetch) updates through the computer viewing it. The controller
// says where (update_info.release_url) and whether to check by itself
// (auto_check: once a day per browser). The last answer is kept in
// localStorage and shared by every user of this hook on the page.

const LS_KEY = "saviour_release_check";
const AUTO_EVERY_MS = 24 * 3600 * 1000;
const EVENT = "saviour:release-check";

const read = () => {
  try { return JSON.parse(localStorage.getItem(LS_KEY) || "null"); } catch { return null; }
};
const write = (v) => {
  try { localStorage.setItem(LS_KEY, JSON.stringify(v)); } catch { /* ignore */ }
  window.dispatchEvent(new Event(EVENT));
};

let inFlight = null;

async function fetchLatest(baseUrl) {
  const url = new URL("latest.json", baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`).toString();
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(`${r.status} from the release site`);
  const latest = await r.json();
  if (!parseVersion(latest?.tag)) throw new Error("The release site's answer isn't a release");
  return latest;
}

export default function useReleaseCheck() {
  const [info, setInfo] = useState(null); // update_info: running_version, release_url, auto_check
  const [result, setResult] = useState(read); // { at, url, latest?, error? }
  const [checking, setChecking] = useState(false);

  useEffect(() => {
    const onInfo = (d) => setInfo(d);
    socket.on("update_info", onInfo);
    socket.emit("get_update_info");
    const onChange = () => setResult(read());
    window.addEventListener(EVENT, onChange);
    return () => { socket.off("update_info", onInfo); window.removeEventListener(EVENT, onChange); };
  }, []);

  const baseUrl = info?.release_url;
  const check = useCallback(async () => {
    if (!baseUrl) return null;
    setChecking(true);
    try {
      inFlight ??= fetchLatest(baseUrl).finally(() => { inFlight = null; });
      const latest = await inFlight;
      write({ at: Date.now(), url: baseUrl, latest });
      return latest;
    } catch (e) {
      write({ at: Date.now(), url: baseUrl, latest: read()?.latest ?? null,
        error: e?.message === "Failed to fetch" ? "Couldn't reach the release site from this computer" : String(e?.message || e) });
      return null;
    } finally {
      setChecking(false);
    }
  }, [baseUrl]);

  // Once a day, if the controller allows it.
  useEffect(() => {
    if (!baseUrl || info?.auto_check === false) return;
    const last = read();
    if (!last || last.url !== baseUrl || Date.now() - (last.at || 0) > AUTO_EVERY_MS) check();
  }, [baseUrl, info?.auto_check, check]);

  const running = info?.running_version ?? null;
  const latest = result?.url === baseUrl ? result?.latest ?? null : null;
  return {
    running,
    latest,
    baseUrl,
    checkedAt: result?.at ?? null,
    error: result?.url === baseUrl ? result?.error ?? null : null,
    checking,
    check,
    available: !!latest && updateAvailable(running, latest.tag),
    isDevBuild: !!parseVersion(running)?.isDev,
  };
}
