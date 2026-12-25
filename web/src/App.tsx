import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { FocusProvider } from './lib/focus'
import { RequireAuth } from './components/RequireAuth'
import { OwnerOnly } from './components/OwnerOnly'
import { AppShell } from './components/AppShell'
import { LoginRoute } from './routes/LoginRoute'
import { RegisterRoute } from './routes/RegisterRoute'
import { VerifyEmailRoute } from './routes/VerifyEmailRoute'
import { ForgotPasswordRoute } from './routes/ForgotPasswordRoute'
import { ResetPasswordRoute } from './routes/ResetPasswordRoute'
import { TasksRoute } from './routes/TasksRoute'
import { TodayRoute } from './routes/TodayRoute'
import { SessionsRoute } from './routes/SessionsRoute'
import { AdminUsersRoute } from './routes/AdminUsersRoute'
import { AuthLayout } from './components/AuthLayout'
import { TrashRoute } from './routes/TrashRoute'
import { ClientsProjectsRoute } from './routes/ClientsProjectsRoute'
import { OpenOver } from './components/EntityDialogs'
import { WorkflowsRoute } from './routes/WorkflowsRoute'
import { GraphRoute } from './routes/GraphRoute'
import { SchedulerRoute } from './routes/SchedulerRoute'
import { EventsRoute } from './routes/EventsRoute'
import { TimeRoute } from './routes/TimeRoute'
import { DiaryRoute } from './routes/DiaryRoute'
import { AdvisoryRoute } from './routes/AdvisoryRoute'
import { BudgetsRoute } from './routes/BudgetsRoute'
import { EmailRoute } from './routes/EmailRoute'
import { BillingRoute } from './routes/BillingRoute'
import { MemoryRoute } from './routes/MemoryRoute'
import { NotesRoute } from './routes/NotesRoute'
import { GardenRoute } from './routes/GardenRoute'
import { GardenHealthRoute } from './routes/GardenHealthRoute'
import { GardenAuditRoute } from './routes/GardenAuditRoute'
import { GardenProposalRoute } from './routes/GardenProposalRoute'
import { GardenReviewRoute } from './routes/GardenReviewRoute'
import { InvoicesRoute } from './routes/InvoicesRoute'
import { NotificationsRoute } from './routes/NotificationsRoute'
import { ConfirmationLink, DecisionRoute, DecisionsRoute } from './routes/DecisionsRoute'
import { TagManagerRoute } from './routes/TagManagerRoute'
import { SettingsLayout } from './routes/SettingsLayout'
import { SettingsAccountRoute } from './routes/SettingsAccountRoute'
import { SettingsWorkspaceRoute } from './routes/SettingsWorkspaceRoute'
import { SettingsExtensionRoute } from './routes/SettingsExtensionRoute'
import { SettingsMethodsRoute } from './routes/SettingsMethodsRoute'
import { SettingsPlatformRoute } from './routes/SettingsPlatformRoute'
import { SettingsConnectionsRoute } from './routes/SettingsConnectionsRoute'
import { OAuthConsentRoute } from './routes/OAuthConsentRoute'
import { PrefixOrUuid, PrefixResolver } from './routes/PrefixResolver'

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route element={<AuthLayout />}>
          <Route path="/login" element={<LoginRoute />} />
          <Route path="/register" element={<RegisterRoute />} />
          <Route path="/verify-email" element={<VerifyEmailRoute />} />
          <Route path="/forgot-password" element={<ForgotPasswordRoute />} />
          <Route path="/reset-password" element={<ResetPasswordRoute />} />
        </Route>
        <Route element={<RequireAuth />}>
          {/* The focus belongs to the workspace and is made anew with it, so
              it sits inside the guard: above the routes, opening a session
              remounted the public page that was opening it. */}
          <Route
            element={
              <FocusProvider>
                <AppShell />
              </FocusProvider>
            }
          >
            {/* The home is Oggi: what waits for the person (task dae41bb8). */}
            <Route path="/" element={<Navigate to="/today" replace />} />
            <Route path="/today" element={<TodayRoute />} />
            <Route path="/tasks" element={<TasksRoute />} />
            <Route
              path="/tasks/:id"
              element={
                <PrefixOrUuid kind="task">
                  <OpenOver kind="task" />
                </PrefixOrUuid>
              }
            />
            <Route path="/t/:prefix" element={<PrefixResolver kind="task" />} />
            <Route path="/sessions" element={<SessionsRoute />} />
            <Route path="/trash" element={<TrashRoute />} />
            <Route path="/clients" element={<ClientsProjectsRoute />} />
            <Route path="/workflows" element={<WorkflowsRoute />} />
            <Route path="/graph" element={<GraphRoute />} />
            <Route path="/schedule" element={<SchedulerRoute />} />
            <Route path="/calendar" element={<EventsRoute />} />
            <Route path="/time" element={<TimeRoute />} />
            <Route path="/diary" element={<DiaryRoute />} />
            <Route path="/advisory" element={<AdvisoryRoute />} />
            <Route path="/budgets" element={<BudgetsRoute />} />
            <Route path="/email" element={<EmailRoute />} />
            <Route
              path="/billing"
              element={
                <OwnerOnly>
                  <BillingRoute />
                </OwnerOnly>
              }
            />
            <Route path="/memory" element={<MemoryRoute />} />
            <Route path="/notes" element={<NotesRoute />} />
            <Route
              path="/notes/:id"
              element={
                <PrefixOrUuid kind="note">
                  <OpenOver kind="note" />
                </PrefixOrUuid>
              }
            />
            <Route path="/n/:prefix" element={<PrefixResolver kind="note" />} />
            <Route path="/garden" element={<GardenRoute />} />
            <Route path="/garden/health" element={<GardenHealthRoute />} />
            <Route path="/garden/audit" element={<GardenAuditRoute />} />
            <Route path="/garden/review" element={<GardenReviewRoute />} />
            <Route path="/garden/review/:noteId" element={<GardenProposalRoute />} />
            <Route
              path="/invoices"
              element={
                <OwnerOnly>
                  <InvoicesRoute />
                </OwnerOnly>
              }
            />
            <Route path="/notifications" element={<NotificationsRoute />} />
            <Route path="/decisions" element={<DecisionsRoute />} />
            <Route path="/decisions/:id" element={<DecisionRoute />} />
            <Route path="/confirmations" element={<Navigate to="/decisions" replace />} />
            <Route path="/confirmations/:id" element={<ConfirmationLink />} />
            <Route path="/tags" element={<TagManagerRoute />} />
            {/* Settings is a section, not a page: account / workspace /
                platform are three different SCOPES and the tab you are on
                is what says which one you are editing. ``/settings`` keeps
                rendering the account panel so old links and bookmarks
                still land on something. */}
            <Route path="/settings" element={<SettingsLayout />}>
              <Route index element={<SettingsAccountRoute />} />
              <Route path="workspace" element={<SettingsWorkspaceRoute />} />
              <Route path="platform" element={<SettingsPlatformRoute />} />
              {/* Reached two ways: a person clicking through, and the
                  extension opening it with ?state=&id= to ask for a
                  credential. One page, so the disclosure of what is
                  being granted cannot differ between the two paths. */}
              <Route path="extension" element={<SettingsExtensionRoute />} />
              <Route path="connections" element={<SettingsConnectionsRoute />} />
              {/* A machine opens it with ?code= to be let in, as the
                  extension opens its own. */}
              <Route path="methods" element={<SettingsMethodsRoute />} />
            </Route>
            {/* The workspace surface moved into Settings; the old
                top-level route stays as a redirect. */}
            <Route
              path="/workspace"
              element={<Navigate to="/settings/workspace" replace />}
            />
            <Route path="/admin/users" element={<AdminUsersRoute />} />
            {/* Where /authorize sends an MCP host's user (ADR-0069). Inside
                the guard, so a signed-out person logs in and comes back to
                the same ?request=, and inside the shell, so the workspace
                switcher is there to pick where the assistant is created. */}
            <Route path="/oauth/consent" element={<OAuthConsentRoute />} />
          </Route>
        </Route>
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  )
}

export default App
