import { useEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import type { TextBlockData } from "../types";

interface TextBlockProps {
  block: TextBlockData;
  scale: number; /* css pixels per page point */
  editing: boolean;
  editable: boolean; /* true while the text tool is active */
  onEdit(): void;
  onCommit(text: string): void;
}

/* One typed block on a page. Absolutely positioned in page coordinates,
   edited through a textarea overlay, committed on blur. */
export function TextBlock({
  block,
  scale,
  editing,
  editable,
  onEdit,
  onCommit,
}: TextBlockProps) {
  const [draft, setDraft] = useState(block.text);
  const ref = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (editing) {
      setDraft(block.text);
      /* focus after the textarea mounts */
      requestAnimationFrame(() => ref.current?.focus());
    }
  }, [editing, block.text]);

  const style: CSSProperties = {
    left: block.x * scale,
    top: block.y * scale,
    width: block.w * scale,
    fontSize: block.size * scale,
  };

  if (editing) {
    return (
      <textarea
        ref={ref}
        className="textblock editing"
        style={style}
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => onCommit(draft)}
        onPointerDown={(e) => e.stopPropagation()}
      />
    );
  }

  return (
    <div
      className={"textblock" + (editable ? " editable" : "")}
      style={style}
      onPointerDown={(e) => {
        if (editable) {
          e.stopPropagation();
          onEdit();
        }
      }}
    >
      {block.text}
    </div>
  );
}
