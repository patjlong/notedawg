/*
 * OfficeEditor (v1.7, refactored v1.10): full-screen DAWG OFFICE editing.
 *
 * The editor itself now lives in components/OfficeDoc so the same surface can
 * also run embedded in the split-pane scratchpad. This file is just the
 * full-screen chrome around it.
 */
import { useState } from "react";
import { OfficeDoc } from "../components/OfficeDoc";
import type { FileMeta } from "../types";

interface Props {
  file: FileMeta;
  onBack: () => void;
}

export function OfficeEditor({ file, onBack }: Props) {
  const [error, setError] = useState<string | null>(null);

  return (
    <div className="office-view">
      <header className="office-head">
        <button className="btn ghost" onClick={onBack}>
          Back
        </button>
        <span className="office-title">{file.name}</span>
        <span className="dim office-hint">Saves land here as new versions</span>
      </header>
      {error && (
        <p className="error-line">
          <button className="btn small ghost" onClick={onBack}>
            Back to files
          </button>
        </p>
      )}
      <OfficeDoc file={file} onError={setError} />
    </div>
  );
}
