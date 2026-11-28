# Connect YouTube

Operator Clipper uploads Shorts through the official YouTube Data API using your own Google Cloud project. Nothing is shared with anyone else. This takes about ten minutes once.

## 1. Create a Google Cloud project

1. Open https://console.cloud.google.com/ and sign in with the Google account that owns the YouTube channel (or one that can manage it).
2. Create a new project. Any name works.

## 2. Enable the YouTube Data API v3

1. Go to APIs & Services > Library.
2. Search for "YouTube Data API v3" and press Enable.

## 3. Set up the OAuth consent screen

1. Go to Google Auth Platform (or APIs & Services > OAuth consent screen).
2. Choose the user type External.
3. Fill in the app name and your email address.
4. Under Audience, add your own Google account as a test user. Add every Google account you will sign in with.
5. Save.

## 4. Create the Desktop app client

1. Go to Clients (or Credentials) and create a client.
2. Application type: Desktop app. Any name works.
3. Download the JSON file.

## 5. Add it to the clipper

1. Start the clipper and open Settings > Accounts.
2. Upload the client JSON. It is stored in your operating system keychain, not in the project folder.
3. Press Connect YouTube, sign in in the browser window that opens, and choose the channel when Google asks. Google may say the app is unverified. That is expected for your own app: choose Advanced and continue.
4. Keep the account in manual mode until you have posted a few clips and checked the results.

You can also run `python -m clipper auth` for the sign-in step.

## The 7-day expiry

While your OAuth app has the publishing status Testing, Google expires the sign-in after 7 days, and you will see errors such as `invalid_grant`. You then have to sign in again every week.

To remove the expiry, publish the app: in the Google Cloud console open Audience and press Publish app so the status says In production. For an app only you use, you do not have to go through Google's verification process, and the "unverified app" screen at sign-in is the only effect. After publishing, sign in once more. The clipper shows a warning when a Testing-mode login is close to expiring.

## Quotas

The YouTube Data API gives each Google Cloud project a daily quota. Uploads and trend research both use it. If the quota is used up, the clipper stops uploading for that account until midnight Pacific time, when the quota resets. You can see your usage in the Google Cloud console under APIs & Services.

## Optional: a separate API key for trend research

The daily trend research can use a plain API key to search for Shorts that are doing well. It is optional. Without it the clipper reads only the free channel feeds of the channels on your watchlist.

1. In the same project, go to Credentials, Create credentials, API key.
2. Restrict the key to YouTube Data API v3.
3. Paste the key in Settings > Trends and press Save key. It goes into the keychain.

Never paste the key or the client JSON in an issue, a chat or a screenshot.

## Common errors

- `invalid_grant`: the sign-in expired or was revoked. Publish the app (above), then reconnect.
- `access_denied`: your account is not on the test users list. Add it under Audience.
- Upload quota errors: wait for the daily quota to reset, or request more quota from Google.
