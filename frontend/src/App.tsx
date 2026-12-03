/**
 * App Component - Main application component with routing
 *
 * Dual-track routing system:
 * - /work/* - Work mode (WorkLayout with three-column layout) - All users
 * - /manage/* - Manage mode (ManageLayout with sidebar navigation) - Admin and Manager roles
 * - /login, /logout - Public routes
 *
 * Performance optimizations:
 * - Route-level code splitting with React.lazy
 * - Lazy-loaded page components reduce initial bundle size
 */

import React, { useEffect, Suspense, lazy } from 'react';
import { Routes, Route, Navigate, useNavigate, useLocation, Outlet } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Layout, WorkLayout, ManageLayout } from '@/components/layout';
import { Login } from '@/components/features/Login';
import { LogoutSuccess } from '@/components/features/LogoutSuccess';
import {
  LoadingOverlay,
  PageSkeleton,
  useToast,
  ToastHost,
  ConfirmHost,
  FeatureRouteGuard,
  PlatformAdminGuard,
} from '@/components/common';
import { useAuth, useTheme } from '@/hooks';
import { useAppStore } from '@/store';
import { t } from '@/i18n';
import { initializeQueryKeyRegistry } from '@/utils';
import { canAccessManageMode } from '@/utils/permissions';
import { isWorkspaceRoute } from '@/utils/urlUtils';
import { featureFlagsApi } from '@/api';

// Initialize query key registry on app load
initializeQueryKeyRegistry();

// Lazy-loaded page components for code splitting
// Each page is loaded only when navigated to, reducing initial bundle size
const Dashboard = lazy(() =>
  import('@/components/features/Dashboard').then((m) => ({ default: m.Dashboard }))
);
const Messages = lazy(() =>
  import('@/components/features/Messages').then((m) => ({ default: m.Messages }))
);
const Analysis = lazy(() =>
  import('@/components/features/Analysis').then((m) => ({ default: m.Analysis }))
);
const Report = lazy(() =>
  import('@/components/features/Report').then((m) => ({ default: m.Report }))
);
const Workspace = lazy(() =>
  import('@/components/features/Workspace').then((m) => ({ default: m.Workspace }))
);
const Sessions = lazy(() =>
  import('@/components/features/Sessions').then((m) => ({ default: m.Sessions }))
);
const Prompts = lazy(() =>
  import('@/components/features/Prompts').then((m) => ({ default: m.Prompts }))
);
const TrendAnalysis = lazy(() =>
  import('@/components/features/analysis/TrendAnalysis').then((m) => ({ default: m.TrendAnalysis }))
);
const AnomalyDetection = lazy(() =>
  import('@/components/features/analysis/AnomalyDetection').then((m) => ({
    default: m.AnomalyDetection,
  }))
);
const ROIAnalysis = lazy(() =>
  import('@/components/features/analysis/ROIAnalysis').then((m) => ({ default: m.ROIAnalysis }))
);
const UsageForecast = lazy(() =>
  import('@/components/features/analysis/UsageForecast').then((m) => ({
    default: m.UsageForecast,
  }))
);
const EnterpriseReport = lazy(() =>
  import('@/components/features/analysis/EnterpriseReport').then((m) => ({
    default: m.EnterpriseReport,
  }))
);
const ConversationHistory = lazy(() =>
  import('@/components/features/ConversationHistory').then((m) => ({
    default: m.ConversationHistory,
  }))
);
const RequestDashboard = lazy(() =>
  import('@/components/features/management/RequestDashboard').then((m) => ({
    default: m.RequestDashboard,
  }))
);
const UsageOverview = lazy(() =>
  import('@/components/work/UsageOverview').then((m) => ({ default: m.UsageOverview }))
);
const InsightsReport = lazy(() =>
  import('@/components/work/InsightsReport').then((m) => ({ default: m.InsightsReport }))
);
const PersonalFiles = lazy(() =>
  import('@/components/work/PersonalFiles').then((m) => ({ default: m.PersonalFiles }))
);
// Issue #3223: User alerts page for regular users
const UserAlerts = lazy(() =>
  import('@/components/work/UserAlerts').then((m) => ({ default: m.UserAlerts }))
);
const AutonomousDev = lazy(() =>
  import('@/components/features/AutonomousDev').then((m) => ({ default: m.AutonomousDev }))
);
const UserManagement = lazy(() =>
  import('@/components/features/management/UserManagement').then((m) => ({
    default: m.UserManagement,
  }))
);
const AuditCenter = lazy(() =>
  import('@/components/features/management/AuditCenter').then((m) => ({ default: m.AuditCenter }))
);
const QuotaAlerts = lazy(() =>
  import('@/components/features/management/QuotaAlerts').then((m) => ({ default: m.QuotaAlerts }))
);
const ComplianceMgmt = lazy(() =>
  import('@/components/features/management/ComplianceMgmt').then((m) => ({
    default: m.ComplianceMgmt,
  }))
);
const SecurityCenter = lazy(() =>
  import('@/components/features/management/SecurityCenter').then((m) => ({
    default: m.SecurityCenter,
  }))
);
const TenantManagement = lazy(() =>
  import('@/components/features/management/TenantManagement').then((m) => ({
    default: m.TenantManagement,
  }))
);
// Issue #3197: Tenant detail page
const TenantDetail = lazy(() =>
  import('@/components/features/management/TenantDetail').then((m) => ({
    default: m.TenantDetail,
  }))
);
const SSOSettings = lazy(() =>
  import('@/components/features/settings/SSOSettings').then((m) => ({ default: m.SSOSettings }))
);
const BrandingSettings = lazy(() =>
  import('@/components/features/settings/BrandingSettings').then((m) => ({
    default: m.BrandingSettings,
  }))
);
const AiAgentSettings = lazy(() =>
  import('@/components/features/settings/AiAgentSettings').then((m) => ({
    default: m.AiAgentSettings,
  }))
);
const ProjectManagement = lazy(() =>
  import('@/components/features/management/ProjectManagement').then((m) => ({
    default: m.ProjectManagement,
  }))
);
const RemoteMachineManagement = lazy(() =>
  import('@/components/features/management/RemoteMachineManagement').then((m) => ({
    default: m.RemoteMachineManagement,
  }))
);
const APIKeyManagement = lazy(() =>
  import('@/components/features/management/APIKeyManagement').then((m) => ({
    default: m.APIKeyManagement,
  }))
);
// Issue #3326: Encryption key management
const EncryptionKeyManagement = lazy(() =>
  import('@/components/features/management/EncryptionKeyManagement').then((m) => ({
    default: m.EncryptionKeyManagement,
  }))
);
// Issue #3500: External issuer policy management
const ExternalIssuerManagement = lazy(() =>
  import('@/components/features/management/ExternalIssuerManagement').then((m) => ({
    default: m.ExternalIssuerManagement,
  }))
);
// model-gateway (removable)
const ModelGatewayConfig = lazy(() =>
  import('@/components/features/management/ModelGatewayConfig').then((m) => ({
    default: m.ModelGatewayConfig,
  }))
);
const NotificationIntegration = lazy(() =>
  import('@/components/features/settings/NotificationIntegration').then((m) => ({
    default: m.NotificationIntegration,
  }))
);
const ForceChangePasswordModal = lazy(() =>
  import('@/components/features/ForceChangePasswordModal').then((m) => ({
    default: m.ForceChangePasswordModal,
  }))
);
const PolicyRulesManagement = lazy(() =>
  import('@/components/features/management/PolicyRulesManagement').then((m) => ({
    default: m.PolicyRulesManagement,
  }))
);

// Page loading fallback with skeleton
const PageLoader: React.FC = () => {
  return <PageSkeleton />;
};

// Create Query Client
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1 * 60 * 1000, // 1 minute
      retry: 1,
      refetchOnWindowFocus: true,
    },
  },
});

// Protected Route wrapper
const ProtectedRoute: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { isLoading, isAuthenticated } = useAuth();
  const location = useLocation();

  if (isLoading) {
    return <LoadingOverlay text={t('loading', useAppStore.getState().language)} />;
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" state={{ from: location }} replace />;
  }

  return <>{children}</>;
};

// Feature Flags Loader - Loads feature flags on app start
// This ensures flags are available before any route renders
const FeatureFlagsLoader: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const configLoaded = useAppStore((state) => state.configLoaded);
  const setPolicyEnabled = useAppStore((state) => state.setPolicyEnabled);
  const setModelGatewayEnabled = useAppStore((state) => state.setModelGatewayEnabled);
  const setRunTimelineEnabled = useAppStore((state) => state.setRunTimelineEnabled);
  const setConfigLoaded = useAppStore((state) => state.setConfigLoaded);
  const [loadError, setLoadError] = React.useState<boolean>(false);

  useEffect(() => {
    // Only load once
    if (configLoaded) return;

    const loadFlags = async () => {
      try {
        const flags = await featureFlagsApi.getFlags();
        setPolicyEnabled(flags.policy);
        setModelGatewayEnabled(flags.model_gateway);
        setRunTimelineEnabled(flags.run_timeline);
        setConfigLoaded(true);
        setLoadError(false);
      } catch (error) {
        console.error('Failed to load feature flags:', error);
        setLoadError(true);
        // Mark as loaded even on error to avoid infinite loading
        setConfigLoaded(true);
      }
    };

    loadFlags();
  }, [
    configLoaded,
    setPolicyEnabled,
    setModelGatewayEnabled,
    setRunTimelineEnabled,
    setConfigLoaded,
  ]);

  if (!configLoaded) {
    return <LoadingOverlay text={t('loading', useAppStore.getState().language)} />;
  }

  return (
    <>
      {loadError && (
        <div
          className="alert alert-warning alert-dismissible fade show m-3"
          role="alert"
          style={{ position: 'fixed', top: 0, left: 0, right: 0, zIndex: 9999 }}
        >
          <i className="bi bi-exclamation-triangle-fill me-2" />
          {t('featureFlagsLoadError', useAppStore.getState().language)}
          <button
            type="button"
            className="btn-close"
            onClick={() => setLoadError(false)}
            aria-label="Close"
          />
        </div>
      )}
      {children}
    </>
  );
};

// Legacy App Content (for backward compatibility with old routes)
const LegacyAppContent: React.FC = () => {
  const location = useLocation();
  const language = useAppStore((state) => state.language);

  // Get active section from path
  const getActiveSection = () => {
    const path = location.pathname.replace('/', '') || 'dashboard';
    return path;
  };

  // Section titles
  const sectionTitles: Record<string, string> = {
    dashboard: 'dashboard',
    messages: 'messages',
    analysis: 'analysis',
    management: 'management',
    sessions: 'sessions',
    prompts: 'prompts',
    report: 'report',
    workspace: 'workspace',
    security: 'security',
  };

  // Render section content
  const renderSection = () => {
    const section = getActiveSection();
    return (
      <Suspense fallback={<PageLoader />}>
        {section === 'dashboard' && <Dashboard />}
        {section === 'messages' && <Messages />}
        {section === 'analysis' && <Analysis />}
        {section === 'management' && <UserManagement />}
        {section === 'report' && <Report />}
        {section === 'workspace' && <Workspace />}
        {section === 'sessions' && <Sessions />}
        {section === 'prompts' && <Prompts />}
        {section === 'security' && <SecurityCenter />}
        {![
          'dashboard',
          'messages',
          'analysis',
          'management',
          'report',
          'workspace',
          'sessions',
          'prompts',
          'security',
        ].includes(section) && <Dashboard />}
      </Suspense>
    );
  };

  const activeSection = getActiveSection();

  return (
    <Layout
      activeSection={activeSection}
      title={t(sectionTitles[activeSection] || activeSection, language)}
    >
      {renderSection()}
    </Layout>
  );
};

// Redirect component shown when autonomous feature is disabled
const AutonomousDisabledRedirect: React.FC = () => {
  const navigate = useNavigate();
  const language = useAppStore((state) => state.language);
  const toast = useToast();

  useEffect(() => {
    toast.error(t('autoFeatureDisabled', language));
    navigate('/work', { replace: true });
  }, [navigate, language, toast]);

  return null;
};

// Work Mode Routes
const WorkRoutes: React.FC = () => {
  const location = useLocation();
  const autonomousEnabled = useAppStore((state) => state.autonomousEnabled);
  const configLoaded = useAppStore((state) => state.configLoaded);
  const isWorkspace = isWorkspaceRoute(location.pathname);

  return (
    <Suspense fallback={<PageLoader />}>
      <Routes>
        <Route
          path="/"
          element={
            <WorkLayout>
              {/* Workspace always mounted - hidden when other routes are active.
                display:contents makes children direct flex children of .work-main,
                preserving layout. display:none hides but keeps iframe in DOM. */}
              <div style={{ display: isWorkspace ? 'contents' : 'none' }}>
                <Workspace />
              </div>
              <div style={{ display: isWorkspace ? 'none' : 'contents' }}>
                <Outlet />
              </div>
            </WorkLayout>
          }
        >
          <Route index element={null} />
          <Route path="sessions" element={<Sessions />} />
          <Route path="prompts" element={<Prompts />} />
          <Route path="usage" element={<UsageOverview />} />
          <Route path="insights" element={<InsightsReport />} />
          <Route path="files" element={<PersonalFiles />} />
          {/* Issue #3223: User alerts page for regular users */}
          <Route path="alerts" element={<UserAlerts />} />
          {/* Wait for config to load before deciding autonomous route */}
          {configLoaded ? (
            autonomousEnabled ? (
              <Route path="autonomous" element={<AutonomousDev />} />
            ) : (
              <Route path="autonomous" element={<AutonomousDisabledRedirect />} />
            )
          ) : (
            <Route path="autonomous" element={<PageLoader />} />
          )}
          {/* Explicit /workspace route for session restore */}
          <Route path="workspace" element={null} />
          <Route path="*" element={<Navigate to="/work" replace />} />
        </Route>
      </Routes>
    </Suspense>
  );
};

// Manage Mode Routes

// Policy Route Guard - waits for config and checks feature flag
const PolicyRouteGuard: React.FC = () => {
  const policyEnabled = useAppStore((state) => state.policyEnabled);

  return (
    <FeatureRouteGuard enabled={policyEnabled} redirectPath="/manage/dashboard">
      <PolicyRulesManagement />
    </FeatureRouteGuard>
  );
};

const ManageRoutes: React.FC = () => {
  return (
    <ManageLayout>
      <Suspense fallback={<PageLoader />}>
        <Routes>
          {/* Overview */}
          <Route path="dashboard" element={<Dashboard />} />

          {/* Analysis */}
          <Route path="analysis" element={<Navigate to="/manage/analysis/trend" replace />} />
          <Route path="analysis/trend" element={<TrendAnalysis />} />
          <Route path="analysis/request-dashboard" element={<RequestDashboard />} />
          <Route path="analysis/anomaly" element={<AnomalyDetection />} />
          <Route path="analysis/roi" element={<ROIAnalysis />} />
          <Route path="analysis/forecast" element={<UsageForecast />} />
          <Route path="analysis/enterprise-report" element={<EnterpriseReport />} />
          <Route path="analysis/conversation-history" element={<ConversationHistory />} />
          <Route path="messages" element={<Messages />} />

          {/* Governance - Merged Pages */}
          <Route path="audit" element={<AuditCenter />} />
          <Route path="quota" element={<QuotaAlerts />} />
          <Route path="compliance" element={<ComplianceMgmt />} />
          <Route path="security" element={<SecurityCenter />} />
          <Route path="policy/rules" element={<PolicyRouteGuard />} />

          {/* Users */}
          <Route path="users" element={<UserManagement />} />
          {/* Issue #3197: Tenant routes with detail page */}
          <Route
            path="tenants"
            element={
              <PlatformAdminGuard>
                <Outlet />
              </PlatformAdminGuard>
            }
          >
            <Route index element={<TenantManagement />} />
            <Route path=":id" element={<TenantDetail />} />
          </Route>

          {/* Projects */}
          <Route path="projects" element={<ProjectManagement />} />

          {/* Remote Workspace */}
          <Route path="remote/machines" element={<RemoteMachineManagement />} />

          {/* Settings */}
          <Route path="settings/sso" element={<SSOSettings />} />
          <Route path="settings/branding" element={<BrandingSettings />} />
          <Route path="settings/api-keys" element={<APIKeyManagement />} />
          <Route path="settings/encryption-keys" element={<EncryptionKeyManagement />} />
          <Route path="settings/external-issuers" element={<ExternalIssuerManagement />} />
          <Route path="settings/ai-agent" element={<AiAgentSettings />} />
          <Route path="settings/notification-integration" element={<NotificationIntegration />} />
          <Route
            path="settings/smtp"
            element={
              <Navigate
                to="/manage/settings/notification-integration?section=channels&channel=email"
                replace
              />
            }
          />
          <Route path="settings/model-gateway" element={<ModelGatewayConfig />} />
          <Route
            path="settings/feishu"
            element={
              <Navigate
                to="/manage/settings/notification-integration?section=collaboration&platform=feishu"
                replace
              />
            }
          />

          {/* Default */}
          <Route path="*" element={<Navigate to="/manage/dashboard" replace />} />
        </Routes>
      </Suspense>
    </ManageLayout>
  );
};

// Main App Content (requires auth)
const AppContent: React.FC = () => {
  const { user } = useAuth();
  const userCanAccessManage = canAccessManageMode(user);

  // Sync app mode with URL on mount
  useEffect(() => {
    const path = window.location.pathname;
    if (path.startsWith('/work')) {
      useAppStore.getState().setAppMode('work');
    } else if (path.startsWith('/manage')) {
      useAppStore.getState().setAppMode('manage');
    }
  }, []);

  return (
    <>
      {/* Force change password modal - shown when must_change_password is true */}
      <Suspense fallback={null}>
        <ForceChangePasswordModal />
      </Suspense>

      <Routes>
        {/* Work Mode Routes - All users */}
        <Route path="/work/*" element={<WorkRoutes />} />

        {/* Manage Mode Routes - Admin and Manager roles */}
        <Route
          path="/manage/*"
          element={userCanAccessManage ? <ManageRoutes /> : <Navigate to="/work" replace />}
        />

        {/* Legacy Routes - redirect based on user role */}
        <Route
          path="/dashboard"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/dashboard" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route
          path="/messages"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/messages" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route
          path="/analysis"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/analysis" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route
          path="/management"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/users" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route
          path="/security"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/security" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route path="/workspace" element={<Navigate to="/work" replace />} />
        <Route path="/sessions" element={<Navigate to="/work/sessions" replace />} />
        <Route path="/prompts" element={<Navigate to="/work/prompts" replace />} />

        {/* Report - Keep as standalone for now */}
        <Route path="/report" element={<LegacyAppContent />} />

        {/* Default redirect - Admin/Manager goes to manage mode, others go to work mode */}
        <Route
          path="/"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/dashboard" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
        <Route
          path="*"
          element={
            userCanAccessManage ? (
              <Navigate to="/manage/dashboard" replace />
            ) : (
              <Navigate to="/work" replace />
            )
          }
        />
      </Routes>
    </>
  );
};

export const App: React.FC = () => {
  const theme = useTheme();

  // Apply theme on mount and change
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    // Bootstrap 5.3+ uses data-bs-theme for dark mode variables
    document.documentElement.setAttribute('data-bs-theme', theme);
    document.body.classList.toggle('dark-theme', theme === 'dark');
  }, [theme]);

  return (
    <QueryClientProvider client={queryClient}>
      <ToastHost />
      <ConfirmHost />
      <Routes>
        {/* Public routes */}
        <Route path="/login" element={<Login />} />
        <Route path="/logout" element={<LogoutSuccess />} />

        {/* Protected routes */}
        <Route
          path="/*"
          element={
            <ProtectedRoute>
              <FeatureFlagsLoader>
                <AppContent />
              </FeatureFlagsLoader>
            </ProtectedRoute>
          }
        />
      </Routes>
    </QueryClientProvider>
  );
};
