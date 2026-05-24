# InstaScheduler — CLAUDE.md

## What it does
- Manages up to 10 Instagram video links (via UI or links.txt)
- Scores each video: creativity, newness, usefulness to software engineers
- Auto-posts 3 blended LinkedIn posts every weekend (Fri 9am, Sat 10am, Sun 11am)
- Each post blends 2 videos into one original post (not copied)
- Manual mode: post from 1 or 2 videos immediately
- Posts via Selenium browser automation (no LinkedIn API approval needed)

## Project Structure
```
insta-scheduler/
├── CLAUDE.md
├── app.py              ← Flask server + all logic
├── requirements.txt
├── .env                ← API keys + LinkedIn credentials (create manually)
├── links.txt           ← One Instagram URL per line (optional backup)
├── data/
│   ├── videos.json     ← Video metadata + scores + transcripts
│   ├── posts.json      ← Generated + posted post history
│   └── queue.json      ← Scheduled post queue
└── downloads/          ← Temp audio (auto-cleaned)
```

## Setup

### 1. Install dependencies
```bash
pip install -r requirements.txt
```
Also install ffmpeg (required for audio extraction):
- Windows: `choco install ffmpeg` or download from ffmpeg.org

### 2. Create .env file
```
ASSEMBLYAI_API_KEY=your_key
ANTHROPIC_API_KEY=your_key
LINKEDIN_EMAIL=your@email.com
LINKEDIN_PASSWORD=yourpassword
```

### 3. Run
```bash
python app.py
# Open http://localhost:5001
```

## Schedule
- Friday  9:00 AM  → Post 1 (combo of video pair A)
- Saturday 10:00 AM → Post 2 (combo of video pair B)
- Sunday  11:00 AM → Post 3 (combo of video pair C)

Every Monday at 2am the agent re-scores and re-queues for the next weekend.

## Scoring Criteria (Claude-judged, 0-10 each)
- Creativity: Novel ideas, unexpected angles
- Newness: Recency of concept, not overdone topics
- SE Usefulness: Practical value for software engineers

## Manual Mode
- Single video: Pick 1 → Generate → Preview → Post Now
- Dual video: Pick 2 → Generate blended → Preview → Post Now
- Both modes go through preview before posting

## LinkedIn Automation
Uses Selenium + Chrome. Chrome must be installed.
First run may open a browser window briefly to log in.
Cookies are saved so subsequent runs don't re-login.
