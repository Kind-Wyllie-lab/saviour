// Shared by StreamGroupCard and the dashboard's layout code.

// How a group lays out: AudioMoth strips stack in one column by default,
// cameras in a near-square grid. `cols` 0 = that automatic choice.
export function groupColumns(widget) {
  const members = widget?.members ?? [];
  if (widget?.cols) return Math.max(1, Math.min(widget.cols, members.length || 1));
  const allMoths = members.length > 0 && members.every((m) => String(m.target).includes(":"));
  return allMoths ? 1 : Math.max(1, Math.ceil(Math.sqrt(members.length)));
}

export function groupTitle(widget) {
  if (widget?.title) return widget.title;
  const members = widget?.members ?? [];
  const allMoths = members.length > 0 && members.every((m) => String(m.target).includes(":"));
  return allMoths ? "AudioMoths" : `${members.length} streams`;
}

// A member whose picture can take any height (an AudioMoth spectrogram),
// as opposed to a camera, which keeps its shape.
export const isStretchy = (m) => String(m?.target).includes(":");

// Whether the group can be given a height by dragging its corner: only when
// something in it can take up the height.
export const groupStretches = (widget) => (widget?.members ?? []).some(isStretchy);

// Row sizes for a group that has been given a height: a row holding a
// camera keeps the camera's shape ("auto"); rows of spectrograms only share
// what's left.
export function groupRows(widget) {
  const members = widget?.members ?? [];
  const cols = groupColumns(widget);
  const rows = [];
  for (let i = 0; i < members.length; i += cols) {
    rows.push(members.slice(i, i + cols).every(isStretchy) ? "minmax(0, 1fr)" : "auto");
  }
  return rows.join(" ");
}
