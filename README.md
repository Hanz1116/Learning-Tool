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

Requires Python 3.10+ and an [Anthropic API key](https://platform.claude.com/).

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

Stills are captured at up to 960px wide, which is legible for slides and diagrams. The
resolution ceiling is YouTube's, not ours: only some of its player clients hand out
stream URLs that can be seeked past the opening megabytes, and those clients tend to
offer 360p. `learning_tool/frames.py` probes the clients in turn and uses the first that
allows a deep read.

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
