import React from "react";
import "./StreamGroupCard.css";
import { groupColumns, groupRows, groupTitle } from "./groupLayout";


// A dashboard card holding several stream cards, moved and resized as one.
// `renderMember(member)` draws each member with the same card it has on its
// own tile. While arranging, the header offers the column count, a rename
// and Ungroup.
export default function StreamGroupCard({ widget, renderMember, arranging, onChange, onUngroup }) {
  const cols = groupColumns(widget);
  const members = widget.members ?? [];
  const rename = () => {
    const name = window.prompt("Group name (empty for the automatic one)", widget.title ?? "");
    if (name !== null) onChange?.({ title: name.trim() || undefined });
  };
  return (
    <div className="stream-group">
      <div className="dcard__head stream-group__head">
        <span className="stream-group__title" title={arranging ? "Double-click to rename" : undefined}
          onDoubleClick={arranging ? rename : undefined}>
          {groupTitle(widget)}
        </span>
        <span className="stream-group__count">{members.length}</span>
        {arranging && (
          <span className="stream-group__tools">
            <select className="stream-group__cols" value={widget.cols || 0} aria-label="Columns"
              title="Columns" onChange={(e) => onChange?.({ cols: Number(e.target.value) })}>
              <option value={0}>Auto</option>
              {[1, 2, 3, 4, 5, 6].filter((n) => n <= Math.max(1, members.length))
                .map((n) => <option key={n} value={n}>{n} col{n > 1 ? "s" : ""}</option>)}
            </select>
            <button type="button" className="stream-group__btn" onClick={rename}>Rename</button>
            <button type="button" className="stream-group__btn" onClick={onUngroup}
              title="Split the group back into separate cards">Ungroup</button>
          </span>
        )}
      </div>
      <div className="stream-group__grid"
        style={{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))`, "--group-rows": groupRows(widget) }}>
        {members.map((m) => (
          <div className="stream-group__cell" key={`${m.type}:${m.target}`}>{renderMember(m)}</div>
        ))}
      </div>
    </div>
  );
}
