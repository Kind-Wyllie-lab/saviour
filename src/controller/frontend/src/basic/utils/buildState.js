// A module's place against the controller's build (module version sync,
// src/controller/module_build_sync.py). null when there's nothing to say.
const BADGES = {
  behind: { label: "OLD BUILD", cls: "danger", why: "Not on the controller's build: it updates automatically between recordings" },
  updating: { label: "UPDATING", cls: "muted", why: "Updating to the controller's build" },
  pinned: { label: "PINNED", cls: "warn", why: "Pinned (update.pinned): kept on its own build, not updated automatically" },
  needs_packages: { label: "NEEDS PACKAGES", cls: "danger", why: "On the controller's build, but missing Python packages" },
};

export function buildBadge(module) {
  const b = BADGES[module?.build_state];
  if (!b) return null;
  const detail = module.build_error ? `\n${module.build_error}` : "";
  return { label: b.label, cls: b.cls, title: `${b.why}${detail}` };
}
