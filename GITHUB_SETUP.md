# GitHub Repo Integration Setup

This guide explains how to connect the Discord bot to your GitHub repository so it can see code changes when users push, and include repo context in summaries and queries.

## Overview

When configured, the bot will:

1. **Receive webhooks** from GitHub when someone pushes to the repo
2. **Fetch file contents** from the GitHub API (always up-to-date)
3. **Include repo context** in `!query`, `!summary`, and daily summaries

## Step 1: Create a GitHub Personal Access Token

1. Go to [GitHub → Settings → Developer settings → Personal access tokens](https://github.com/settings/tokens)
2. Click **Generate new token (classic)**
3. Give it a name (e.g., "Discord Summary Bot")
4. Select scopes: **repo** (full control of private repositories)
5. Generate and copy the token — you won't see it again

## Step 2: Create a Webhook Secret

Generate a random string for webhook verification (e.g., 32+ characters):

```bash
# On Linux/Mac:
openssl rand -hex 32

# Or use any password generator
```

Save this — you'll use it in Step 4 and in Railway.

## Step 3: Add Environment Variables to Railway

In your Railway project → **Variables**, add:

| Variable | Value |
|----------|-------|
| `GITHUB_TOKEN` | Your personal access token from Step 1 |
| `GITHUB_REPO` | Comma-separated repos: `aimosprite/aimo,aimosprite/discord-bot` |
| `GITHUB_WEBHOOK_SECRET` | The secret from Step 2 |
| `REPO_CONTEXT_FILES` | (Optional) Comma-separated files to include, e.g. `README.md,bot.py,requirements.txt` |

## Step 4: Create the GitHub Webhook

1. Go to your repo on GitHub → **Settings** → **Webhooks** → **Add webhook**
2. **Payload URL**: `https://YOUR-RAILWAY-URL.up.railway.app/webhook/github`
   - Find your Railway URL: Railway dashboard → your service → **Settings** → **Networking** → **Public Networking** (or **Generate Domain**)
3. **Content type**: `application/json`
4. **Secret**: Paste the same secret from Step 2
5. **Which events**: Select **Just the push event**
6. Click **Add webhook**

## Step 5: Redeploy

Redeploy your bot on Railway so it picks up the new environment variables. The web server will start automatically and listen on the `PORT` Railway provides.

## Verifying It Works

1. **Webhook**: Push a commit to your repo. In GitHub → Webhooks → your webhook → **Recent Deliveries**, you should see a green checkmark.
2. **Repo context**: Use `!query what does the bot do?` — the answer should reference your README/code if relevant.

## Troubleshooting

- **502 "Application failed to respond"**: The webhook server now starts immediately when the process boots (before Discord connects). If you still see 502, add `PORT=8080` explicitly in Railway Variables and redeploy. Also verify the domain is set to route to port 8080.
- **Webhook returns 404**: Ensure your Railway URL is correct and the bot has redeployed. The webhook endpoint is `/webhook/github`. You can test the root URL: `https://your-app.up.railway.app/` should return "OK".
- **Webhook returns 403**: The `GITHUB_WEBHOOK_SECRET` in Railway must exactly match the secret in the GitHub webhook settings.
- **No repo context in answers**: Check that `GITHUB_TOKEN` and `GITHUB_REPO` are set. For private repos, the token needs `repo` scope.
