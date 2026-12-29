import type { components as ApiComponents } from "@/lib/openapi.generated";

export type ReadFailureKind = "denied" | "not_found" | "timed_out" | "invalid_response" | "unavailable";
export type ReadResult<T> =
  | { state: "loaded"; data: T; observedAt: string }
  | { state: "unavailable"; kind: ReadFailureKind; status?: number };

export type Health = ApiComponents["schemas"]["HealthResponse"];
export type WorkflowHealth = ApiComponents["schemas"]["WorkflowHealthResponse"];

export type PaperExecutionControl = ApiComponents["schemas"]["PaperExecutionControlResponse"];
export type PaperExecutionCaseCheck = ApiComponents["schemas"]["PaperCaseCheckResponse"];
export type PaperExecution = ApiComponents["schemas"]["PaperExecutionResponse"];

export type PaperEntryQueueItem = ApiComponents["schemas"]["PaperEntryQueueItemResponse"];
export type PaperEntryQueue = ApiComponents["schemas"]["PaperEntryQueueResponse"];
export type PaperStrategyScorecard = ApiComponents["schemas"]["PaperStrategyScorecardResponse"];
export type PaperStrategyPath = ApiComponents["schemas"]["PaperStrategyPathResponse"];

export type StrategyLayers = ApiComponents["schemas"]["StrategyLayersResponse"];
export type RegimeSession = ApiComponents["schemas"]["RegimeSessionResponse"];
export type StrategyLayer = ApiComponents["schemas"]["StrategyLayerResponse"];
export type StrategyPosition = ApiComponents["schemas"]["StrategyPositionResponse"];
export type Activity = ApiComponents["schemas"]["ActivityResponse"];
export type ActivityEvent = ApiComponents["schemas"]["ActivityEventResponse"];
export type Performance = ApiComponents["schemas"]["PerformanceResponse"];
export type AccountPerformance = ApiComponents["schemas"]["AccountPerformanceResponse"];
export type StrategyHalves = ApiComponents["schemas"]["StrategyHalvesResponse"];
export type AccountHalf = ApiComponents["schemas"]["AccountHalfResponse"];
export type HalfLine = ApiComponents["schemas"]["HalfLineResponse"];
