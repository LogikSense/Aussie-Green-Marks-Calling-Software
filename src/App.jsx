import React, { Suspense, lazy } from 'react';
import { BrowserRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom';
import { AuthProvider, useAuth } from './auth/AuthProvider';
import { ThemeProvider } from './context/ThemeContext';
import AppShell from './components/layout/AppShell';
import { isModuleEnabled } from './lib/productSurface';
import { EmptyState, Button, Card, Spinner } from './components/ui';
import {
  ForgotPasswordPage,
  LoginPage,
  RegisterPage,
  ResetPasswordPage,
} from './pages/auth/AuthPages';
/**
 * Screens are loaded on demand.
 *
 * The charting library and the Twilio Voice SDK together are most of the
 * bundle, and both are needed by one screen each. Loading them eagerly made
 * every user download the softphone in order to look at a contact list.
 */
const DashboardPage = lazy(() => import('./pages/DashboardPage'));
const ContactsPage = lazy(() => import('./pages/ContactsPage'));
const CampaignsPage = lazy(() => import('./pages/CampaignsPage'));
const CampaignDetailPage = lazy(() =>
  import('./pages/CampaignsPage').then((module) => ({ default: module.CampaignDetailPage })),
);
const CallsPage = lazy(() => import('./pages/CallsPage'));
const CallDetailPage = lazy(() =>
  import('./pages/CallsPage').then((module) => ({ default: module.CallDetailPage })),
);
const NumbersPage = lazy(() => import('./pages/NumbersPage'));
const SupervisionPage = lazy(() => import('./pages/SupervisionPage'));
const InboxPage = lazy(() => import('./pages/InboxPage'));
const BillingPage = lazy(() => import('./pages/BillingPage'));
const DialerPage = lazy(() => import('./pages/DialerPage'));
const SettingsPage = lazy(() => import('./pages/SettingsPage'));
const AutomationsPage = lazy(() => import('./pages/AutomationsPage'));
const ProcessesPage = lazy(() => import('./pages/ProcessesPage'));
const ApiKeysPage = lazy(() =>
  import('./pages/SettingsPage').then((module) => ({ default: module.ApiKeysPage })),
);
const SuppressionsPage = lazy(() =>
  import('./pages/SettingsPage').then((module) => ({ default: module.SuppressionsPage })),
);
const TeamPage = lazy(() =>
  import('./pages/SettingsPage').then((module) => ({ default: module.TeamPage })),
);

/**
 * Routing.
 *
 * Every screen has a URL, so links work, the back button works, and a refresh
 * keeps you where you were. The previous application held the current screen in
 * `useState` and rendered a switch statement, which meant one URL for the whole
 * product and no way to link anyone to anything.
 */

function RequireAuth({ children }) {
  const { isAuthenticated, isLoading } = useAuth();
  const location = useLocation();

  if (isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center">
        <Spinner label="Restoring your session" />
      </div>
    );
  }

  if (!isAuthenticated) {
    // Remembered so signing in returns you to where you were headed.
    return <Navigate to="/login" replace state={{ from: location }} />;
  }

  return children;
}

/**
 * A module that is not part of this delivery has no page.
 * The screen stays in the application; naming it in VITE_ENABLED_MODULES
 * puts the route back.
 */
function RequireModule({ module, children }) {
  if (!isModuleEnabled(module)) return <NotFound />;
  return children;
}

/** Gates a route on a role, and explains rather than redirecting silently. */
function RequireRole({ role, children }) {
  const { hasRole } = useAuth();

  if (!hasRole(role)) {
    return (
      <Card>
        <EmptyState
          title="You do not have access to this"
          description={`This area is for ${role}s and above. Ask an administrator if you need it.`}
          action={
            <Button as="a" href="/" variant="outline">
              Back to the dashboard
            </Button>
          }
        />
      </Card>
    );
  }

  return children;
}

function NotFound() {
  return (
    <Card>
      <EmptyState
        title="Page not found"
        description="That link does not lead anywhere in the application."
        action={
          <Button as="a" href="/" variant="outline">
            Back to the dashboard
          </Button>
        }
      />
    </Card>
  );
}

export default function App() {
  return (
    <ThemeProvider>
      {/* Opting in to the v7 behaviours now: state updates wrapped in
          startTransition, and relative paths inside the splat route resolving
          the way v7 will. Adopting them here means the v7 upgrade is a version
          bump rather than a behavioural change, and it clears the console
          warnings that would otherwise train people to ignore warnings. */}
      <BrowserRouter
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <AuthProvider>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/register" element={<RegisterPage />} />
            <Route path="/forgot-password" element={<ForgotPasswordPage />} />
            <Route path="/reset-password" element={<ResetPasswordPage />} />

            <Route
              path="/*"
              element={
                <RequireAuth>
                  <AppShell>
                    <Suspense fallback={<Spinner label="Loading" />}>
                    <Routes>
                      <Route index element={<DashboardPage />} />

                      <Route path="contacts" element={<ContactsPage />} />
                      <Route path="suppressions" element={<SuppressionsPage />} />

                      <Route path="campaigns" element={<CampaignsPage />} />
                      <Route path="campaigns/:campaignId" element={<CampaignDetailPage />} />

                      <Route path="calls" element={<CallsPage />} />
                      <Route path="calls/:callId" element={<CallDetailPage />} />
                      <Route path="dialer" element={<DialerPage />} />
                      <Route path="processes" element={<ProcessesPage />} />

                      <Route path="numbers" element={<NumbersPage />} />
                      <Route
                        path="inbox"
                        element={
                          <RequireModule module="inbox">
                            <InboxPage />
                          </RequireModule>
                        }
                      />
                      <Route
                        path="billing"
                        element={
                          <RequireModule module="billing">
                            <BillingPage />
                          </RequireModule>
                        }
                      />
                      <Route
                        path="api-keys"
                        element={
                          <RequireModule module="api_keys">
                            <ApiKeysPage />
                          </RequireModule>
                        }
                      />
                      <Route path="settings" element={<SettingsPage />} />
                      <Route
                        path="rules"
                        element={
                          <RequireModule module="automations">
                            <RequireRole role="supervisor">
                              <AutomationsPage />
                            </RequireRole>
                          </RequireModule>
                        }
                      />

                      <Route
                        path="supervision"
                        element={
                          <RequireModule module="supervision">
                            <RequireRole role="supervisor">
                              <SupervisionPage />
                            </RequireRole>
                          </RequireModule>
                        }
                      />
                      <Route
                        path="team"
                        element={
                          <RequireModule module="team">
                            <RequireRole role="admin">
                              <TeamPage />
                            </RequireRole>
                          </RequireModule>
                        }
                      />

                      <Route path="*" element={<NotFound />} />
                    </Routes>
                    </Suspense>
                  </AppShell>
                </RequireAuth>
              }
            />
          </Routes>
        </AuthProvider>
      </BrowserRouter>
    </ThemeProvider>
  );
}
