// Modules that share one Pi. A dual_camera Pi runs one module per camera
// connector, "<type>_<mac4>c<N>" (Module.generate_module_id), all at one IP.
// Same rule as the controller's facade.same_pi_cameras.

const INSTANCE_ID = /^(.+_[0-9a-f]{4})c(\d+)$/i;

/** {pi, index} for a per-camera module ID, else null. */
export function piInstance(id) {
  const m = INSTANCE_ID.exec(id ?? "");
  return m ? { pi: m[1], index: Number(m[2]) } : null;
}
