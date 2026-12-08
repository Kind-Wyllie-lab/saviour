import { useEffect, useMemo, useState } from "react";
import useIsLoggedIn from "/src/hooks/useIsLoggedIn";
import { fmtTime } from "/src/basic/utils/sessionProtocol";
import { checkForSession, rigTestBlocked, scheduledPins, soundModulesOf } from "/src/basic/components/Protocol/protocolModules";
import { useProtocolLibrary } from "/src/basic/components/Protocol/protocolLibrary";
import ProtocolDesigner from "/src/basic/components/Protocol/ProtocolDesigner";
import { pinName } from "/src/basic/components/Protocol/pinNames";
import { ProtocolTestControls } from "/src/basic/components/Protocol/ProtocolTest";
import useProtocolTest from "/src/basic/components/Protocol/useProtocolTest";

// The New Session form's Protocol row: pick a library protocol for the
// session (or none), open the designer, and see whether it will run on the
// target's TTL and sound modules -- the same check the controller makes when
// the session is created (protocol_library.check_for_session, twin in
// protocolModules.js), so a protocol that would be refused blocks Create
// here first.

// onUseDuration(seconds): make the session a timed one of that length (the
// protocol's declared duration_s).
export default function SessionProtocolField({ value, onChange, targetModules, durationMinutes, onCheck,
  onUseDuration = null }) {
  const loggedIn = useIsLoggedIn();
  const library = useProtocolLibrary();
  const [designerOpen, setDesignerOpen] = useState(false);
  const items = library.items ?? [];
  const protocol = items.find((i) => i.name === value)?.protocol ?? null;
  // A remembered pick that's no longer in the library falls back to none.
  const missing = !!value && library.items !== null && !protocol;

  const check = useMemo(
    () => checkForSession(protocol, targetModules, durationMinutes),
    [protocol, targetModules, durationMinutes]);
  const ok = !missing && check.errors.length === 0;
  useEffect(() => { onCheck?.(ok); }, [ok, onCheck]);

  // The designer validates against, and tests on, the target's first TTL module.
  const ttlModule = targetModules.find((m) => String(m.type ?? "").includes("ttl")) ?? null;
  const soundModules = useMemo(() => soundModulesOf(targetModules), [targetModules]);
  const soundRecords = useMemo(
    () => targetModules.filter((m) => String(m?.type ?? "") === "sound"), [targetModules]);
  const protocolTest = useProtocolTest(ttlModule?.id ?? "none", soundRecords.map((m) => m.id));
  const why = (result) => rigTestBlocked({ result, ttl: ttlModule, sounds: soundRecords, loggedIn,
    scheduled: ttlModule ? scheduledPins(ttlModule) : [] });
  const renderTest = ttlModule || soundRecords.length ? (result, draft, block, mode) => (
    <ProtocolTestControls test={protocolTest.test} elapsed={protocolTest.elapsed}
      running={protocolTest.running}
      blocked={why(result)}
      onStart={() => protocolTest.start(draft, result)} onStop={protocolTest.stop}
      block={block} blockBlocked={block ? why(block.result) : null}
      onStartBlock={block ? () => protocolTest.start(block.protocol, block.result, block.at_s) : null}
      mode={mode} />
  ) : undefined;

  return (
    <>
      <div className="form-row">
        <label htmlFor="protocol-select">Protocol</label>
        <div className="protocol-pick">
          <select id="protocol-select" value={missing ? "" : value} onChange={(e) => onChange(e.target.value)}>
            <option value="">None</option>
            {items.map((i) => <option key={i.name} value={i.name}>{i.name}</option>)}
          </select>
          <button type="button" className="secondary-button" onClick={() => setDesignerOpen(true)}>
            {protocol ? "Edit…" : "Designer…"}
          </button>
        </div>
      </div>

      {missing && (
        <p className="form-warning">“{value}” isn't in the protocol library any more: pick another or None.</p>
      )}
      {protocol && Number(protocol.duration_s) > 0 && onUseDuration && (() => {
        const want = Number(protocol.duration_s);
        const same = durationMinutes !== null && Math.abs(durationMinutes * 60 - want) < 0.5;
        return (
          <p className="form-hint protocol-duration">
            This protocol runs for {fmtTime(want)}.{" "}
            {same ? "The session records for exactly that long." : (
              <button type="button" className="copy-btn" onClick={() => onUseDuration(want)}>
                Record for {fmtTime(want)} (timed session)
              </button>
            )}
          </p>
        );
      })()}
      {protocol && check.errors.map((e) => <p key={e} className="form-warning">{e}</p>)}
      {protocol && check.warnings.map((w) => <p key={w} className="form-warning">{w}</p>)}
      {protocol && ok && (
        <p className="form-ok">
          Protocol runs on {check.runs.map((r) => `${r.module.name || r.module.id} (${r.kind === "sound"
            ? `${r.cues} sound${r.cues === 1 ? "" : "s"} on output ${r.outputs.join(", ")}`
            : [...r.pins.map((p) => pinName(r.module.config?.ttl?.pins, p)),
              ...(r.strips ?? []).map((n) => `LED strip ${r.module.config?.ttl?.led_strips?.[n]?.label || n}`)]
              .join(", ") || "no steps"})`).join(", ")},
          {" "}last step at {fmtTime(check.durationS ?? 0, (check.durationS ?? 0) < 60)} from the start.
        </p>
      )}

      {designerOpen && (
        <ProtocolDesigner
          start={value && protocol ? { name: value } : {}}
          library={library}
          moduleLabel={ttlModule ? (ttlModule.name || ttlModule.id) : null}
          usedName={value || null}
          usedBadge="this session"
          scheduledPins={ttlModule ? scheduledPins(ttlModule) : []}
          pinConfigs={ttlModule?.config?.ttl?.pins ?? {}}
          moduleId={ttlModule?.id ?? null}
          soundModules={soundModules}
          canEdit={loggedIn}
          renderTest={renderTest}
          cursorT={protocolTest.cursor}
          useLabel="Use for this session"
          onUse={(p) => onChange(p.name)}
          onSaved={(...args) => {
            // A rename of the picked protocol keeps it picked.
            const [name, , previousName] = args;
            if (previousName && previousName === value) onChange(name);
          }}
          onClose={() => setDesignerOpen(false)}
        />
      )}
    </>
  );
}
