import os
import re
from datetime import datetime

import streamlit as st

from learning_tool import config, store

# A whole line that is just an image, e.g. `![Caption](../frames/<id>/12-34.jpg)`.
_IMAGE_LINE_RE = re.compile(r"^!\[(?P<alt>.*?)\]\((?P<src>[^)\s]+)\)$")


def get_conn():
    # A fresh connection per rerun: cheap, and avoids cross-thread sqlite issues.
    return store.connect()


def require_api_key() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    st.error(
        "`ANTHROPIC_API_KEY` is not set. Add it to a `.env` file in the project root "
        "(see `.env.example`) and restart the app."
    )
    return False


def select_video(video_id: str, page: str) -> None:
    st.session_state["selected_video"] = video_id
    st.switch_page(page)


def video_picker(conn, key: str):
    """Selectbox over the library; honors a selection made on another page."""
    videos = store.list_videos(conn)
    if not videos:
        st.info("Your library is empty — add a video first.")
        st.page_link("ui/add.py", label="Add videos", icon="➕")
        return None
    ids = [v["id"] for v in videos]
    labels = {v["id"]: v["title"] for v in videos}
    preselected = st.session_state.get("selected_video")
    index = ids.index(preselected) if preselected in ids else 0
    chosen = st.selectbox("Video", ids, index=index, format_func=lambda i: labels[i], key=key)
    st.session_state["selected_video"] = chosen
    return next(v for v in videos if v["id"] == chosen)


def render_note(note_markdown: str) -> None:
    """Render note markdown, drawing embedded frames with st.image.

    Streamlit's markdown cannot load images from local relative paths, so image
    lines are pulled out and rendered separately; their alt text becomes the
    caption. The paths stay relative in the file so Obsidian resolves them too.
    """
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            st.markdown("\n".join(buffer))
            buffer.clear()

    for line in note_markdown.splitlines():
        match = _IMAGE_LINE_RE.match(line.strip())
        if not match:
            buffer.append(line)
            continue
        path = (config.NOTES_DIR / match.group("src")).resolve()
        if not path.exists():
            continue
        flush()
        st.image(str(path), caption=match.group("alt") or None, use_container_width=True)
    flush()


def fmt_date(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).strftime("%b %d, %Y")
