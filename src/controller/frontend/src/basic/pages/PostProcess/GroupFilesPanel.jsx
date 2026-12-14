import React, { useEffect, useState } from "react";
import socket from "/src/socket";
import { formatUtc } from "/src/basic/utils/time";
import { formatBytes } from "../Recording/sessionFormat";

const UNGROUPED = "_ungrouped";

/**
 * Post-Process "File by box": file a session's recordings by each module's
 * Group (e.g. a habitat box) as hard links under <session>/by_group/, plus
 * an index.csv. Nothing is moved or copied (src/controller/session_groups.py).
 */
export default function GroupFilesPanel({ sessionName }) {
  const [info, setInfo] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [indexOnly, setIndexOnly] = useState(false);
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (!sessionName) return undefined;
    const onInfo = (d) => {
      if (d.session_name !== sessionName) return;
      setInfo(d);
      setError("");
      if (d.result) {
        setResult(d.result);
        setBusy(false);
      }
    };
    const onError = (d) => {
      if (d.session_name !== sessionName) return;
      setError(d.error || "Failed");
      setBusy(false);
    };
    socket.on("session_groups", onInfo);
    socket.on("session_groups_error", onError);
    setInfo(null);
    setResult(null);
    socket.emit("get_session_groups", { session_name: sessionName });
    return () => {
      socket.off("session_groups", onInfo);
      socket.off("session_groups_error", onError);
    };
  }, [sessionName]);

  const build = () => {
    setBusy(true);
    setError("");
    setResult(null);
    socket.emit("build_session_groups", { session_name: sessionName, index_only: indexOnly });
  };

  const groups = Object.entries(info?.groups || {});
  const named = groups.filter(([g]) => g !== UNGROUPED);

  return (
    <div className="pp-groups">
      <p className="pp-groups__intro">
        Files this session by each module&apos;s <b>Group</b> (set it to the box, e.g.
        {" "}<code>B01</code>, on each camera&apos;s settings) into
        {" "}<code>{sessionName}/by_group/&lt;group&gt;/</code>, with an
        {" "}<code>index.csv</code> listing every file. The files are linked, not
        copied: no extra space, and the original folders stay as they are. Microphone
        files go to the box their AudioMoth&apos;s label names.
      </p>

      {error && <div className="post-process__note post-process__note--warn">{error}</div>}
      {!info && !error && <div className="post-process__note">Reading the session…</div>}

      {info && (
        <>
          <table className="pp-groups__table">
            <thead>
              <tr><th>Group</th><th>Modules</th><th>Files</th><th>Size</th></tr>
            </thead>
            <tbody>
              {groups.map(([g, v]) => (
                <tr key={g} className={g === UNGROUPED ? "pp-groups__row--muted" : ""}>
                  <td>{g === UNGROUPED ? "No group" : g}</td>
                  <td>{v.modules.join(", ")}</td>
                  <td>{v.files}</td>
                  <td>{formatBytes(v.bytes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {named.length <= 1 && (
            <div className="post-process__note">
              {named.length === 0 ? "No module in this session has a group."
                : "Every module is in one group."} Set each camera&apos;s Group to its box
              before recording to file sessions by box.
            </div>
          )}

          <div className="pp-groups__actions">
            <label className="pp-groups__check">
              <input type="checkbox" checked={indexOnly}
                onChange={(e) => setIndexOnly(e.target.checked)} />
              {" "}index.csv only (no folders)
            </label>
            <button type="button" className="btn btn-small btn-primary"
              disabled={busy || groups.length === 0} onClick={build}>
              {busy ? "Filing…" : info.built_at ? "File again" : "File by group"}
            </button>
          </div>
          {info.built_at && !result && (
            <div className="pp-groups__meta">
              Last filed {formatUtc(info.built_at)}: <code>{sessionName}/by_group/</code>
            </div>
          )}
          {result && (
            <div className="post-process__note">
              Done: {result.files} files
              {result.linked ? `, linked into ${Object.keys(result.groups).length} group folders` : ", index only"}
              {" "}in <code>{sessionName}/by_group/</code>.
            </div>
          )}
        </>
      )}
    </div>
  );
}
