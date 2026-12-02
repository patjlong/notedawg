import type { ReactNode } from "react";
import { useApp } from "../state/appState";

const TOOLS = [
  { id: "pen", label: "Pen" },
  { id: "highlighter", label: "Mark" },
  { id: "eraser", label: "Erase" },
  { id: "text", label: "Text" },
  { id: "pan", label: "Pan" },
  { id: "select", label: "Select" },
] as const;

const COLORS = ["#1a1f26", "#2458e6", "#c81e3e", "#0d8a4f", "#e8a200"];

const SIZES = [
  { label: "S", value: 2 },
  { label: "M", value: 3.5 },
  { label: "L", value: 6 },
];

interface ToolbarProps {
  onUndo(): void;
  onAddPage(): void;
  onImport(): void;
  recordSlot?: ReactNode;
  feedbackSlot?: ReactNode;
}

/* Bottom bar on narrow screens, top bar on wide (see app.css). */
export function Toolbar({
  onUndo,
  onAddPage,
  onImport,
  recordSlot,
  feedbackSlot,
}: ToolbarProps) {
  const tool = useApp((s) => s.tool);
  const penColor = useApp((s) => s.penColor);
  const penSize = useApp((s) => s.penSize);
  const setTool = useApp((s) => s.setTool);
  const setPenColor = useApp((s) => s.setPenColor);
  const setPenSize = useApp((s) => s.setPenSize);

  return (
    <div className="toolbar">
      <div className="tool-group">
        {TOOLS.map((t) => (
          <button
            key={t.id}
            className={"tool-btn" + (tool === t.id ? " active" : "")}
            onClick={() => setTool(t.id)}
            title={t.label}
          >
            {t.label}
          </button>
        ))}
      </div>
      <div className="tool-group">
        {COLORS.map((c) => (
          <button
            key={c}
            className={"swatch" + (penColor === c ? " active" : "")}
            style={{ background: c }}
            onClick={() => setPenColor(c)}
            aria-label={`Ink color ${c}`}
          />
        ))}
      </div>
      <div className="tool-group">
        {SIZES.map((s) => (
          <button
            key={s.label}
            className={"tool-btn" + (penSize === s.value ? " active" : "")}
            onClick={() => setPenSize(s.value)}
            title={`Pen size ${s.label}`}
          >
            {s.label}
          </button>
        ))}
      </div>
      <div className="tool-group">
        <button className="tool-btn" onClick={onUndo} title="Undo last stroke">
          Undo
        </button>
        <button className="tool-btn" onClick={onAddPage} title="Add page after this one">
          +Page
        </button>
        <button className="tool-btn" onClick={onImport} title="Import a PDF deck">
          Import
        </button>
      </div>
      {recordSlot}
        {feedbackSlot && (
          <div className="tool-group tool-group-end">{feedbackSlot}</div>
        )}
    </div>
  );
}
