# TikTok uploader

Uploads videos to TikTok from the terminal, using TikTok's official API.

## Draft or direct?

| Mode | What happens | Good for |
|---|---|---|
| `draft` (default) | The video arrives in your TikTok inbox. You add the caption, choose who can see it, and post it in the TikTok app. | Public posts |
| `direct` | Posted straight to your profile with the caption. | Private posts, or an app that TikTok has audited |

Until TikTok audits your app, direct posts must be private and your account must be private when you post.
TikTok's guidelines say it doesn't accept tools that only upload to your own accounts, so don't count on passing
the audit. Use drafts for public videos.

TikTok's limits: 5 unposted drafts per 24 hours, and usually about 15 direct posts per day.
The API has no scheduling, and it doesn't accept captions with drafts (the uploader prints yours so you can paste it).

## Setup (once)

1. Install the requirement:

   ```powershell
   pip install -r requirements.txt
   ```

2. Sign in at [developers.tiktok.com](https://developers.tiktok.com/), open **Manage apps** and create an app.
   To try it before app review, use the app's **Sandbox** and add your TikTok account as a target user.
3. Add the products **Login Kit** and **Content Posting API**. For direct posts, also turn on **Direct Post**.
4. In Login Kit, choose **Desktop** and add exactly this redirect URI:

   ```
   http://127.0.0.1:3455/callback/
   ```

5. Add the scopes `user.info.basic` and `video.upload` (and `video.publish` for direct posts).
6. Connect your account. It asks for the app's **Client key** and **Client secret**, then opens your browser:

   ```powershell
   python upload.py --setup
   ```

   For direct posts as well, use `python upload.py --setup --direct`.

`app.json` (your app) and `token.json` (your account) are secrets. Don't share or commit them.
The sign-in renews itself; if you don't use it for about 180 days, run `--setup` again.

## Uploading

Send one video as a draft:

```powershell
python upload.py "C:\Videos\my_video.mp4"
```

Or describe it in `video.json`, check it, then upload:

```powershell
python upload.py --dry-run
```

```powershell
python upload.py
```

To upload several, put a list in the file: `[{...}, {...}]`.

### Fields

| Field | Meaning |
|---|---|
| `file` | `.mp4`, `.mov` or `.webm`, relative to the JSON file or a full path (use `/`) |
| `caption` | Text, or a list of lines. Up to 2,200 characters, hashtags included |
| `mode` | `draft` (default) or `direct` |

Only for `direct`:

| Field | Meaning |
|---|---|
| `privacy` | Required: `public`, `friends`, `followers` or `private` |
| `allow_comments`, `allow_duet`, `allow_stitch` | `true` to allow. Off by default |
| `ai_generated` | `true` to label the video as AI-generated |
| `your_brand` | `true` if it promotes your own business ("Promotional content") |
| `branded_content` | `true` if someone paid for it ("Paid partnership"). Can't be private |
| `cover_ms` | Which moment to use as the cover, in milliseconds |

Before each direct post, the uploader shows the account and TikTok's music terms and asks you to confirm.
`--yes` skips the question.

### Other commands

| Command | What it does |
|---|---|
| `--check` | Checks the JSON file only, offline |
| `--whoami` | Shows which account is connected |
| `--status PUBLISH_ID` | Shows the status of an upload |

## Several accounts

Use one token file per account. `--account` stops the upload if the token belongs to someone else:

```powershell
python upload.py --setup --token accounts\token_cooking.json --account "Cooking Channel"
```

```powershell
python upload.py video.json --token accounts\token_cooking.json --account "Cooking Channel"
```

`--whoami` also prints the account's id. You can use that instead of the name, and it doesn't change if you rename
the account.

## Project folders

For a project folder with numbered videos, the `tiktok-upload` skill in Claude Code adds an `upload_tiktok.ps1` script,
like the ones for YouTube and Facebook. Ask Claude to "add TikTok upload to this folder".

## Problems

| Message | Fix |
|---|---|
| An error about `redirect_uri` in the browser | The redirect URI in step 4 must match exactly, including the last `/` |
| An error about `scope` in the browser | Add that scope to your app (step 5) |
| `unaudited_client_can_only_post_to_private_accounts` | Use `draft`, or make the account private and use `"privacy": "private"` |
| `spam_risk_too_many_pending_share` | Post or discard some drafts, or wait a day |
| `Port 3455 is in use` | Close the other program (maybe another `--setup`) |

## Tests

These run offline against a fake TikTok server:

```powershell
python -m unittest
```
