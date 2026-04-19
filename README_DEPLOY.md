# Deploying this Bale bot to GitHub and Fly.io

## 1) Put these files in a GitHub repo
- bot.py
- requirements.txt
- Dockerfile
- .dockerignore
- fly.toml

## 2) Create the GitHub repo
```bash
git init
git add .
git commit -m "Initial deploy"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPO.git
git push -u origin main
```

## 3) Install Fly CLI
Follow Fly's install instructions, then log in:
```bash
fly auth login
```

## 4) Create the Fly app
Inside the repo folder:
```bash
fly apps create YOUR_APP_NAME
```

Then edit `fly.toml` and replace:
- `REPLACE_WITH_YOUR_APP_NAME` -> your actual Fly app name

## 5) Create persistent volume for SQLite + downloads
Your code uses SQLite and a downloads folder, so you need a Fly volume:
```bash
fly volumes create data --region ams --size 3 -a YOUR_APP_NAME
```

## 6) Set secrets
Required:
```bash
fly secrets set BALE_BOT_TOKEN=your_real_token -a YOUR_APP_NAME
```

Optional, if you use yt-dlp cookies:
```bash
fly secrets set YTDLP_COOKIES=/data/cookies.txt -a YOUR_APP_NAME
```

## 7) If you need cookies.txt for YouTube
Your code checks that `YTDLP_COOKIES` exists as a file path.
The easiest production approach is to bake it into the image manually or SSH in and place it on the volume.
A cleaner approach is to update the code later to read cookies from a secret string and write it to `/data/cookies.txt` on startup.

## 8) Deploy
```bash
fly deploy
```

## 9) Watch logs
```bash
fly logs -a YOUR_APP_NAME
```

## 10) Open a shell on the machine
```bash
fly ssh console -a YOUR_APP_NAME
```

## 11) Useful checks inside Fly
```bash
ls -lah /data
python -V
which yt-dlp || true
which ffmpeg || true
which aria2c || true
which node || true
```

## Important note
This app is a polling bot, not a web app. It does not need an HTTP port exposed.
