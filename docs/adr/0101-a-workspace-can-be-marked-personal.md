# ADR-0101: A workspace can be marked personal

Status: Accepted (2026-12-06, by Angelo; task 0c5e42dd, project mycelium,
branch 2.6; migration 0059), amended 2026-12-07 by Angelo: the personal
workspace is a mechanism a person may choose, not where personal data must
live. Supersedes [ADR-0007](0007-memory-hard-isolation-org-project.md).
Relates to: [ADR-0015](0015-rls-two-role-and-provisioning.md) (the workspace is
the row-level security boundary), [ADR-0100](0100-economic-data-is-the-owners.md)
(who reads what inside a workspace).

This record decides what makes a workspace personal (one member, and no
account-wide credential reaches it), where each rule is enforced, how its data
is erased, where personal data is written (in the project the person names,
which a personal workspace is one option for, not the rule), and what the
design does not protect against.

## Context

Mycelium is the owner's memory in every domain, health and training included,
and until now the MCP server's instructions forbade personal data because
nothing kept it from people it was not meant for. The reading boundary is the
workspace: row-level security isolates every table by `org_id` (notes, parts,
tasks, `kg_*`, `memory_blobs`, attachments, notifications), and everything in a
workspace is readable by each of its members, guests included.

ADR-0007 promised a harder boundary, per (workspace, project), and it was never
built. Measured on 2.6: the project is an assertion the caller makes
(`X-Project-Id`, an MCP argument), not a property of a principal; a note's
project lives in `note_tags`, not on the note; `memory_blobs` carries a project
term in its policy, the other content tables do not; and `kg_entity` is unique
per (workspace, type, name), so one entity is shared by every project of the
workspace and no owner column below the workspace can be correct for it.

Two things were missing to make a workspace a sufficient boundary for a person
who wants their data read by nobody else. Nothing stopped a second member from
being added to it. And an `account`-bound credential (the browser panel, a
device login) follows its holder into every workspace they belong to, so it
reached such a workspace like any other; on MCP, where the tenant is the
credential's home, one minted there read it on every call.

Where a given person's data goes is theirs to decide, and it does not follow
from the mechanism. The owner keeps their health and training project in their
ordinary workspace, beside their work (decided 2026-12-06, confirmed
2026-12-07): the sessions they open in that workspace read it, and for them
that is the point. The mechanism stays for a person, or a later decision, that
wants the stronger boundary.

## Decision

1. **A workspace can be marked personal.** `organizations.personal_owner_id`
   names its owner; NULL is an ordinary workspace. The foreign key is
   `ON DELETE NO ACTION`: `SET NULL` would turn a personal workspace into an
   ordinary one when its person went away, `CASCADE` would erase it as a side
   effect of removing a user row. The person's row cannot go before their
   personal workspace does.
2. **Its owner is its only member.** A trigger on `memberships` refuses a
   membership for anyone else, guests included; a trigger on `organizations`
   refuses marking while anyone else is a member, or when the person named is
   not an owner. Each takes a row lock the other conflicts with, so a member
   added while the workspace is being marked cannot pass both checks. The
   member service checks first and answers `workspace.personal_members_refused`;
   marking answers `workspace.personal_not_sole`. Marking removes nobody:
   who loses access is decided by removing them, knowingly.
3. **No account-wide credential reaches it, by any surface.**
   `credential_reaches_workspace(workspace, subject)` is false exactly when the
   subject is an `account`-bound agent token, or a capability token one of
   them minted, and the workspace is personal. `tenant_session` asks it
   whenever a session is opened with a credential as its actor subject, which
   is what every door does: the REST tenant context and the part-body stream
   (agent token), `POST /notes/quick-create` (agent token; it set the tenant
   by hand on a no-tenant session before this), the MCP tool sessions, id
   expansion and metering (agent token), the capability branch (capability
   token). The refusal is
   `agent.personal_workspace`, including for a credential minted in the
   workspace before it was marked. A person's own session carries no subject
   and is never refused. `GET /agent/workspaces` leaves a personal workspace
   out of what an account-wide credential is told it may act on.
4. **Credentials for the personal workspace itself keep working.** A
   `workspace`-bound token minted there, and an OAuth grant consented there
   (`ai_assistant_oauth_grants.org_id`, whose assistant is workspace-bound),
   are how the owner's own health connector reaches their data.
5. **No account-wide credential is minted from a personal workspace.**
   `agent_tokens.mint` refuses it, which covers an assistant's first secret, a
   rotation and a device login; the device approval refuses it first, so the
   person is told when they press the button. Code
   `agent.account_binding_personal`.
6. **The owner marks and unmarks.** `POST` and `DELETE
   /workspaces/{workspace_id}/personal`, owner only, reserved to a person.
   `personal` is on `WorkspaceSummaryOut` and `WorkspaceOut`; Settings →
   Workspace has the toggle and the switcher shows the marker.
7. **Retention is until the owner erases it.** Erasing is deleting the
   workspace (`DELETE /workspaces/{workspace_id}`): notes, tasks, memory
   blobs, knowledge-graph entities, attachments and memberships go by cascade,
   and the stored files are purged first. Deleting a person's only workspace
   is refused (`workspace.sole`) as for any workspace, so a person whose only
   workspace is the personal one creates another before erasing it.
8. **The agents are told where to write, not that a personal workspace is
   where personal data goes.** The MCP server's instructions say that
   personal data is written in the project the person names, is never copied
   out of the workspace it was read in, and that the agent asks when the
   workspace or the project is unclear. No project is wider than another: a
   project orders the work and does not restrict who reads it. That a
   workspace can be marked personal is the person's choice in Settings, so the
   instructions, which every session pays for within a fixed length, leave it
   out.

## Consequences

- The rule is the database's. A future path that adds a member or opens a
  session for a credential without the service-level checks is still refused,
  by a failed statement rather than a domain error.
- A browser panel or a device login connected from an ordinary workspace does
  not see the personal one, and says so per request. Connecting a tool to the
  personal workspace means minting a credential there.
- Unmarking is immediate and complete: account-wide credentials and new
  members reach the workspace again from the next request.
- Any future grant of a project across workspaces must refuse a personal
  workspace as either side.
- Personal data written in an ordinary workspace is read by every member of
  that workspace, as everything there is. A boundary per project inside a
  workspace does not exist (see Context) and would be its own decision.

## Known limit

One AI session that holds connectors to two workspaces, a personal one among
them, can read from one and write into the other. No design at the data layer closes that: both credentials are
legitimate, and what the session does with what it read is the session's.
Which connectors a session holds is the person's choice, and the instructions
tell the agent not to copy personal data across; they do not enforce it.

The isolation also stops at the workspace's own members, which is one person,
and at the people who administer the server and its database. It covers only
what is written in the personal workspace: data the person keeps in an ordinary
workspace has that workspace's readers.

## Rejected

- **A `personal_owner_id` column on the content rows** (notes, parts, tasks,
  blobs, entities): a boundary inside a shared workspace, enforced row by row
  across every table and every index, with `kg_entity` unable to carry it at
  all because one entity is shared by the whole workspace. The workspace is
  already the boundary every policy draws.
- **A `reads_personal` flag on credentials:** a second axis of reach that
  every surface would have to honour, and that the owner would have to set
  correctly on every credential. Binding the credential to the personal
  workspace says the same thing with the mechanism that already exists.
- **A project declared per session** as the reading boundary: ADR-0007's
  shape. The project is a caller's assertion, so a boundary built on it is a
  convention held up by the client.
- **Moving every person's personal data into a personal workspace** (the
  2026-12-06 reading of this record): the owner decided to keep their health
  and training project where it is, and a rule the data's owner does not want
  is not a protection of that owner.
