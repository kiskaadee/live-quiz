export type ResponseStatus = "UNANSWERED" | "DRAFT" | "SUBMITTED";
export type AttemptStatus =
  | "ACTIVE"
  | "PAUSED"
  | "COMPLETED"
  | "CLOSED_EARLY"
  | "TIMED_OUT";

export type ResponsePayload = string | string[] | Record<string, string> | null;

export interface TimingPolicy {
  mode: "timed" | "untimed";
  time_limit_seconds: number | null;
}

export interface SelectOption {
  id: string;
  label: string;
}

export interface MappingItem {
  id: string;
  label: string;
}

interface QuestionBase {
  id: string;
  prompt: string;
  objectives: string[];
  stimulus: string | null;
  chain_id: string | null;
}

export interface SelectQuestion extends QuestionBase {
  type: "select";
  selection_mode: "single" | "multiple";
  options: SelectOption[];
}

export interface TextQuestion extends QuestionBase {
  type: "text";
  multiline: boolean;
  placeholder: string | null;
}

export interface CodeQuestion extends QuestionBase {
  type: "code";
  language: string;
  read_only_preamble: string | null;
  initial_buffer: string;
}

export interface MappingQuestion extends QuestionBase {
  type: "mapping";
  mapping_mode: "order" | "associate";
  items: MappingItem[];
  targets: MappingItem[] | null;
}

export type Question =
  | SelectQuestion
  | TextQuestion
  | CodeQuestion
  | MappingQuestion;

export interface ResponseRecord {
  response_status: ResponseStatus;
  payload: ResponsePayload;
  updated_at: string;
}

export interface SessionDto {
  attempt_id: string;
  assessment_id: string;
  workspace_id: string;
  status: AttemptStatus;
  title: string;
  timing: TimingPolicy;
  accumulated_active_ns: number;
  time_limit_ns: number | null;
  remaining_ns: number | null;
  questions: Question[];
  responses: Record<string, ResponseRecord>;
}

export interface SaveResponseResult {
  attempt_id: string;
  question_id: string;
  response_status: "DRAFT" | "SUBMITTED";
  updated_at: string;
}

export interface AttemptLifecycleResult {
  attempt_id: string;
  assessment_id: string;
  workspace_id: string;
  status: AttemptStatus;
  accumulated_active_ns: number;
  time_limit_ns: number | null;
  terminated_at?: string;
}
