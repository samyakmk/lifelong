# Deploy Lifelong to Google Cloud

Deploy `lifelong` for the public website, member portal, and member API. Deploy `lifelong-staff` for `/staff`. Both services use the same Cloud SQL for PostgreSQL database with separate runtime identities and database logins. Staff sign in through Google. Lifelong verifies the ID token and grants staff access only to the configured verified email address. Use synthetic data with this demo.

Local development starts with `npm start` on port 5050 and uses the existing SQLite database. Restart Flask after changing the Google client settings. The Expo app can use its local API. The cloud database starts separately and receives writes from the hosted services.

## Set up the project

Run these commands from the repository root after signing in with `gcloud auth login`. Use a Google Cloud project with billing enabled.

```sh
PROJECT_ID=your-project-id
REGION=us-central1
INSTANCE=lifelong-postgres
DB_NAME=lifelong
MEMBER_SA="lifelong-run@$PROJECT_ID.iam.gserviceaccount.com"
STAFF_SA="lifelong-lab-staff@$PROJECT_ID.iam.gserviceaccount.com"

gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com sqladmin.googleapis.com \
  secretmanager.googleapis.com --project="$PROJECT_ID"

PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
gcloud iam service-accounts create lifelong-run --project="$PROJECT_ID"
gcloud iam service-accounts create lifelong-lab-staff --project="$PROJECT_ID"
for RUNTIME_ACCOUNT in "$MEMBER_SA" "$STAFF_SA"; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$RUNTIME_ACCOUNT" --role=roles/cloudsql.client
done
```

Grant **Cloud Run Builder** to the project's Cloud Build service account, and give the deployer permission to deploy from source and use the runtime service account. [Cloud Run deployment permissions](https://docs.cloud.google.com/run/docs/deploying-source-code)

## Initialize Cloud SQL

1. In Cloud SQL, create a PostgreSQL 17 instance called `lifelong-postgres` and a database called `lifelong` in the same region as Cloud Run. Set an admin password, enable backups and point-in-time recovery, and use public IP with an empty **Authorized networks** list for the authenticated connector setup below. [Cloud SQL connection setup](https://docs.cloud.google.com/sql/docs/postgres/connect-run)
2. Install the Cloud SQL Auth Proxy. Give the Google account running it the **Cloud SQL Client** role and run `gcloud auth application-default login`. Start the proxy with `cloud-sql-proxy --port 5433 PROJECT_ID:REGION:lifelong-postgres` in another terminal, substituting your project and region. [Cloud SQL Auth Proxy](https://docs.cloud.google.com/sql/docs/postgres/connect-auth-proxy)
3. Install the cloud Python dependencies and apply the schema as the database owner. The password prompt keeps the admin password out of shell history. The command can be rerun against the same database.

   ```sh
   .venv/bin/python -m pip install -r requirements-cloud.txt
   DB_HOST=127.0.0.1 DB_PORT=5433 DB_NAME="$DB_NAME" DB_USER=postgres \
     DB_PASSWORD="$(.venv/bin/python -c 'from getpass import getpass; print(getpass())')" \
     .venv/bin/python -m baseline --init-postgres
   ```

4. For a new database, connect as the database owner and create two runtime logins with distinct generated passwords. Use the `\password` prompts.

   ```sql
   CREATE ROLE lifelong_app LOGIN;
   \password lifelong_app
   CREATE ROLE lifelong_lab_staff LOGIN;
   \password lifelong_lab_staff
   GRANT USAGE ON SCHEMA public TO lifelong_app;
   GRANT SELECT, INSERT, UPDATE ON members, intakes, consents, purchases, orders,
       draw_slots, appointments, member_tokens TO lifelong_app;
   GRANT SELECT ON draw_centers, reports, report_measurements TO lifelong_app;
   GRANT USAGE ON SEQUENCE members_id_seq, consents_id_seq, purchases_id_seq,
       orders_id_seq, draw_slots_id_seq, appointments_id_seq TO lifelong_app;
   \i baseline/lab-access.postgres.sql
   ```

5. Store the login passwords under `lifelong-db-password` and `lifelong-lab-staff-db-password`. Use separate randomly generated cookie keys in `lifelong-member-secret` and `lifelong-staff-secret`. If you use the optional hosted fixture chat model, create `lifelong-chat-api-key`. Grant the member service account secret-level access to the member database, member session, and optional chat secrets. Grant the staff service account secret-level access to the staff database, staff session, and Google OAuth client secrets. [Cloud Run secrets](https://docs.cloud.google.com/run/docs/configuring/services/secrets)

## Configure staff Google sign-in

1. In **Google Auth Platform**, set up the consent screen. For a personal Google account, select **External** and add the authorized staff email under **Audience → Test users** while testing.
2. Under **Clients**, create a **Web application** client. Set its authorized redirect URI to `https://STAFF_HOST/staff/google/callback`, substituting the staff service’s hostname.
3. Set `LIFELONG_STAFF_GOOGLE_EMAIL` to the single allowed Google email and `LIFELONG_STAFF_GOOGLE_CLIENT_ID` to the client ID. Put the OAuth client secret in Secret Manager as `lifelong-staff-google-client-secret` and grant the staff service account access to it. [Google OpenID Connect setup](https://developers.google.com/identity/openid-connect/openid-connect)

## Deploy both services

The commands below deploy both services with Cloud Run authentication required. Omit the chat secret mapping if you are using local report lookup only. They use Google's deterministic service hostnames and the built-in Cloud SQL socket. [Cloud Run URLs](https://docs.cloud.google.com/run/docs/triggering/https-request)

```sh
CONNECTION="$PROJECT_ID:$REGION:$INSTANCE"
MEMBER_HOST="lifelong-$PROJECT_NUMBER.$REGION.run.app"
STAFF_HOST="lifelong-staff-$PROJECT_NUMBER.$REGION.run.app"
STAFF_GOOGLE_EMAIL="your-google-email"
STAFF_GOOGLE_CLIENT_ID="your-client-id.apps.googleusercontent.com"
DB_ENV="DB_HOST=/cloudsql/$CONNECTION,DB_NAME=$DB_NAME"

gcloud run deploy lifelong --source . \
  --project="$PROJECT_ID" --region="$REGION" --execution-environment=gen2 \
  --service-account="$MEMBER_SA" --add-cloudsql-instances="$CONNECTION" \
  --invoker-iam-check --no-allow-unauthenticated \
  --set-env-vars="LIFELONG_DEPLOYMENT=member,LIFELONG_TRUSTED_HOSTS=$MEMBER_HOST,DB_USER=lifelong_app,$DB_ENV" \
  --set-secrets="DB_PASSWORD=lifelong-db-password:1,FLASK_SECRET_KEY=lifelong-member-secret:1,CHATGPT_API_KEY=lifelong-chat-api-key:1"

gcloud run deploy lifelong-staff --source . \
  --project="$PROJECT_ID" --region="$REGION" --execution-environment=gen2 \
  --service-account="$STAFF_SA" --add-cloudsql-instances="$CONNECTION" \
  --invoker-iam-check --no-allow-unauthenticated \
  --set-env-vars="LIFELONG_DEPLOYMENT=staff,LIFELONG_TRUSTED_HOSTS=$STAFF_HOST,LIFELONG_STAFF_GOOGLE_EMAIL=$STAFF_GOOGLE_EMAIL,LIFELONG_STAFF_GOOGLE_CLIENT_ID=$STAFF_GOOGLE_CLIENT_ID,DB_USER=lifelong_lab_staff,$DB_ENV" \
  --set-secrets="DB_PASSWORD=lifelong-lab-staff-db-password:1,FLASK_SECRET_KEY=lifelong-staff-secret:1,LIFELONG_STAFF_GOOGLE_CLIENT_SECRET=lifelong-staff-google-client-secret:1"
```

1. Once you approve Internet access for an app sign-in page, open **Security** for its service and select **Allow public access**. Flask handles member authentication and enforces the Google account allowlist on staff routes. [Cloud Run public access](https://docs.cloud.google.com/run/docs/authenticating/public)
2. Visit the staff URL at `/staff` and use **Sign in with Google** with the configured account. Check that an unauthorized account cannot open staff pages and that the member host returns 404 for `/staff`.


## Upgrade an existing demo

1. Verify backups and point-in-time recovery. Apply the schema as the owner with `python -m baseline --init-postgres`. Create the staff login, apply `baseline/lab-access.postgres.sql`, and configure the staff runtime identity and secrets before routing traffic. Existing reports and orders remain available.
2. Stage an image with zero traffic. Verify `/readyz` for the staged services. Promote every member service that serves the shared database before activating staff imports. Verify member hosts return 404 for `/staff`. Promote the staff service and check its Google sign-in and lab workflow with synthetic data. [Cloud Run staged rollouts](https://docs.cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration)
3. After old revisions drain, remove their former member-role write privileges using the database owner. This prevents an old image from generating or publishing reports. Use revisions with explicit lab publication when rolling back.

   ```sql
   REVOKE INSERT, UPDATE, DELETE ON reports, report_measurements FROM lifelong_app;
   REVOKE USAGE, SELECT ON SEQUENCE reports_id_seq FROM lifelong_app;
   ```

4. Monitor Cloud Run latency and 5xx rates, Cloud SQL connections and CPU, database lock waits, and failed import attempts during the walkthrough. Staff can inspect successful actions in the order activity log. Keep any monitoring or support exports free of uploaded contents.
