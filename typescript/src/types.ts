/**
 * Type definitions for Zentinelle SDK.
 */

export type PolicyType =
  | 'rate_limit'
  | 'cost_limit'
  | 'pii_filter'
  | 'prompt_injection'
  | 'system_prompt'
  | 'model_restriction'
  | 'human_oversight'
  | 'agent_capability'
  | 'agent_memory'
  | 'data_retention'
  | 'audit_log';

export type Enforcement = 'enforce' | 'warn' | 'log' | 'disabled';

export type EventCategory = 'telemetry' | 'audit' | 'alert' | 'compliance';

export type Decision = 'allow' | 'deny' | 'ask' | 'pending_approval';

export type PolicyAction =
  | 'log'
  | 'alert'
  | 'warn'
  | 'steer'
  | 'redact'
  | 'require_approval'
  | 'block';

export interface ApprovalMetadata {
  request_id: string;
  status: string;
  expires_at?: string;
  timeout_seconds?: number;
  [key: string]: unknown;
}

export interface EnforcementInfo {
  action?: PolicyAction;
  block_level?: string;
  fallback_chain?: string[];
  steer_message?: string;
  escalation?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface ApprovalStatus {
  requestId: string;
  status: 'pending' | 'approved' | 'denied' | 'expired' | string;
  expiresAt?: string;
  approvalToken?: string;
  approvalExpiresAt?: string;
  reason?: string;
}

export interface FunctionalContract {
  expected_status?: string;
  max_turns?: number;
  max_cost_usd?: number;
  must_call_tools?: string[];
  must_not_error?: boolean;
  required_artifacts?: string[];
  [key: string]: unknown;
}

export interface AssertionCheckResult {
  assertion: string;
  passed: boolean;
  expected?: unknown;
  actual?: unknown;
}

export interface AssertionResult {
  eventId: string;
  agentId: string;
  status: string;
  passed: boolean;
  evaluated: number;
  passedCount: number;
  failedCount: number;
  results: AssertionCheckResult[];
  assertions: {
    evaluated: number;
    passed: number;
    failed: number;
    all_passed: boolean;
    results: AssertionCheckResult[];
  };
}

export interface AssertOutcomeOptions {
  status: string;
  contract?: FunctionalContract;
  turns?: number;
  costUsd?: number;
  toolsCalled?: string[];
  errors?: unknown[];
  artifacts?: string[];
  taskId?: string;
  sessionId?: string;
  userId?: string;
}

export interface PolicyConfig {
  id: string;
  name: string;
  type: PolicyType;
  enforcement: Enforcement;
  config: Record<string, unknown>;
  priority?: number;
}

export interface EvaluateResult {
  allowed: boolean;
  reason?: string;
  policiesEvaluated: Array<{
    name: string;
    type: string;
    passed: boolean;
    message?: string;
  }>;
  warnings: string[];
  context: Record<string, unknown>;
  /** Indicates if this result was returned due to fail-open mode (service unavailable) */
  failOpen?: boolean;
  decision?: Decision;
  action?: PolicyAction;
  blockLevel?: string;
  approvalRequestId?: string;
  approval?: ApprovalMetadata;
  enforcement?: EnforcementInfo;
}

export interface RegisterResult {
  agentId: string;
  apiKey?: string;
  config: Record<string, unknown>;
  policies: PolicyConfig[];
}

export interface ConfigResult {
  agentId: string;
  config: Record<string, unknown>;
  policies: PolicyConfig[];
  updatedAt: Date;
}

export interface SecretsResult {
  secrets: Record<string, string>;
  providers: Record<string, unknown>;
  expiresAt: Date;
}

export interface EventsResult {
  accepted: number;
  batchId: string;
}

export interface HeartbeatResult {
  acknowledged: boolean;
  configChanged: boolean;
  nextHeartbeatSeconds: number;
}

export interface ModelUsage {
  provider: string;
  model: string;
  inputTokens: number;
  outputTokens: number;
  estimatedCost?: number;
  cacheReadTokens?: number;
  cacheWriteTokens?: number;
  reasoningTokens?: number;
}

export interface Event {
  type: string;
  category: EventCategory;
  payload: Record<string, unknown>;
  timestamp: string;
  userId?: string;
}
