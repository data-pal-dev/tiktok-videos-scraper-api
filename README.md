# TikTok Videos Scraper API

Get public TikTok video data with your AI agent. Pull videos from profiles, hashtags, or keywords, or fetch details for specific links.

[Get a free API key](https://datapal.dev/register) · 100 free requests, no card required.

## Install with your agent

```text
Install the skill from data-pal-dev/tiktok-videos-scraper-api and set up DATAPAL_API_KEY.
```

## Install manually

```bash
npx skills add data-pal-dev/tiktok-videos-scraper-api
export DATAPAL_API_KEY=...
```

Or copy this folder into your agent's skills directory. Python 3.9+, standard library only.

## Prompt

```text
Compare these three TikTok videos by plays, likes, comments and shares, and tell me which one has the highest engagement rate:
https://www.tiktok.com/@khaby.lame/video/7721813467463978271
https://www.tiktok.com/@mrbeast/video/7720003025216998670
https://www.tiktok.com/@charlidamelio/video/7722919959369616654
```

## Example result

Live run on December 25, 2026. The script returns the MCP JSON unchanged; the agent replied:

| Creator | Posted | Plays | Likes | Comments | Shares | Engagement |
|---|---|---:|---:|---:|---:|---:|
| [@charlidamelio](https://www.tiktok.com/@charlidamelio/video/7722919959369616654) | Dec 24, 2026 | 2,100,000 | 409,100 | 973 | 1,187 | 19.58% |
| [@khaby.lame](https://www.tiktok.com/@khaby.lame/video/7721813467463978271) | Dec 21, 2026 | 6,500,000 | 531,500 | 7,150 | 13,800 | 8.50% |
| [@mrbeast](https://www.tiktok.com/@mrbeast/video/7720003025216998670) | Dec 16, 2026 | 14,300,000 | 856,900 | 51,000 | 34,900 | 6.59% |

@charlidamelio posted the highest engagement rate, 19.58% (likes + comments + shares over plays). @mrbeast leads on plays and likes.

More modes: `profile`, `hashtag`, `keywords`, `video`. See [SKILL.md](SKILL.md).

## Links

- [Datapal](https://datapal.dev) · [Create a free API key](https://datapal.dev/register)
- [Blog: TikTok Videos API 2027](https://datapal.dev/blog/best-tiktok-videos-api-2027)
- [LinkedIn: TikTok Videos Scraper APIs in 2027](https://www.linkedin.com/pulse/tiktok-videos-scraper-apis-2027-datapaldev-1wtne)
- [YouTube walkthrough](https://www.youtube.com/watch?v=CCV--9NFKkE)
- [SKILL.md: modes, options and errors](SKILL.md)
