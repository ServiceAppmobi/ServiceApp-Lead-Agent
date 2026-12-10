# ServiceApp WebService integration audit and read-only contract

Status: design/audit only. No production endpoint, credentials, database connection, or outbound messaging is enabled by this document.

## Findings from the current ServiceApp backend source

Repository reviewed: `ServiceAppmobi/ServiceApp-Backend`.

1. `ServiceController.GetServiceProviders` is a POST endpoint. Its implementation can call `registerApiRepository.InsertContact(...)` when the request's `placeType` is not the logged-in-user option. It is therefore not safe to use as a read-only provider-sync endpoint.
2. `ServiceController.GetPromotionRecipients` returns nearby CRM contacts (ID, display name, city, distance) based on coordinates. It does not filter by provider account, service category, provider availability, or marketing consent. It is not a provider directory and must not be used to populate the Agent's provider list.
3. `ProviderController.GetPendingOrders`, `GetAcceptedOrders`, `AcceptOrder`, and `MarkOrderAsPaid` are provider-account operations protected by the app's account-type authorization. They are not suitable for a server-to-server lead discovery integration.
4. The backend has an `ApiKeyAuthorizeAttribute` that checks the `Api-Key` request header when `ValidateApiKey` is enabled. This is not, by itself, proof that a dedicated machine identity or least-privilege scope exists. The OAuth/Bearer identity is also used by existing account-specific API flows.

## Required backend addition before any live sync

Add a separate, read-only server-to-server endpoint in the WebService, for example:

`GET /api/LeadAgent/Providers?serviceId=...&city=...&radiusKm=...`

The final route and response schema must be agreed with the backend maintainers; this is a proposed contract, not an existing route.

### Required controls

- Dedicated machine-to-machine credential, stored only in the Agent's secret store; never reuse a mobile user's bearer token or expose a key to a browser/client.
- Separate authorization policy/scope limited to provider-directory read access. Do not rely solely on a globally shared API key unless its scope, rotation, and exposure are explicitly reviewed.
- Read-only CRM query. No contact creation, order acceptance, payment marking, CRM updates, or writes of any kind.
- Filter by active/eligible provider, requested service category, geographic service area, and explicit consent/communication eligibility where applicable.
- Return only the minimum fields required for matching and permitted contact: stable provider ID, service IDs/categories, public/approved display name, city/neighborhood, coordinates or coarse distance, approved contact channel, active status, and consent/eligibility flags. Do not return customer/requester records.
- Pagination, bounded radius and result count, request rate limits, audit logging without credentials or unnecessary personal data, and documented error responses.
- HTTPS only; credential rotation and revocation procedure; no secrets in URLs, logs, repository files, or client applications.

## Required Agent-side controls before enabling sync

The current Agent has generic `AWS_PROVIDERS_API_URL` / `AWS_PROVIDERS_API_KEY` settings and an `aws_sync.py` adapter. However, the current adapter assumes a generic endpoint and also assumes a `POST {base-url}/events` route for outbound events. Neither route has been verified as an existing WebService API contract.

Before production use:

- Keep `DRY_RUN=true` and `ENABLE_TWILIO_ALERTS=false`.
- Do not configure `AWS_PROVIDERS_API_URL` to point at `GetServiceProviders` or `GetPromotionRecipients`.
- Do not enable the generic `/events` POST until a separately authenticated, documented write contract is approved. Prefer no write-back in the first integration phase.
- Reject provider records missing a stable CRM ID, a verified service-category mapping, or valid coordinates/service-area data. Do not invent a default neighborhood or coordinates for a live CRM record.
- Do not infer consent, provider status, or contact permission from the presence of a phone number or email address.
- Keep CRM synchronization separate from lead matching and from outbound messaging.
- Add contract tests using synthetic CRM fixtures; never use production customer or provider records in tests.
- Run a read-only staging test first and compare counts/sample IDs with an authorized CRM report before enabling any production schedule.

## Safe implementation sequence

1. Backend owner implements and documents the dedicated read-only endpoint and machine credential.
2. Agent adds an explicit adapter for that exact route/schema, with strict validation and no generic write-back.
3. Automated tests cover authentication failure, forbidden fields, missing IDs, invalid coordinates, category mapping, pagination, and consent suppression.
4. Staging-only read test; verify no CRM writes and no outbound messages.
5. Separate explicit approval is required before production sync or any messaging is enabled.

## Current decision

Integration is technically feasible, but there is no verified, safe provider-directory endpoint in the reviewed backend code. Do not connect the Agent to the existing search or promotion-recipient routes as a workaround. No production changes have been made.
