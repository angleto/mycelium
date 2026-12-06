import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { AttachmentSettings } from '../components/AttachmentSettings'
import { EstimatePresets } from '../components/EstimatePresets'
import { GmailConnect } from '../components/GmailConnect'
import { IssuerProfiles } from '../components/IssuerProfiles'
import { GardenDelegationSettings } from '../components/GardenDelegationSettings'
import { RetrievalSettings } from '../components/RetrievalSettings'
import { WorkspaceIdentityCard } from '../components/WorkspaceIdentityCard'
import { WorkspaceListCard } from '../components/WorkspaceListCard'
import { WorkspaceMembersCard } from '../components/WorkspaceMembersCard'
import { useMyWorkspace } from '../auth/useMyWorkspace'
import { useReadsEconomics } from '../auth/useReadsEconomics'
import { useWorkspaceRole } from '../auth/useSession'
import { canWriteWorkspace } from '../lib/workspaceChoice'

// Settings → Workspace: this tenant, and only this tenant.
//
// The page is ordered identity → people → lifecycle → configuration, so
// it always answers "which workspace am I changing?" before it offers
// anything that changes it.
//
// Everything under the configuration group is stored in the workspace's
// settings bag (or in org-scoped rows) and is therefore SHARED with
// every member: the mail account the workspace syncs, its invoicing issuers, its estimate presets, its
// retrieval thresholds, its attachment cap. Retrieval and attachments
// used to be reachable only by a platform admin in sudo mode even
// though the server has always gated them on the workspace OWNER —
// the gate here now matches the one the server enforces.
export function SettingsWorkspaceRoute() {
  const { t } = useTranslation()
  const { ws } = useMyWorkspace()
  const requested = useWorkspaceRole()
  const canWrite = canWriteWorkspace(ws?.my_role ?? 'member', requested)
  const readsMoney = useReadsEconomics() === true

  return (
    <>
      <WorkspaceIdentityCard />
      <WorkspaceMembersCard />
      <WorkspaceListCard />

      <section className="models-group" aria-labelledby="wsconf-group-title">
        <h2 id="wsconf-group-title">{t('wsmgr.configTitle')}</h2>
        <p className="hint">{t('wsmgr.configHint')}</p>
        {!canWrite && <p className="hint">{t('members.manageHint')}</p>}
        <GmailConnect />
        {/* AI assistants and MCP connections moved to their own tab; the
            pointer stays for whoever still looks for them here. */}
        <p className="hint">
          <Link to="/settings/connections">{t('connections.movedHere')}</Link>
        </p>
        {/* The issuers are the owner's (docs/adr/0100): the server refuses
            their reads to anyone else, so the panel is not offered. */}
        {readsMoney && <IssuerProfiles />}
        <EstimatePresets />
        <RetrievalSettings />
        <GardenDelegationSettings />
        <AttachmentSettings />
      </section>
    </>
  )
}
