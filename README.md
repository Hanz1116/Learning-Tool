# YouTube Learning Tool

A personal, locally-run Streamlit app that turns YouTube videos into study notes and
quizzes so you can learn, test yourself, and review on a schedule.

**The loop:**

1. **Add** — paste a YouTube link (or several, or a playlist). The app pulls the video's
   English captions.
2. **Note** — Claude turns the transcript into a structured study note (TL;DR, key
   concepts, a section-by-section walkthrough with clickable timestamps, key takeaways),
   saved as a plain Markdown file in `data/notes/` — readable anywhere, Obsidian-importable.
3. **Illustrate** — one screenshot is grabbed from each walkthrough section, then Claude
   looks at them and keeps only the frames that carry real visual information (diagrams,
   labelled parts, charts), captions them, and embeds them under their section. Stills
   land in `data/frames/<video id>/` and are referenced with relative paths, so the note
   still renders correctly in Obsidian.
4. **Quiz** — 8 multiple-choice questions (auto-graded, with explanations) plus 3
   short-answer questions graded by Claude against the note. A "Fresh questions" button
   regenerates the set so retakes test the material, not your memory of the answers.
5. **Review** — quiz scores are tracked in SQLite, and the home page shows videos due for
   a re-quiz using expanding intervals (1 → 3 → 7 → 30 → 90 days). Good scores push the
   next review out; poor scores reset it.

## Setup

Requires Python 3.10+, an [Anthropic API key](https://platform.claude.com/), and, for
screenshots, Deno or Node.js (see [Screenshots](#screenshots)).

```bash
pip install -r requirements.txt
cp .env.example .env       # then put your ANTHROPIC_API_KEY in .env
streamlit run app.py
```

The app opens at http://localhost:8501.

## Costs

Each video costs one note-generation call, one vision call to choose screenshots, and
one quiz-generation call (typically a few cents with the default `claude-sonnet-5`
model), plus a small grading call per quiz attempt.

## Screenshots

To grab a still, ffmpeg seeks into the video stream and decodes a single frame, so a
capture transfers a few MB rather than the whole file — but unlike caption fetching, it
does read the video itself. Set `LEARNING_TOOL_FRAMES=0` in `.env` to turn the feature
off and keep the app caption-only. The ffmpeg binary arrives with the
`imageio-ffmpeg` dependency; no system install is needed.

Stills keep the source resolution up to 1280px wide, so slide text and diagram labels
stay legible. The resolution ceiling is YouTube's, not ours. `learning_tool/frames.py`
tries two routes, in order:

1. **720p HLS** from the `web_safari` player client. YouTube only serves these with a
   GVS PO token, which needs the optional
   [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider)
   plugin and its token server running. YouTube hands these out inconsistently, so two
   attempts are made, 15 seconds apart.
2. **Byte-range streams** from the `android_vr` and `android` clients (other clients are
   fallbacks). Every format is probed from the highest resolution down, and the first one
   that can be read past its opening megabytes wins. Without a PO token this is usually
   360p. YouTube's servers refuse ffmpeg's open-ended range requests, so a small
   localhost proxy rewrites them into bounded chunks.

yt-dlp needs a JavaScript runtime ([Deno](https://deno.com/) or Node.js) on your `PATH`
to solve YouTube's player challenge; without one, some clients return no usable formats
and notes are saved without screenshots.

## Limitations

- English captions only — videos without captions are rejected with a clear error
  (YouTube auto-generates captions for most videos, so coverage is high).
- YouTube sometimes blocks caption requests from cloud/datacenter IPs; running the app
  on your own machine avoids this.
- Screenshot capture is best-effort: if no stream is reachable, the note is still saved,
  just without images.

## Layout

```
app.py               # Streamlit entry point (navigation)
ui/                  # Streamlit pages: Library, Add videos, Study note, Quiz
learning_tool/       # Core logic
  youtube.py         #   URL parsing, oEmbed metadata, caption fetching, playlists
  frames.py          #   Screenshot capture: stream seeking, range proxy, ffmpeg
  llm.py             #   Claude calls: note, frame selection, quiz, grading
  store.py           #   SQLite: videos, quizzes, attempts, review schedule
  pipeline.py        #   Ingest flow: URL -> transcript -> note -> screenshots -> quiz
data/notes/*.md      # Your study notes (plain Markdown)
data/frames/<id>/    # Screenshots embedded in the notes
data/learning.db     # Quiz questions, attempts, review schedule (not committed)
```
