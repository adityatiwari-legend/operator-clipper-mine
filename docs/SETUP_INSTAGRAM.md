# Connect Instagram

Operator Clipper posts Reels through Meta's official API, using your own Meta app and your own access token. The video is uploaded straight from your computer. Nothing is shared with anyone else.

## Before you start

- The Instagram account must be a professional account (Creator or Business). In the Instagram app: Settings > Account type and tools > Switch to professional account.
- You need a Meta developer account and a Meta app. Create one at https://developers.facebook.com/ under My Apps > Create app, and choose the use case for managing content on Instagram. If the setup tab for unified login does not appear, the app may need to belong to a Business portfolio.

## Permissions

The clipper needs two permissions, and one more if you want it to read the results of your own posts:

| Purpose | Name with Instagram login | Name with Facebook login |
|---|---|---|
| Basic account access | `instagram_business_basic` | `instagram_basic` |
| Publish content | `instagram_business_content_publish` | `instagram_content_publish` |
| Read insights for your own posts (optional) | `instagram_manage_insights` | `instagram_manage_insights` |

Meta uses different permission names depending on which login type your app uses, and sometimes lists both. Pick the ones your setup screen shows. Facebook login also needs `pages_show_list` and `pages_read_engagement`, and a Facebook Page linked to the Instagram account. Skip ad and messaging permissions: the clipper does not use them.

## Steps (unified login, recommended)

1. In your app, open Use cases > Manage messaging and content on Instagram > Customize > API setup with unified login.
2. Create a configuration. Open Edit permissions and make sure the content publishing permission and `instagram_manage_insights` are on. If the preview offers an access token expiration of Never, choose it so you do not have to renew every 60 days.
3. Use that configuration. If the page asks for a redirect URL, enter any https address you own. The clipper does not use a login button.
4. Under Generate access tokens, add your Instagram account as an Instagram tester. Accept the invite on Instagram on the web: Settings > Website permissions > Apps and websites > Tester invites.
5. Press Generate token next to the account and finish the login. The token is shown once. Copy it.
6. In the clipper, open Settings > Accounts > Connect Instagram, paste the token, and save. It is checked against Meta and stored in your operating system keychain. The page never shows it again. Never paste it in an issue or a chat.
7. Skip the webhooks section. Posting does not need it.
8. Press Add next to your account on the Accounts page, then Test. You can also run `python -m clipper ig-check`. It prints the account, the token expiry and your publishing quota.
9. Post one clip by hand from the review page, or with `python -m clipper post-ig <clip id>`. If it looks right, you can set the account to Auto. Auto posting follows the per-account limits, spacing, quiet hours and minimum score you set.

## Fallback: Facebook login with a Page

Use this only if unified login is not available for your app.

1. Link the Instagram account to a Facebook Page (Instagram app > Accounts Center, or on the Page under Linked accounts).
2. In your Meta app, choose API setup with Facebook login and add the permissions from the table above, plus `pages_show_list` and `pages_read_engagement`.
3. In the Graph API Explorer, select your app, add the permissions, press Generate Access Token, and pick your Page and Instagram account when asked.
4. In the Access Token Debugger, paste the token and press Extend Access Token. This gives a token that lasts about 60 days.
5. Paste the extended token in Settings > Accounts > Connect Instagram.

The Graph API Explorer only lists permissions your app has already added, which is why one can be missing from its list.

## Renewing the token

Tokens with an expiry cannot renew themselves. The clipper checks the expiry and sends a notification seven days before it ends, and again when it has ended. `python -m clipper ig-check` and `python -m clipper status` show the days left. To renew, generate a new token as above and use Replace token on the Accounts page.

## Limits and good to know

- Instagram limits the number of posts an account can publish through the API in 24 hours. The clipper has its own, lower daily cap per account. If Instagram reports a limit, posting pauses for an hour.
- The same clip can go to YouTube and Instagram. The two are tracked separately.
- Meta's setup screens change often. If a step does not match your screen, search Meta's current documentation for "Instagram API content publishing" and look for the same permission names.
- If a call fails with a permission error, check that every permission above was added, that the account is a tester on your app, and that the token was generated after the permissions were added.
