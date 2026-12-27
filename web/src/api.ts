import type {
  AttemptLifecycleResult,
  ResponsePayload,
  SaveResponseResult,
  SessionDto,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

async function parseErrorResponse(response: Response): Promise<ApiError> {
  try {
    const data = (await response.json()) as {
      error?: { code?: string; message?: string };
    };
    const code = data?.error?.code ?? `HTTP_${response.status}`;
    const message =
      data?.error?.message ?? `Request failed with status ${response.status}`;
    return new ApiError(response.status, code, message);
  } catch {
    return new ApiError(
      response.status,
      `HTTP_${response.status}`,
      `Request failed with status ${response.status}`,
    );
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    credentials: "same-origin",
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });
  if (!response.ok) {
    throw await parseErrorResponse(response);
  }
  return (await response.json()) as T;
}

export function fetchSession(): Promise<SessionDto> {
  return requestJson<SessionDto>("/api/session", { method: "GET" });
}

export function saveResponse(
  questionId: string,
  payload: ResponsePayload,
  status: "DRAFT" | "SUBMITTED",
): Promise<SaveResponseResult> {
  return requestJson<SaveResponseResult>(
    `/api/session/responses/${encodeURIComponent(questionId)}`,
    {
      method: "PUT",
      body: JSON.stringify({ payload, status }),
    },
  );
}

export function submitAttempt(): Promise<AttemptLifecycleResult> {
  return requestJson<AttemptLifecycleResult>("/api/session/submit", {
    method: "POST",
  });
}

export function pauseAttempt(): Promise<AttemptLifecycleResult> {
  return requestJson<AttemptLifecycleResult>("/api/session/pause", {
    method: "POST",
  });
}

export function closeEarly(): Promise<AttemptLifecycleResult> {
  return requestJson<AttemptLifecycleResult>("/api/session/close-early", {
    method: "POST",
  });
}
