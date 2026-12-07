/**
 * API Module - Export all API clients
 */

export { apiClient, ApiClient } from './client';
export { dashboardApi } from './dashboard';
export type {
  TodayUsageResponse,
  SummaryResponse,
  TrendDataPoint,
  TrendResponse,
  HostsResponse,
} from './dashboard';
export { messagesApi } from './messages';
export type { MessagesResponse, ConversationHistory, ConversationMessage } from './messages';
export { sessionsApi } from './sessions';
export type {
  AgentSession,
  SessionMessage,
  SessionFilters,
  SessionsListResponse,
  SessionStatsResponse,
  SessionMessagesPage,
  MessageCursor,
} from './sessions';
export { authApi } from './auth';
export type { AuthCheckResponse, LoginRequest, LDAPLoginRequest, LoginResponse } from './auth';
export { adminApi } from './admin';
export type {
  AdminUser,
  CreateUserRequest,
  UpdateUserRequest,
  UpdateQuotaRequest,
  QuotaUsage,
  FeishuSyncResult,
  RestoreUserRequest,
  RestoreUserResponse,
  SoftDeletedUserConflict,
} from './admin';
export { governanceApi } from './governance';
export type {
  AuditLog,
  AuditLogFilters,
  AuditLogResponse,
  ContentFilterRule,
  CreateFilterRuleRequest,
  FilterCheckResult,
  SecuritySettings,
  PasswordPolicy,
  FilterStats,
  SensitiveKeyword,
  SensitiveKeywordsResponse,
  CreateSensitiveKeywordRequest,
  SensitiveKeywordsFilters,
  // SSRF Protection Status Types (Issue #3328)
  SsrfStatus,
  ResetSsrfConfigRequest,
  ResetSsrfConfigResponse,
} from './governance';
export { reportApi } from './report';
export type { MyUsageReport, DailyUsage } from './report';
export { workspaceApi } from './workspace';
export type { WorkspaceConfig, UserWebUIResponse, RemoteProject } from './workspace';
export { analysisApi } from './analysis';
export type {
  KeyMetrics,
  HourlyUsage,
  DailyHourlyUsage,
  PeakUsage,
  UserRanking,
  ConversationStats,
  ToolComparison,
  Recommendation,
  EnterpriseReportResponse,
  TrendItem,
  AnomalyItem,
  ToolBreakdown,
  HostBreakdown,
  EfficiencyMetricsResponse,
  ExportResponse,
} from './analysis';
export { promptsApi } from './prompts';
export type {
  PromptTemplate,
  PromptVariable,
  PromptListResponse,
  PromptFilters,
  CreatePromptRequest,
  UpdatePromptRequest,
  RenderPromptRequest,
  RenderPromptResponse,
  CategoryInfo,
} from './prompts';
export { alertsApi } from './alerts';
export type { Alert, AlertListResponse, NotificationPreferences } from './alerts';
export { complianceApi } from './compliance';
export type {
  ReportType,
  ComplianceReport,
  SavedReport,
  AuditPattern,
  AuditAnomaly,
  UserProfile,
  SecurityScore,
  AuditThresholds,
  RetentionRule,
  RetentionHistory,
  StorageEstimate,
  AppliedRule,
  RetentionReport,
} from './compliance';
export { roiApi } from './roi';
export type {
  ROIAssumptions,
  ROIMetrics,
  ROITrend,
  ROIBreakdown,
  CostBreakdown,
  DailyCost,
  OptimizationSuggestion,
  EfficiencyReport,
  RecommendationItem,
} from './roi';
export { tenantApi } from './tenant';
export type {
  Tenant,
  TenantPlan,
  TenantQuota,
  // Issue #3203: Export TenantSettings
  TenantSettings,
  CreateTenantRequest,
  UpdateTenantRequest,
  UpdateTenantQuotaRequest,
  TenantUsage,
  TenantStats,
  PlanQuota,
} from './tenant';
export { ssoApi } from './sso';
export type {
  ProviderType,
  SSOProvider,
  PredefinedProvider,
  RegisterProviderRequest,
  SSOProviderDetail,
  UpdateProviderRequest,
  SSOIdentity,
  SSOSession,
  TestConnectionCheck,
  TestConnectionResult,
} from './sso';
export { fetchApi } from './fetch';
export type { FetchStatus, FetchResponse } from './fetch';
export { insightsApi } from './insights';
export type {
  InsightSuggestion,
  InsightsUsageSummary,
  InsightsReport,
  InsightsHistoryItem,
  InsightsHistoryResponse,
  InsightsGenerateResponse,
} from './insights';
export { remoteApi } from './remote';
export type {
  RemoteMachine,
  MachineAssignment,
  ApiKey,
  ApiKeyModel,
  ApiKeyModelsResponse,
  StoreApiKeyRequest,
  UpdateApiKeyRequest,
  RemoteSession,
  RemoteSessionOutput,
  CreateRemoteSessionRequest,
  AgentRun,
  RunEvent,
  AgentApproval,
  RunTimelineParams,
  RunEventsResponse,
  RunApprovalsResponse,
  // Issue #3500: External Issuer Management
  ExternalIssuer,
  ExternalIdentityMapping,
  ExternalIssuerDetail,
  CreateExternalIssuerRequest,
  UpdateExternalIssuerRequest,
  CreateExternalIdentityMappingRequest,
} from './remote';
export { smtpConfigApi } from './smtpConfig';
export type {
  SMTPConfig,
  SMTPTestResult,
  EmailStatistics,
  SendTestEmailResult,
} from './smtpConfig';
// model-gateway (removable)
export { modelGatewayApi } from './modelGateway';
export type { ModelGatewayConfig, ModelGatewayTestResult } from './modelGateway';
// system settings
export { systemApi } from './system';
export type { SystemSettings, BrandingConfig } from './system';
// feature flags
export { featureFlagsApi } from './featureFlags';
export type { FeatureFlags } from './featureFlags';
// policy
export { policyApi, PolicyDisabledError } from './policy';
export type {
  PolicyType,
  PatternType,
  PolicyEffect,
  DecisionType,
  PolicyRule,
  PolicyDecision,
  CreatePolicyRuleRequest,
} from './policy';
