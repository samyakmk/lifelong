# Lifelong

Lifelong gives patients one place to follow lab results over time and gives clinical teams a way to manage corrections, redraws, and urgent follow-up. The [backend and data design](lifelong-backend-design.pdf) covers the production architecture, HIPAA safeguards, capacity assumptions, and field-by-field data model.

## Architecture

| Area | Runnable application | Production design |
| --- | --- | --- |
| Patient and staff access | Patients register with email and password. Web sessions use cookies and the member API issues bearer tokens. Staff sign in with an allowlisted Google account. | Patients use Sign in with Google through Identity Platform. API Gateway validates tokens for JSON requests. The HTTPS load balancer routes browser page requests to the web service, which checks the session cookie. Staff use Identity-Aware Proxy and MFA. The application enforces patient, delegate, role, and case permissions. |
| Lab intake and release | Staff register a kit, upload a synthetic JSON panel, and publish it. The patient sees the same released report on web and mobile. | Labs send HL7 v2 or FHIR results through Cloud Healthcare API. Pub/Sub and Cloud Tasks route work to Cloud Run. Clinical policy determines which verified normal results can be released automatically. Reviewers handle exceptions with AI triage support. Critical results have a separate acknowledgment and escalation workflow. |
| Storage and operations | Flask uses SQLite locally. Hosted patient and staff services share Cloud SQL for PostgreSQL with separate database grants. The staff portal records kit receipt, import, and publication. | Cloud SQL retains report versions, typed observations, and append-only audit events. Cloud Logging and Logs Explorer support investigations. Cloud Monitoring provides dashboards and alerts. BigQuery and Data Studio serve approved aggregate metrics. |

Use fictional patients and generated results in the runnable application. The design describes the access reviews, vendor agreements, risk analysis, and operating controls required before handling real patient data. For the current runtime and database configuration, see the [deployment guide](docs/google-cloud.md).

## Run locally

From the repository root, set up Python 3.12 and start the web app:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m baseline
```

Local data lives under `instance/`. To start with an isolated database, use `.venv/bin/python -m baseline --fresh`.

### Configure local staff sign-in

Create a Google OAuth web application with the exact redirect URI `http://localhost:5050/staff/google/callback`. Add the account you intend to use as a test user if the Google consent screen is in testing mode. Set these values in the environment or an ignored `.env` file in the repository root, then restart Flask. [Google OAuth setup](docs/google-cloud.md#configure-staff-google-sign-in)

```dotenv
LIFELONG_STAFF_GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
LIFELONG_STAFF_GOOGLE_CLIENT_SECRET=your-local-client-secret
LIFELONG_STAFF_GOOGLE_EMAIL=your-authorized-google-email
```

### Show lab results in the demo

1. Create a fictional member at `http://127.0.0.1:5050/join` and confirm the simulated order.
2. Open `http://localhost:5050/staff`, sign in, open the member’s order, and select **Use demo report**.
3. Select **Publish to member**, then refresh **Results** in the member tab.

**Use demo report** works on an order with a kit already registered. For a prepared trends and chat walkthrough, run `npm run demo:seed` before starting the local server. [Prepared member and API walkthrough](docs/member-api.md#ask-about-the-prepared-members-ldl-change) · [Mobile simulator setup](mobile/README.md)

### Upload and publish a 1,000-measurement file

This walkthrough exercises the upload limit of 1,000 measurements. Use `../helios-demo-reports/panel-1000.json` if you already have it. To generate a disposable file outside the repository:

```sh
mkdir -p ../helios-demo-reports
.venv/bin/python -m baseline.demo_reports ../helios-demo-reports/panel-1000.json \
  --kit DEMO-KIT-001 --report-id DEMO-REPORT-001
```

1. Open `http://127.0.0.1:5050/join` and create a member using a fictional name and an `example.test` email. Confirm the simulated order.
2. Open `http://localhost:5050/staff`, sign in with the authorized Google account, and open that member’s case. Pick the approved or booked order.
3. Upload `panel-1000.json` and select **Import draft**. Confirm the draft shows 1,000 measurements. Open member **Results** in the first tab and confirm it still shows **Reports pending**.
4. Upload the same file through **Verify replay**. The case still has one draft and one import event.
5. Select **Publish to member** and open **Activity log** to see who received, imported, and published the report. Refresh member **Results** to see the measurements.

You can reuse the file on another demo order.

## Synthetic upload format

Uploads accept UTF-8 JSON up to 384 KiB with 1–1,000 measurements. Use version 1 and set `synthetic` to `true`. The demo attaches the report to the order you opened and creates a kit ID internally when needed. Older files can include `kit_id` and `lab_report_id` as optional strings. Measurement codes must be unique in a report, values and bounds must be finite, and either reference bound may be `null`.

```json
{
  "schema_version": 1,
  "synthetic": true,
  "measurements": [
    {
      "code": "ldl",
      "name": "LDL cholesterol",
      "group": "Lipids",
      "value": 104,
      "unit": "mg/dL",
      "reference_low": null,
      "reference_high": 130
    }
  ]
}
```

## Local workflow and access controls

- **Attach results to the selected order.** Staff can import synthetic results on an approved or booked order. The app uses the order’s existing kit or creates a synthetic kit during import.
- **Keep writes consistent.** On PostgreSQL, lab mutations lock the target order so unrelated orders can progress concurrently. A transaction records the normalized measurements, internal report ID, payload digest, order transition, and activity events together. Replaying the same file preserves the original report, and each order accepts one report.
- **Require explicit release.** Publication updates the report, order, and activity log in one transaction. Member web and API lookups use the authenticated member’s ID and require publication. Staff sign in with a configured verified Google account, and staff write forms require CSRF tokens.
- **Limit data handling.** Use fictional members and generated measurements only. The import stores normalized fields and a digest without archiving the uploaded file. The activity log records workflow mutations. Chat uses local report lookup for members with a published lab import. Prepared synthetic fixtures can use the optional model integration.

## Checks

```sh
.venv/bin/python -m unittest discover -s tests -v
npm run build:web
npm --prefix mobile ci
npm --prefix mobile run typecheck
```

Tests cover lab validation, replay, rollback, draft isolation, publication, booking, and authentication. Install `requirements-cloud.txt` to include the hosted route tests.

## Capacity planning

The design assumes two panels per patient per year and 100 observations per panel. The burst estimate assumes 1% of patients each receive one panel in the same 15 minutes.

| Patients | Panels per year | Observations per year | Burst panels/sec | Burst observations/sec |
| ---: | ---: | ---: | ---: | ---: |
| 100,000 | 200,000 | 20 million | 1.1 | 110 |
| 10 million | 20 million | 2 billion | 111 | 11,100 |

These figures size the workload for testing. At 10 million patients, even a 10% manual-review rate would send about 5,480 cases a day to clinical staff. Validate staffing and release times alongside import throughput, database connections, and storage growth.

### Measured PostgreSQL benchmark

A six-worker Cloud SQL run in an isolated schema completed 24 imports and 24 concurrent reads using 1,000-measurement synthetic panels. The 95th percentile was 1.95 seconds for an import and 0.85 seconds for a published report read. Timings include the database connection and proxy. The run exercised the database path only.

Run `.venv/bin/python -m scripts.benchmark_lab` with a PostgreSQL test connection configured as in the [deployment guide](docs/google-cloud.md#initialize-cloud-sql). The benchmark creates and removes a disposable schema.

[Member JSON API](docs/member-api.md) · [Mobile simulator setup](mobile/README.md)
