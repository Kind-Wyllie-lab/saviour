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
