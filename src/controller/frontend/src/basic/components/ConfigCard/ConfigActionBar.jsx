import useIsLoggedIn from "/src/hooks/useIsLoggedIn";

/**
 * Shared footer for every config card — Save (+ optional Reset) plus a live
 * "unsaved changes / saved" status chip.
 *
 * Rendered as the last child of `.config-form`; CSS pins it
 * (`position: sticky; bottom: 0`, scoped to `.settings-card`) so it stays in
 * one screen position while you move between tabs of differing height instead
 * of riding up and down with the content.
 *
 * Props:
 *   onSave        fn                required
 *   onReset       fn | undefined    omit to hide the Reset button
 *   isDirty       bool              from useConfigForm — drives the chip + emphasis
 *   saveStatus    "idle"|"saving"|"saved"|"failed"   post-save sync state
 *   saveDisabled  bool              extra disable (e.g. module is RECORDING)
 *   resetLabel    string            default "Reset to Default"
 *   lockedReason  string | null     Save is off for this reason (the module is
 *                                   recording); edits stay in the form
 *   error         string | null     the controller refused the last save
 *                                   (module_config_error): shown instead of the chip
 */
function ConfigActionBar({
  onSave,
  onReset,
  isDirty = false,
  saveStatus = "idle",
  saveDisabled = false,
  resetLabel = "Reset to Default",
  error = null,
  lockedReason = null,
}) {
  const loggedIn = useIsLoggedIn();
  const needLogin = loggedIn ? undefined : "Login required for this action";
  const { saveOff, saveTitle } = saveButtonState({ loggedIn, isDirty, saveDisabled, lockedReason });

  let chip;
  if (error) {
    chip = (
      <span className="config-state-chip config-state-chip--failed config-state-chip--refused"
        title={error} role="alert">
        Not saved: {error}
      </span>
    );
  } else if (lockedReason) {
    chip = (
      <span className="config-state-chip config-state-chip--dirty config-state-chip--refused"
        title={lockedReason}>
        {isDirty ? `${lockedReason} · your changes are kept` : lockedReason}
      </span>
    );
  } else if (isDirty) {
    chip = <span className="config-state-chip config-state-chip--dirty">Unsaved changes</span>;
  } else if (saveStatus === "saving") {
    chip = <span className="config-state-chip config-state-chip--saving">Saving…</span>;
  } else if (saveStatus === "failed") {
    chip = <span className="config-state-chip config-state-chip--failed">Save failed</span>;
  } else if (saveStatus === "saved") {
    chip = <span className="config-state-chip config-state-chip--saved">✓ Saved</span>;
  } else {
    chip = <span className="config-state-chip config-state-chip--clean">✓ Up to date</span>;
  }

  return (
    <div className={`config-action-bar${isDirty ? " config-action-bar--dirty" : ""}`}>
      <button
        className="save-button"
        type="button"
        onClick={onSave}
        disabled={saveOff}
        title={saveTitle}
      >
        Save Config
      </button>
      {onReset && (
        <button
          className="reset-button"
          type="button"
          onClick={onReset}
          disabled={!loggedIn || !!lockedReason}
          title={needLogin ?? lockedReason ?? undefined}
        >
          {resetLabel}
        </button>
      )}
      <span className="config-action-bar-spacer" />
      {chip}
    </div>
  );
}

// One rule for both Save buttons: nothing to save when the form matches
// what's already stored, and never without a login or when the card says no.
function saveButtonState({ loggedIn, isDirty, saveDisabled, lockedReason = null }) {
  return {
    saveOff: saveDisabled || !!lockedReason || !loggedIn || !isDirty,
    saveTitle: !loggedIn ? "Login required for this action"
      : lockedReason ? `${lockedReason}: save once the recording stops`
      : !isDirty && !saveDisabled ? "No changes to save"
      : undefined,
  };
}

/**
 * The same Save as ConfigActionBar's, for the card header (left of the
 * actions menu), so a long card can be saved without scrolling to the
 * footer. Highlighted while there are unsaved changes.
 */
export function HeaderSaveButton({ onSave, isDirty = false, saveDisabled = false, lockedReason = null }) {
  const loggedIn = useIsLoggedIn();
  const { saveOff, saveTitle } = saveButtonState({ loggedIn, isDirty, saveDisabled, lockedReason });
  return (
    <button
      className={`save-button header-save-button${isDirty ? " header-save-button--dirty" : ""}`}
      type="button"
      onClick={onSave}
      disabled={saveOff}
      title={saveTitle ?? "Save Config"}
    >
      Save
    </button>
  );
}

export default ConfigActionBar;
