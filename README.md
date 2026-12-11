# Lifelong

Lifelong is a synthetic lab-results demo. Staff register a received kit, import a validated JSON panel as a draft, and explicitly publish it to the member who owns the order. The member website and iOS app read the same published report.

The app uses Flask and SQLite locally. On Google Cloud, separate staff and member services run on Cloud Run and share Cloud SQL for PostgreSQL. The hosted staff and member database roles have separate grants. [Deployment and database setup](docs/google-cloud.md)

## Run the demo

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

### Import and publish a 1,000-measurement panel

Generate a disposable upload file outside the repository:

```sh
mkdir -p ../helios-demo-reports
.venv/bin/python -m baseline.demo_reports ../helios-demo-reports/panel-1000.json \
  --kit DEMO-KIT-001 --report-id DEMO-REPORT-001
```

1. Open `http://127.0.0.1:5050/join` and create a member using a fictional name and an `example.test` email. Confirm the simulated order.
2. Open `http://localhost:5050/staff`, sign in with the authorized Google account, and open that member’s case. Enter `DEMO-KIT-001` and select **Register received kit**. A booked order can use the same import flow.
3. Upload `panel-1000.json` and select **Import draft**. Confirm the draft shows 1,000 measurements. Open member **Results** in the first tab and confirm it still shows **Reports pending**.
4. Upload the same file through **Verify replay**. The case still has one draft and one import event. A report for a different kit or a conflicting version is rejected.
5. Select **Publish to member** and open **Activity log** to see who received, imported, and published the report. Refresh member **Results** to see the measurements.

For another walkthrough against the same database, use a new synthetic member and generate a panel with new kit and lab report IDs. For a prepared trends and chat walkthrough, run `npm run demo:seed` before starting the local server. [Prepared member and API walkthrough](docs/member-api.md#ask-about-the-prepared-members-ldl-change) · [iOS simulator](mobile/README.md)

## Lab report format

Uploads accept UTF-8 JSON up to 384 KiB with 1–1,000 measurements. Use version 1, set `synthetic` to `true`, and use unique `DEMO-` IDs. Match the `kit_id` to the kit registered on the selected order. Measurement codes must be unique in a report, values and bounds must be finite, and either reference bound may be `null`.

```json
{
  "schema_version": 1,
  "synthetic": true,
  "kit_id": "DEMO-KIT-001",
  "lab_report_id": "DEMO-REPORT-001",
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

## Data flow and access controls

- **Match the specimen.** Staff register a unique kit to one order. A member can book a draw, or staff can register a received at-home kit on an approved order. The selected case, order, and registered kit must agree before import.
- **Keep writes consistent.** On PostgreSQL, lab mutations lock the target order so unrelated orders can progress concurrently. A transaction records the normalized measurements, source report ID, payload digest, order transition, and activity event together. A replay of the same report ID and normalized payload is safe. Conflicting content or reuse of that report ID for another order is rejected.
- **Require explicit release.** Publication updates the report, order, and activity log in one transaction. Member web and API lookups use the authenticated member’s ID and require publication. Staff sign in with a configured verified Google account, and staff write forms require CSRF tokens.
- **Limit data handling.** Use fictional members and generated measurements only. The import stores normalized fields and a digest without archiving the uploaded file. The activity log records workflow mutations. Chat uses local report lookup for members with a published lab import. Prepared synthetic fixtures can use the optional model integration.

Handling real protected health information would require a HIPAA applicability and risk assessment, appropriate business associate agreements, and operating controls for access review, monitoring, retention, and incident response. [HHS cloud computing guidance](https://www.hhs.gov/hipaa/for-professionals/special-topics/health-information-technology/cloud-computing/index.html)

## Checks

```sh
.venv/bin/python -m unittest discover -s tests -v
npm run build:web
npm --prefix mobile ci
npm --prefix mobile run typecheck
```

Tests cover lab validation, replay, rollback, draft isolation, publication, booking, and authentication. Install `requirements-cloud.txt` to include the hosted route tests.

## PostgreSQL capacity check

The demo Cloud SQL run used six workers and an isolated synthetic schema. It completed 24 imports and 24 concurrent reads of 1,000-measurement panels. The 95th percentile was 1.95 seconds for import and 0.85 seconds for reading a published report. Timings include connection and proxy latency. Browser traffic, authentication, and Cloud Run cold starts were outside this benchmark.

At 100,000 members with two 1,000-measurement panels each per year, plan for 200 million measurement rows annually. If 1% of members receive a panel in the same 15-minute window, the intake rate is about 1.1 panels per second before retries. Validate the peak import rate, member reads, storage growth, and database connection budget together before committing to a capacity target. Use the [deployment guide](docs/google-cloud.md#upgrade-an-existing-demo) for readiness and monitoring.

Run `.venv/bin/python -m scripts.benchmark_lab` with a PostgreSQL test connection configured as in the [deployment guide](docs/google-cloud.md#initialize-cloud-sql). The benchmark creates and removes a disposable schema.

[Member JSON API](docs/member-api.md) · [iOS simulator](mobile/README.md)
