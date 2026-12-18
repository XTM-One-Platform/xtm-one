# Integration sign-in handoff (#6106)

An OAuth integration's owner, or an administrator, can ask **one person** to
sign the integration in with **their own account** (a delegated OAuth sign-in),
without sharing the integration with them.

## Contract

| Step | What happens |
| --- | --- |
| Request | `POST /integrations/{id}/sign-in-handoff` `{user, message?, expires_in_days?}` or the agent tool `request_integration_sign_in(integration_id, user, message?, expires_in_days?)`. Owner or admin; OAuth integrations only; an active account. One pending handoff per integration (`integration_sign_in_handoffs`, unique on `integration_id`): a new request replaces it and the earlier signer is told. Expiry 1 to 30 days, 7 by default. |
| Grant | The row is the signer's **sign-in-only access**: `GET /integrations/{id}` answers them `sign_in_only: true` with name, provider, status and `can_authorize` only; `/authorize` and the OAuth callback accept them. Every other route reads through the visibility filter, which the handoff does not widen: tools, configuration, credentials, bindings, sharing and delete stay refused. The handoff is read only when the ordinary rule refuses, so no existing path changes. |
| Message | The signer gets a bell notification (`notify_web_user`, the platform's channels) with the requester's message and the link `/integrations/{id}`. No credential is ever carried. |
| Completion | The designated signer's successful callback calls `complete_on_sign_in` **before the commit**: the row is deleted in the same transaction, `oauth_token_owner_id` records the signer (when not the owner; a company-managed row is not moved to them), the requester is notified and the connect is audited. After the commit `integration.connected` is raised once (`integration_id`, `integration_name`, `provider`, `signer`, `requested_by`; the requesting agent is a participant). Anyone else's sign-in leaves the handoff pending. |
| Cancel and expiry | `DELETE /integrations/{id}/sign-in-handoff` or `cancel_integration_sign_in`; the autonomous tick (`expire_due_handoffs`) deletes expired rows. Both notify the signer and the requester and are audited. |
| Owner view | `GET /integrations` and `GET /integrations/{id}` carry `sign_in_handoff` (signer, requester, message, expiry) on every row the reader manages (owner or admin), so the integration page, which reads its row from the list, shows the pending request with **Ask them again** and **Cancel request**. The list reads every pending handoff in two queries (`describe_many`). The person is picked from the user directory, never typed. |
| Re-auth | When a delegated token later needs re-authorization, the owner re-issues the same handoff (the page's **Ask them again**). |

The audit log keeps every step (`details.sign_in_handoff`, `details.step`:
`requested`, `replaced`, `cancelled`, `expired`, `connected_and_revoked`).

Code: `app/services/integration_sign_in_handoff.py`, model
`app/models/integration_sign_in_handoff.py`, migration `i6106handoff1`, the
page's `SignInHandoffCard.tsx`.
