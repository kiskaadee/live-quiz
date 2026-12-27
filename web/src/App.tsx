import { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  closeEarly,
  fetchSession,
  pauseAttempt,
  saveResponse,
  submitAttempt,
} from "./api";
import { QuestionCard } from "./components/QuestionCard";
import type { AttemptStatus, ResponsePayload, SessionDto } from "./types";

const NS_PER_SECOND = 1_000_000_000;

function formatRemaining(remainingNs: number): string {
  const totalSeconds = Math.max(0, Math.floor(remainingNs / NS_PER_SECOND));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  if (hours > 0) {
    return `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;
  }
  return `${pad(minutes)}:${pad(seconds)}`;
}

export function App() {
  const [session, setSession] = useState<SessionDto | null>(null);
  const [remainingNs, setRemainingNs] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [banner, setBanner] = useState<{
    kind: "error" | "info" | "warning";
    text: string;
  } | null>(null);
  const [terminalStatus, setTerminalStatus] = useState<AttemptStatus | null>(
    null,
  );
  const [authError, setAuthError] = useState<string | null>(null);
  const [actionBusy, setActionBusy] = useState(false);

  const loadSession = useCallback(async () => {
    try {
      const dto = await fetchSession();
      setSession(dto);
      setRemainingNs(dto.remaining_ns);
      setAuthError(null);
      if (dto.status !== "ACTIVE") {
        setTerminalStatus(dto.status);
      } else {
        setTerminalStatus(null);
      }
    } catch (err: unknown) {
      if (err instanceof ApiError) {
        if (err.status === 403) {
          setAuthError(err.message);
          setBanner({
            kind: "error",
            text: "Session invalid, expired, or paused. Relaunch from your learning CLI to continue.",
          });
        } else if (err.status === 409) {
          setBanner({ kind: "warning", text: err.message });
          if (err.message.toLowerCase().includes("timed out")) {
            setTerminalStatus("TIMED_OUT");
          }
        } else {
          setBanner({ kind: "error", text: err.message });
        }
      } else {
        setBanner({
          kind: "error",
          text: "Unable to reach the local quiz server.",
        });
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSession();
  }, [loadSession]);

  // Why: Page Visibility API resync (AC-TIM-05) — run local 1s countdown only while
  // visible and resync authoritative remaining_ns on return to visible without background polling.
  useEffect(() => {
    if (!session || session.timing.mode !== "timed" || terminalStatus !== null) {
      return;
    }

    let intervalId: number | null = null;

    const startTicking = () => {
      if (intervalId !== null) return;
      intervalId = window.setInterval(() => {
        setRemainingNs((prev) => {
          if (prev === null) return null;
          return Math.max(0, prev - NS_PER_SECOND);
        });
      }, 1000);
    };

    const stopTicking = () => {
      if (intervalId !== null) {
        window.clearInterval(intervalId);
        intervalId = null;
      }
    };

    if (document.visibilityState === "visible") {
      startTicking();
    }

    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void loadSession();
        startTicking();
      } else {
        stopTicking();
      }
    };

    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      stopTicking();
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [session, terminalStatus, loadSession]);

  const handleSaveResponse = useCallback(
    async (
      questionId: string,
      payload: ResponsePayload,
      status: "DRAFT" | "SUBMITTED",
    ) => {
      try {
        const result = await saveResponse(questionId, payload, status);
        setSession((prev) => {
          if (!prev) return prev;
          return {
            ...prev,
            responses: {
              ...prev.responses,
              [questionId]: {
                response_status: result.response_status,
                payload,
                updated_at: result.updated_at,
              },
            },
          };
        });
      } catch (err: unknown) {
        if (err instanceof ApiError && err.status === 403) {
          setAuthError(err.message);
          setBanner({
            kind: "error",
            text: "Session is no longer active. Please relaunch from your CLI.",
          });
        } else if (err instanceof ApiError && err.status === 409) {
          setBanner({ kind: "warning", text: err.message });
          if (err.message.toLowerCase().includes("timed out")) {
            setTerminalStatus("TIMED_OUT");
          }
        }
        throw err;
      }
    },
    [],
  );

  const handlePause = async () => {
    setActionBusy(true);
    try {
      const result = await pauseAttempt();
      setTerminalStatus(result.status);
      setBanner({
        kind: "info",
        text: "Session paused. Your saved answers are preserved. Resume from your learning CLI.",
      });
    } catch (err: unknown) {
      setBanner({
        kind: err instanceof ApiError && err.status === 409 ? "warning" : "error",
        text: err instanceof Error ? err.message : "Failed to pause session.",
      });
    } finally {
      setActionBusy(false);
    }
  };

  const handleCloseEarly = async () => {
    setActionBusy(true);
    try {
      const result = await closeEarly();
      setTerminalStatus(result.status);
      setBanner({
        kind: "info",
        text: "Session closed early. Your responses have been recorded.",
      });
    } catch (err: unknown) {
      setBanner({
        kind: err instanceof ApiError && err.status === 409 ? "warning" : "error",
        text: err instanceof Error ? err.message : "Failed to close session.",
      });
    } finally {
      setActionBusy(false);
    }
  };

  const handleSubmitAttempt = async () => {
    setActionBusy(true);
    try {
      const result = await submitAttempt();
      setTerminalStatus(result.status);
      setBanner({
        kind: "info",
        text: "Quiz submitted successfully. You may now return to your CLI for evaluation.",
      });
    } catch (err: unknown) {
      setBanner({
        kind: err instanceof ApiError && err.status === 409 ? "warning" : "error",
        text: err instanceof Error ? err.message : "Failed to submit quiz.",
      });
    } finally {
      setActionBusy(false);
    }
  };

  if (loading) {
    return (
      <main className="app-shell">
        <p className="loading-state">Loading session...</p>
      </main>
    );
  }

  if (authError && !session) {
    return (
      <main className="app-shell">
        <div className="state-card" role="alert">
          <h1>Session Unavailable</h1>
          <p>{authError}</p>
          <p className="muted">
            Launch or resume an active quiz session via <code>learningctl</code>{" "}
            to obtain a valid browser session link.
          </p>
        </div>
      </main>
    );
  }

  if (!session) {
    return (
      <main className="app-shell">
        <div className="state-card" role="alert">
          <h1>No Active Session</h1>
          <p>{banner?.text ?? "Could not load the active quiz session."}</p>
        </div>
      </main>
    );
  }

  const submittedCount = session.questions.filter(
    (q) => session.responses[q.id]?.response_status === "SUBMITTED",
  ).length;
  const totalCount = session.questions.length;
  const allSubmitted = totalCount > 0 && submittedCount === totalCount;
  const sessionLocked = terminalStatus !== null || authError !== null;

  return (
    <div className="app-shell">
      <header className="session-header">
        <div className="session-title-group">
          <h1 className="session-title">{session.title}</h1>
          <div className="session-meta">
            <span className="progress-indicator" data-testid="progress-indicator">
              {submittedCount} / {totalCount} submitted
            </span>
            <span className="timer-indicator" data-testid="timer-indicator">
              {session.timing.mode === "timed" && remainingNs !== null
                ? formatRemaining(remainingNs)
                : "Untimed"}
            </span>
          </div>
        </div>
        <div className="session-controls">
          <button
            type="button"
            className="btn"
            disabled={sessionLocked || actionBusy}
            onClick={handlePause}
          >
            Pause Session
          </button>
          <button
            type="button"
            className="btn btn-secondary"
            disabled={sessionLocked || actionBusy}
            onClick={handleCloseEarly}
          >
            Close Early
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={sessionLocked || actionBusy || !allSubmitted}
            onClick={handleSubmitAttempt}
          >
            Submit Quiz
          </button>
        </div>
      </header>

      {banner && (
        <div
          className={`banner banner-${banner.kind}`}
          role={banner.kind === "error" ? "alert" : "status"}
        >
          {banner.text}
        </div>
      )}

      {terminalStatus && (
        <div className="state-card terminal-card" data-testid="terminal-state">
          <h2>Session {terminalStatus.replace("_", " ")}</h2>
          <p className="muted">
            Attempt ID: <code>{session.attempt_id}</code>
          </p>
        </div>
      )}

      <main className="questions-list">
        {session.questions.map((question, idx) => {
          const existing = session.responses[question.id];
          return (
            <QuestionCard
              key={question.id}
              question={question}
              index={idx}
              initialStatus={existing?.response_status ?? "UNANSWERED"}
              initialPayload={existing?.payload ?? null}
              sessionLocked={sessionLocked}
              onSave={handleSaveResponse}
            />
          );
        })}
      </main>
    </div>
  );
}
