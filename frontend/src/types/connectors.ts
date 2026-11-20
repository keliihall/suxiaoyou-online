/** Connector (individual MCP server connection) types */

export interface LocalStartupApproval {
  required: boolean;
  approved: boolean;
  fingerprint: string | null;
  command: string[];
  cwd: string | null;
  environment_keys: string[];
  error: string | null;
}

export interface ConnectorInfo {
  id: string;
  name: string;
  url: string;
  type: "remote" | "local";
  description: string;
  category: string;
  enabled: boolean;
  connected: boolean;
  status:
    | "connected"
    | "disconnected"
    | "needs_auth"
    | "needs_approval"
    | "failed"
    | "disabled";
  error: string | null;
  tools_count: number;
  source: "builtin" | "custom";
  referenced_by: string[];
  auth_mode: "oauth_bearer" | "raw_authorization";
  credential_url: string;
  credential_configured: boolean;
  local_approval: LocalStartupApproval | null;
  /** Security profiles are optional for older engines and ordinary connectors. */
  integration?: "zap" | "pencheff" | string;
  transport?: string;
  connection_timeout?: number;
  tool_timeout?: number;
  allowed_targets?: string[];
  max_concurrent_jobs?: number;
  max_job_seconds?: number;
  max_jobs_per_day?: number;
}

export interface ConnectorConfiguration {
  url?: string;
  connection_timeout?: number;
  tool_timeout?: number;
  allowed_targets?: string[];
  max_concurrent_jobs?: number;
  max_job_seconds?: number;
  max_jobs_per_day?: number;
}

export interface ConnectorTestResult {
  success: boolean;
  error?: string | null;
  error_code?: string | null;
  tools_count?: number;
  protocol_version?: string;
}

export interface SecurityConnectorJob {
  id: string;
  connector_id: string;
  session_id: string;
  tool_name: string;
  status:
    | "queued"
    | "running"
    | "cancel_requested"
    | "succeeded"
    | "failed"
    | "cancelled"
    | "unknown";
  created_at: string;
  updated_at: string;
  error_code?: string | null;
  external_id?: string | null;
  artifacts: Array<{ path: string; name: string; mime_type: string }>;
  remote_stop_confirmed: boolean | null;
  /** Older engines omit this flag; acknowledgement always requires an explicit true. */
  requires_acknowledgement?: boolean;
}

export interface ConnectorsResponse {
  connectors: Record<string, ConnectorInfo>;
}
