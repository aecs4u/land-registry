# Land Registry MCP user guide

This guide covers the Land Registry Model Context Protocol (MCP) server and
the tools registered by this package. When the shared `aecs4u-assistant-tools`
package is installed and an allowed host is configured, the app mounts the
Streamable HTTP server at `/mcp`. A deployment must install that package with
its `mcp` and `agent` extras and configure its MCP hostname allowlist.

## What the assistant can help with

The intended assistant can help you find cadastral parcels, review the data
available for a parcel, explain where figures come from, compare parcels,
prepare a parcel dossier, and manage your own saved parcels. It should use the
application's parcel API and source catalog rather than querying databases
directly.

The parcel API's live catalog is the authority for which data sections are
available in a deployment. Sections may include parcel identity and geometry,
valuation, buildings, addresses, demographic and economic context, hazards,
protection constraints, solar, terrain, and night lights. Some sections may be
unavailable for a particular parcel or region.

## Connecting

Connect an MCP client to `https://<land-registry-host>/mcp` (or the configured
app origin plus `/mcp`) after the operator enables the MCP mount. The server
authenticates every MCP request using the
same Land Registry session or bearer authentication as the app. It does not
accept an account ID supplied in tool arguments. A client must send the
authenticated session or bearer token on each request. If the client cannot
use the app's supported authentication method, it cannot access these tools.

For a production host, configure `LAND_REGISTRY_MCP_ALLOWED_HOSTS` and
`LAND_REGISTRY_MCP_ALLOWED_ORIGINS` as comma-separated exact host/origin
allowlists. `LAND_REGISTRY_PUBLIC_BASE_URL` also contributes its host and
origin. The MCP SDK keeps its localhost-only defaults when no production host
is configured, so deployed hostnames must be allowed explicitly.

The public Parcel API uses a separate `parcels:read` API key. That key is for
public parcel lookups and does not grant access to your saved parcels. See the
[Parcel API v2 guide](PUBLIC_API_V2.md) for its API-key details.

## Available tools

The authenticated server advertises these tools. Tool arguments are validated
by the shared typed service before Land Registry handlers run.

### Find and review parcels

| Proposed tool | Use |
|---|---|
| `search_parcels(query, limit=10)` | Search cadastral references, addresses, or municipalities. Review all candidates and select the intended parcel when results are ambiguous. |
| `get_parcel_profile(fid, sections=["basic", "geometry"])` | Read selected parcel API sections. Each section retains its availability and provenance metadata. |
| `explain_parcel_data(section?, field_name?)` | Explain a catalogued section or stable field using the live API field and source catalog. At least one argument is required. |
| `compare_parcels(fids, sections=["basic", "cadastral", "valuation"])` | Fetch the same sections for two to five parcels. Results remain grouped by parcel; the tool does not normalize or assert comparability. |

Example requests:

- “Find the parcel at Via Roma 12 in this municipality and show me the
  candidates.”
- “For the parcel I selected, summarize valuation, buildings, and addresses.”
- “What does this risk score measure, and is it parcel-level or municipal?”
- “Compare these two parcels on OMI valuation and flood coverage for the same
  period.”

### Run a scenario or create a dossier

| Proposed tool | Use |
|---|---|
| `calculate_solar_scenario(reference, fid?, scenario)` | Calculate municipal PV economics using the supplied system size and all financial assumptions. No assumptions are inferred from parcel geometry. |
| `generate_parcel_dossier(reference, fid?)` | Return the app's dossier download URL. Opening the link generates a PDF from current sources; it is not a stored report. |

Example requests:

- “Estimate a 5 kWp municipal solar scenario using these installation, energy,
  export, maintenance, degradation, discount, and lifetime assumptions: …”
- “Give me the dossier download link for this selected parcel.”

The dossier is an evidence-based summary of available data, not a cadastral
certificate, valuation, legal opinion, or engineering assessment. See the
[dossier documentation](PARCEL_DOSSIER.md) for the current report contract.

### Manage your saved parcels

| Proposed tool | Use |
|---|---|
| `list_saved_parcels(active_hazard=false)` | List only parcels saved to your authenticated account. |
| `save_parcel(reference, label?, notes?)` | Add a parcel to your account after the host confirms the exact requested change. |
| `update_saved_parcel(saved_parcel_id, label?, notes?, status?, priority?, tags?, is_favorite?)` | Update your own saved-parcel metadata after exact-call confirmation. At least one field is required. |
| `delete_saved_parcel(saved_parcel_id)` | Remove one of your saved parcels after exact-call confirmation. |

Saved-parcel tools are scoped to the signed-in user. All writes require a
host-generated approval bound to the exact tool name and arguments. If the app
host has not connected a confirmation flow, write calls fail closed. Hazard
alert preferences are not exposed by these tools because alerts may be disabled
by deployment configuration or storage readiness.

## Understanding results

Parcel data can combine sources with different dates and geographic resolutions.
Ask the assistant to show the source and period when a figure matters. A parcel
lookup can be partially successful: one section may be available while another
is missing or its source is unavailable.

Use these rules when interpreting answers:

- **Unavailable is not zero.** A missing value, missing record, or failed
  lookup must remain unavailable; it does not mean there are no buildings,
  hazards, or addresses.
- **Check geographic scope.** Municipality, province, nearby-area, and
  parcel-level values are different measures. A municipal risk index is
  contextual and is not a parcel loss estimate or probability.
- **Check coverage.** An empty protection-constraint result does not prove a
  parcel is unconstrained when coverage is partial or unknown.
- **Treat valuation as an estimate.** OMI ranges describe market quotations for
  a zone and period. They are not an appraisal. Confirm the area, property type,
  condition, and other assumptions before relying on a calculated total.
- **Keep solar assumptions visible.** Municipal solar potential is not a
  rooftop estimate. A parcel scenario depends on the assumptions supplied and
  the model and source information returned.
- **Respect source terms.** A source catalog entry helps identify provenance
  and reuse terms; it does not itself grant permission to redistribute source
  data.

If the assistant cannot identify a parcel unambiguously, select the correct
candidate before requesting an analysis. If a section is unavailable, the
assistant should explain the returned reason and avoid filling the gap with an
unsupported conclusion.

## Example end-to-end conversation

1. Ask the assistant to search for the cadastral reference or address.
2. Select the matching candidate using its municipality and cadastral details.
3. Request the parcel sections needed for your question.
4. Ask for source, period, scope, and coverage when interpreting the results.
5. Review and confirm any assumptions before running a valuation or solar
   scenario.
6. Ask for a dossier link or explicitly request a saved-parcel change. Confirm
   the exact change in the app if a confirmation prompt is shown.

## Agent integration

The package also provides `build_land_registry_agent(model=..., context=...)`
and `run_land_registry_agent(...)` for hosts that run an in-process PydanticAI
agent. The host chooses the model and provider credentials, creates
`ToolContext` from the authenticated user, and owns chat history. Each run has
bounded defaults of eight model requests and eight tool calls. This repository
does not expose a browser chat endpoint or select an LLM provider. A host that
needs write tools must pass user-confirmed exact calls into the agent context
or provide a request-scoped MCP approval bridge. The host can create a
short-lived exact-call token with `tool_approval_token()` and add it to the
authenticated request's `land_registry_approved_tool_calls` state; the server
consumes each token once.

## Related documentation

- [Parcel API v2](PUBLIC_API_V2.md) — request and response fields, source
  metadata, availability, and caveats.
- [Parcel dossier](PARCEL_DOSSIER.md) — report contents, inputs, and known
  limitations.
