# Attendance tracker

Flask + SQLite attendance tracker for the 50% rule, tracked per subject, with
**Lectures + Tutorials** and **Practicals** kept separate. Students sign in with Google, and
each one only sees their own timetable and marks. Semester dates and holidays are shared:
the admin sets them once for everyone at `/admin`.

## Files

| File | What it is |
|---|---|
| `app.py` | All routes + the attendance math (`bucket_stats`, heavily commented) |
| `db.py` | Runs the same SQL against a local SQLite file or Turso (hosted SQLite) |
| `schema.sql` | Tables, created automatically on first request |
| `templates/` | Jinja2 pages |
| `public/static/` | `style.css`, `app.js` (served by Vercel's CDN) |
| `api/index.py`, `vercel.json` | Vercel entry point and routing |

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=...   # from step 3 below
flask --app app run --debug
```

Open http://127.0.0.1:5000. Data goes into `attendance.db` next to `app.py`.

## Deploy (free): Vercel + Turso

Vercel's serverless functions have no persistent disk, so a SQLite *file* would be
wiped constantly. [Turso](https://turso.tech) is hosted SQLite with a free tier
(far more than 500 students need); the app talks to it over HTTPS with the same SQL.

### 1. Create the database (Turso)

```bash
brew install tursodatabase/tap/turso      # or: curl -sSfL https://get.tur.so/install.sh | bash
turso auth signup
turso db create attendance --location aws-ap-south-1   # Mumbai; pick the region nearest your students
turso db show attendance --url            # → TURSO_DATABASE_URL
turso db tokens create attendance         # → TURSO_AUTH_TOKEN
```

### 2. Deploy (Vercel)

Push this folder to a GitHub repo, then on vercel.com: **Add New → Project → import
the repo** (Framework preset: *Other*, no build command). Before deploying, add
**Environment Variables**:

| Name | Value |
|---|---|
| `SECRET_KEY` | output of `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `TURSO_DATABASE_URL` | from step 1 |
| `TURSO_AUTH_TOKEN` | from step 1 |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | from step 3, added after the first deploy |
| `ADMIN_EMAIL` | the one Google account that can open `/admin`; sign out and back in after setting it |
| `APP_TZ` *(optional)* | defaults to `Asia/Kolkata`; decides what "today" is |

Or from the CLI: `npm i -g vercel && vercel && vercel env add SECRET_KEY ...  && vercel --prod`.

You get a free `https://<project>.vercel.app` URL.

### 3. Turn on Google sign-in (required)

Google is the only way to sign in, so nobody can use the app until this is done.

1. In [Google Cloud Console](https://console.cloud.google.com), create a project and open
   **Google Auth Platform**. Set an app name and support email, with audience **External**.
2. Under **Clients**, create an OAuth client of type **Web application** and add these
   **Authorized redirect URIs** (they must match exactly, with no trailing slash):
   * `https://<project>.vercel.app/auth/google/callback`
   * `http://127.0.0.1:5000/auth/google/callback` (for local testing)
3. Put the client ID and secret in Vercel as `GOOGLE_CLIENT_ID` and
   `GOOGLE_CLIENT_SECRET`, then **redeploy**; new variables don't reach old deployments.
4. Under **Branding**, set the home page to `https://<project>.vercel.app` and the privacy
   policy to `https://<project>.vercel.app/privacy`. Google requires both before publishing.
5. Under **Audience**, switch to External, **In production**. The app only asks for `openid email`,
   which doesn't need Google's verification.

`redirect_uri_mismatch` means the address in your browser isn't in the list from step 2.
Vercel preview URLs aren't registered, so test Google sign-in on the main address, and
add the new callback URL if you ever change domain.

**Keep the regions together.** `vercel.json` pins the function to `bom1` (Mumbai) and
the Turso example above uses Mumbai too. If your students are elsewhere, change both
to the same nearby region — every page does one database round trip, so
function↔database distance is most of the response time.

## Performance notes

* Every page fetches everything it needs in **one** batched DB round trip.
* Attendance rows are created only when a class is marked (unmarked = no row),
  so the database stays small.
* CSS/JS are served from Vercel's CDN with long cache headers.
* The first request after a quiet period takes ~1 s (serverless cold start);
  after that, pages are typically 50–150 ms.

## How the numbers work

Only classes marked present or absent count; unmarked ones are ignored. A class marked
**cancelled** is left out of everything: present, held and remaining.
Each subject is worked out on its own, with its lectures and tutorials added together
and its practicals separate. With `p` = present and `h` = held:

* **Below 50%:** you need `h − 2p` classes in a row to get back to 50%.
* **At/above 50%:** you can miss `2p − h` classes in a row and stay ≥50% the whole
  time, capped at the classes actually left this semester.

"Remaining" = scheduled slots from today to the semester end, skipping holidays,
minus ones already marked. Every slot counts separately, even back-to-back repeats.
