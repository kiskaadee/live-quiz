import { useEffect, useRef, useState } from "react";
import type {
  MappingQuestion,
  Question,
  ResponsePayload,
  ResponseStatus,
} from "../types";
import { CodeEditor } from "./CodeEditor";
import { RichContent } from "./RichContent";

interface QuestionCardProps {
  question: Question;
  index: number;
  initialStatus: ResponseStatus;
  initialPayload: ResponsePayload;
  sessionLocked: boolean;
  onSave: (
    questionId: string,
    payload: ResponsePayload,
    status: "DRAFT" | "SUBMITTED",
  ) => Promise<void>;
}

const AUTOSAVE_DEBOUNCE_MS = 600;

function getDefaultPayload(question: Question): ResponsePayload {
  switch (question.type) {
    case "select":
      return question.selection_mode === "single" ? "" : [];
    case "text":
      return "";
    case "code":
      return question.initial_buffer;
    case "mapping":
      if (question.mapping_mode === "order") {
        return question.items.map((item) => item.id);
      }
      return {};
  }
}

function isPayloadReadyForSubmit(
  question: Question,
  payload: ResponsePayload,
): boolean {
  if (payload === null) {
    return false;
  }
  switch (question.type) {
    case "select":
      if (question.selection_mode === "single") {
        return typeof payload === "string" && payload.length > 0;
      }
      return Array.isArray(payload) && payload.length > 0;
    case "text":
      return typeof payload === "string" && payload.trim().length > 0;
    case "code":
      return typeof payload === "string";
    case "mapping":
      if (question.mapping_mode === "order") {
        return (
          Array.isArray(payload) && payload.length === question.items.length
        );
      }
      if (typeof payload === "object" && !Array.isArray(payload)) {
        return question.items.every(
          (item) =>
            typeof payload[item.id] === "string" &&
            payload[item.id].length > 0,
        );
      }
      return false;
  }
}

function resolveOrderIds(
  question: MappingQuestion,
  payload: ResponsePayload,
): string[] {
  const validIds = new Set(question.items.map((item) => item.id));
  if (Array.isArray(payload)) {
    const kept = payload.filter((id) => validIds.has(id));
    const missing = question.items
      .map((item) => item.id)
      .filter((id) => !kept.includes(id));
    return [...kept, ...missing];
  }
  return question.items.map((item) => item.id);
}

export function QuestionCard({
  question,
  index,
  initialStatus,
  initialPayload,
  sessionLocked,
  onSave,
}: QuestionCardProps) {
  const [payload, setPayload] = useState<ResponsePayload>(() =>
    initialPayload !== null && initialPayload !== undefined
      ? initialPayload
      : getDefaultPayload(question),
  );
  const [status, setStatus] = useState<ResponseStatus>(initialStatus);
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const autosaveTimerRef = useRef<number | null>(null);
  const inFlightDraftRef = useRef(0);
  const statusRef = useRef<ResponseStatus>(initialStatus);
  statusRef.current = status;
  const sessionLockedRef = useRef(sessionLocked);
  sessionLockedRef.current = sessionLocked;

  const clearAutosaveTimer = () => {
    if (autosaveTimerRef.current !== null) {
      window.clearTimeout(autosaveTimerRef.current);
      autosaveTimerRef.current = null;
    }
  };

  // Sync external status updates (e.g., after visibility resync), without
  // clobbering a local draft awaiting debounced or in-flight autosave.
  useEffect(() => {
    setStatus(initialStatus);
    if (
      autosaveTimerRef.current === null &&
      inFlightDraftRef.current === 0 &&
      initialPayload !== null &&
      initialPayload !== undefined
    ) {
      setPayload(initialPayload);
    }
  }, [initialStatus, initialPayload]);

  useEffect(() => {
    if (sessionLocked) {
      clearAutosaveTimer();
    }
  }, [sessionLocked]);

  useEffect(() => {
    return () => {
      if (autosaveTimerRef.current !== null) {
        window.clearTimeout(autosaveTimerRef.current);
      }
    };
  }, []);

  const scheduleDraftAutosave = (nextPayload: ResponsePayload) => {
    clearAutosaveTimer();
    // Why: never autosave DRAFT once a question is SUBMITTED so we never trigger
    // a 409 downgrade error from the backend.
    if (sessionLocked || statusRef.current === "SUBMITTED") {
      return;
    }
    setSaveMessage("Saving draft...");
    autosaveTimerRef.current = window.setTimeout(() => {
      autosaveTimerRef.current = null;
      if (statusRef.current === "SUBMITTED" || sessionLockedRef.current) {
        return;
      }
      inFlightDraftRef.current += 1;
      setSaving(true);
      onSave(question.id, nextPayload, "DRAFT")
        .then(() => {
          if (statusRef.current !== "SUBMITTED") {
            setStatus("DRAFT");
            setErrorMessage(null);
            setSaveMessage("Draft saved");
          }
        })
        .catch((err: unknown) => {
          setSaveMessage(null);
          setErrorMessage(
            err instanceof Error ? err.message : "Failed to save draft",
          );
        })
        .finally(() => {
          inFlightDraftRef.current = Math.max(0, inFlightDraftRef.current - 1);
          setSaving(false);
        });
    }, AUTOSAVE_DEBOUNCE_MS);
  };

  const updatePayload = (nextPayload: ResponsePayload) => {
    setPayload(nextPayload);
    setErrorMessage(null);
    scheduleDraftAutosave(nextPayload);
  };

  const handleConfirm = async () => {
    clearAutosaveTimer();
    setSaving(true);
    setErrorMessage(null);
    try {
      await onSave(question.id, payload, "SUBMITTED");
      setStatus("SUBMITTED");
      setSaveMessage("Confirmed");
    } catch (err: unknown) {
      setErrorMessage(
        err instanceof Error ? err.message : "Failed to confirm answer",
      );
    } finally {
      setSaving(false);
    }
  };

  const badgeClass =
    status === "SUBMITTED"
      ? "status-badge status-submitted"
      : status === "DRAFT"
        ? "status-badge status-draft"
        : "status-badge status-unanswered";

  const canSubmit = !sessionLocked && isPayloadReadyForSubmit(question, payload);

  return (
    <section
      className="question-card"
      data-testid={`question-${question.id}`}
      aria-labelledby={`heading-${question.id}`}
    >
      <header className="question-header">
        <div className="question-title-row">
          <h2 id={`heading-${question.id}`} className="question-heading">
            Question {index + 1}
          </h2>
          <span className="question-type-tag">{question.type}</span>
          {question.chain_id && (
            <span className="question-chain-tag">Chain: {question.chain_id}</span>
          )}
        </div>
        <span className={badgeClass} data-testid={`status-${question.id}`}>
          {status}
        </span>
      </header>

      {question.stimulus && (
        <div className="question-stimulus">
          <RichContent content={question.stimulus} />
        </div>
      )}

      <div className="question-prompt">
        <RichContent content={question.prompt} />
      </div>

      <div className="question-input-area">
        {question.type === "select" && question.selection_mode === "single" && (
          <fieldset className="select-options" disabled={sessionLocked}>
            <legend className="sr-only">Choose one option</legend>
            {question.options.map((opt) => (
              <label key={opt.id} className="select-option-label">
                <input
                  type="radio"
                  name={`q-${question.id}`}
                  value={opt.id}
                  checked={payload === opt.id}
                  onChange={() => updatePayload(opt.id)}
                />
                <span>{opt.label}</span>
              </label>
            ))}
          </fieldset>
        )}

        {question.type === "select" &&
          question.selection_mode === "multiple" && (
            <fieldset className="select-options" disabled={sessionLocked}>
              <legend className="sr-only">Choose one or more options</legend>
              {question.options.map((opt) => {
                const selected = Array.isArray(payload) ? payload : [];
                const checked = selected.includes(opt.id);
                return (
                  <label key={opt.id} className="select-option-label">
                    <input
                      type="checkbox"
                      value={opt.id}
                      checked={checked}
                      onChange={() => {
                        const next = checked
                          ? selected.filter((id) => id !== opt.id)
                          : [...selected, opt.id];
                        updatePayload(next);
                      }}
                    />
                    <span>{opt.label}</span>
                  </label>
                );
              })}
            </fieldset>
          )}

        {question.type === "text" &&
          (question.multiline ? (
            <textarea
              className="text-input text-multiline"
              rows={6}
              disabled={sessionLocked}
              placeholder={question.placeholder ?? "Write your answer..."}
              value={typeof payload === "string" ? payload : ""}
              onChange={(e) => updatePayload(e.target.value)}
            />
          ) : (
            <input
              type="text"
              className="text-input"
              disabled={sessionLocked}
              placeholder={question.placeholder ?? "Write your answer..."}
              value={typeof payload === "string" ? payload : ""}
              onChange={(e) => updatePayload(e.target.value)}
            />
          ))}

        {question.type === "code" && (
          <CodeEditor
            language={question.language}
            readOnlyPreamble={question.read_only_preamble}
            value={typeof payload === "string" ? payload : question.initial_buffer}
            disabled={sessionLocked}
            ariaLabel={`Code answer for question ${index + 1}`}
            onChange={(nextCode) => updatePayload(nextCode)}
          />
        )}

        {question.type === "mapping" && question.mapping_mode === "order" && (
          <ol className="mapping-order-list" aria-label="Order items">
            {resolveOrderIds(question, payload).map((itemId, itemIdx, allIds) => {
              const item = question.items.find((it) => it.id === itemId);
              if (!item) return null;
              const move = (delta: number) => {
                const targetIdx = itemIdx + delta;
                if (targetIdx < 0 || targetIdx >= allIds.length) return;
                const next = [...allIds];
                [next[itemIdx], next[targetIdx]] = [
                  next[targetIdx],
                  next[itemIdx],
                ];
                updatePayload(next);
              };
              return (
                <li key={item.id} className="mapping-order-item">
                  <span className="mapping-item-label">{item.label}</span>
                  <div className="mapping-order-controls">
                    <button
                      type="button"
                      className="btn btn-small"
                      disabled={sessionLocked || itemIdx === 0}
                      onClick={() => move(-1)}
                      aria-label={`Move ${item.label} up`}
                    >
                      Up
                    </button>
                    <button
                      type="button"
                      className="btn btn-small"
                      disabled={sessionLocked || itemIdx === allIds.length - 1}
                      onClick={() => move(1)}
                      aria-label={`Move ${item.label} down`}
                    >
                      Down
                    </button>
                  </div>
                </li>
              );
            })}
          </ol>
        )}

        {question.type === "mapping" &&
          question.mapping_mode === "associate" && (
            <div className="mapping-associate-list">
              {question.items.map((item) => {
                const currentMap =
                  payload && typeof payload === "object" && !Array.isArray(payload)
                    ? payload
                    : {};
                return (
                  <label key={item.id} className="mapping-associate-row">
                    <span className="mapping-item-label">{item.label}</span>
                    <select
                      className="mapping-select"
                      disabled={sessionLocked}
                      value={currentMap[item.id] ?? ""}
                      onChange={(e) => {
                        const next: Record<string, string> = {
                          ...currentMap,
                          [item.id]: e.target.value,
                        };
                        updatePayload(next);
                      }}
                    >
                      <option value="">Select a match...</option>
                      {(question.targets ?? []).map((target) => (
                        <option key={target.id} value={target.id}>
                          {target.label}
                        </option>
                      ))}
                    </select>
                  </label>
                );
              })}
            </div>
          )}
      </div>

      <footer className="question-footer">
        <div className="question-save-state">
          {errorMessage && (
            <span className="inline-error" role="alert">
              {errorMessage}
            </span>
          )}
          {!errorMessage && saveMessage && (
            <span className="inline-status">{saveMessage}</span>
          )}
        </div>
        <button
          type="button"
          className="btn btn-primary"
          disabled={!canSubmit || saving}
          onClick={handleConfirm}
        >
          {status === "SUBMITTED" ? "Update Confirmed Answer" : "Confirm Answer"}
        </button>
      </footer>
    </section>
  );
}
