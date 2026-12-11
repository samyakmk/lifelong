# Member JSON API

Base URL for local development is `http://127.0.0.1:5050/api/v1`. Send `Content-Type: application/json` with request bodies. Sign-in and registration are public. Other endpoints require `Authorization: Bearer <access_token>`. Tokens are opaque, expire after 24 hours, and are revoked individually on sign-out. The API uses the same member accounts as web sign-in.

| Method and path | Request | Successful response |
| --- | --- | --- |
| `POST /auth/sign-in` | `{"email":"…","password":"…"}` | `access_token`, `token_type` (`Bearer`), and UTC `expires_at` |
| `GET /auth/register` | No credentials | `checkout_key`, `plan` (name, price, yearly visits), `questions` (keys and choices), and `consent_text` |
| `POST /auth/register` | `checkout_key`, `name`, `email`, `password`, `goal`, `prior_testing`, and `consent: "yes"` as JSON strings | `201` with the same session fields as sign-in. Creates a demo account and a baseline order ready to book. |
| `POST /auth/sign-out` | Bearer token | `204` |
| `GET /member` | Bearer token | `member` (ID, name, email), latest `order`, `next_step` (title and detail), `appointment`, and `demo_collection_wait_ms` (legacy field, always null). Order, next step, and appointment can be null. |
| `GET /member/slots` | Optional `?order_id=3`, defaults to the latest order | `order_id`, `status`, `draw_center` (name, address, timezone), and `slots` (ID and UTC start time). Slots are offered for approved orders. |
| `POST /member/book` | `{"order_id":3,"slot_id":1}` | `appointment` (ID, order and slot IDs, start time, draw center and visit prep). Retrying the same booking returns the same record. |
| `GET /member/reports` | Bearer token | `reports`, oldest collection first, and `demo_collection_wait_ms` (legacy field, always null) |
| `GET /member/reports/{id}` | Published report ID | `report` |
| `GET /member/trends` | Bearer token | `trends` with marker code, name, unit, dated points, and a nullable first-to-last `change` |
| `GET /member/insights` | Bearer token | `insights` with marker code, name, factual summary, change, and source points |
| `GET /member/chat` | Bearer token | `suggestions` for guided Q&A |
| `POST /member/chat` | `{"question":"What changed in my LDL cholesterol since my first test?"}` | `kind`, `answer`, `sources`, `suggestions`, and `mode` |

Each report includes an ID, order ID, draw kind, collection date, import and publication timestamps, summary, and measurements. Measurements include a stable code, name, group, value, unit, nullable reference bounds, and a reference flag of `below`, `within`, `above`, or `unavailable`. Trend and chat source points also carry the collection date, report ID, and order ID. A change has a signed `delta`, `unit`, and `direction` of `increased`, `decreased`, or `stable`. Trends group points by marker code and matching unit and compute changes only across comparable values.

Chat uses `mode: "report_lookup"` for members with a published lab import. It answers questions about first or latest values, changes, and reference ranges from published measurements locally. For prepared synthetic reports, a configured OpenAI Responses API key enables model answers. The request includes the question, up to 36 relevant dated readings, and comparable changes. The server resolves returned source IDs to the published measurements. If model output is unavailable, chat uses local lookup.

Errors have the form `{"error":{"code":"order_not_approved","message":"This order must be approved before booking."}}`. Use `400` for invalid input, `401` for failed sign-in or a missing, expired, or revoked bearer token, `404` for an unavailable or inaccessible order or report, and `409` for an invalid booking state or unavailable slot. Draft reports are private to staff and a request for one from the member API returns `404`.

For registration, `422` indicates validation errors and `409` indicates an existing account. Retry the same checkout key and credentials after an interrupted registration to recover the account without creating a second order.

## Book the new member

After public signup, the new order is `approved` and slots are immediately available for booking. Replace the sample sign-in values with the synthetic credentials used at signup.

```sh
LIFELONG_API=http://127.0.0.1:5050/api/v1
LIFELONG_TOKEN=$(curl -fsS "$LIFELONG_API/auth/sign-in" \
  -H 'Content-Type: application/json' \
  -d '{"email":"fresh@example.test","password":"your-demo-password"}' \
  | .venv/bin/python -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

LIFELONG_BOOKING=$(curl -fsS "$LIFELONG_API/member/slots" -H "Authorization: Bearer $LIFELONG_TOKEN" \
  | .venv/bin/python -c 'import json, sys; data=json.load(sys.stdin); print(json.dumps({"order_id":data["order_id"], "slot_id":data["slots"][0]["id"]}))')
curl -fsS "$LIFELONG_API/member/book" -H "Authorization: Bearer $LIFELONG_TOKEN" \
  -H 'Content-Type: application/json' -d "$LIFELONG_BOOKING"
curl -fsS "$LIFELONG_API/member" -H "Authorization: Bearer $LIFELONG_TOKEN"
```

Check the report list after booking to see the pending state. Complete the [staff import and publication walkthrough](../README.md#import-and-publish-a-1000-measurement-panel), then repeat the request to see the published report.

```sh
curl -fsS "$LIFELONG_API/member/reports" -H "Authorization: Bearer $LIFELONG_TOKEN"
```

## Ask about the prepared member’s LDL change

Run `npm run demo:seed` on the instance served by the API first.

```sh
LIFELONG_API=http://127.0.0.1:5050/api/v1
LIFELONG_CASEY_TOKEN=$(curl -fsS "$LIFELONG_API/auth/sign-in" \
  -H 'Content-Type: application/json' \
  -d '{"email":"casey.harper@example.test","password":"BaselineCaseyDemo-27!"}' \
  | .venv/bin/python -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')

curl -fsS "$LIFELONG_API/member/chat" -H "Authorization: Bearer $LIFELONG_CASEY_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"question":"What changed in my LDL cholesterol since my first test?"}'
curl -fsS "$LIFELONG_API/member/trends" -H "Authorization: Bearer $LIFELONG_CASEY_TOKEN"
```

Expect the two source reports dated `2025-04-10` and `2025-10-16`, LDL values of 142 and 104 mg/dL, and a change of −38 mg/dL.
