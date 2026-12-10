# ============================================================
# DESKTOP BOOTSTRAP
# Run `python main.py` to open YF AI in a native Windows window.
# `streamlit run main.py` remains supported for development.
# ============================================================
import os
import sys
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import streamlit as st
from streamlit.runtime.scriptrunner import get_script_run_ctx


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _desktop_paths():
    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        bundle_dir = Path(getattr(sys, "_MEIPASS", app_dir))
        script_path = bundle_dir / "main.py"
    else:
        app_dir = Path(__file__).resolve().parent
        bundle_dir = app_dir
        script_path = Path(__file__).resolve()
    return app_dir, bundle_dir, script_path


def _run_streamlit_child(port):
    _app_dir, _bundle_dir, script_path = _desktop_paths()
    if not script_path.is_file():
        raise FileNotFoundError(
            f"YF AI application script was not bundled: {script_path}"
        )

    sys.argv = [
        "streamlit", "run", str(script_path),
        "--server.address", "127.0.0.1",
        "--server.port", str(port),
        "--server.headless", "true",
        "--browser.gatherUsageStats", "false",
    ]
    from streamlit.web.cli import main as streamlit_main
    os.environ["STREAMLIT_GLOBAL_DEVELOPMENT_MODE"] = "false"
    streamlit_main()


def _launch_desktop():
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError(
            "pywebview is missing. Install it with: pip install pywebview"
        ) from exc

    app_dir, _bundle_dir, _script_path = _desktop_paths()
    port = _find_free_port()
    url = f"http://127.0.0.1:{port}"
    log_path = app_dir / "YF_AI_server.log"
    log_file = log_path.open("a", encoding="utf-8")

    child_env = os.environ.copy()
    child_env["YF_AI_DESKTOP_CHILD"] = "1"
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--yf-streamlit-child", str(port)]
    else:
        command = [sys.executable, str(_script_path), "--yf-streamlit-child", str(port)]

    server = subprocess.Popen(
        command,
        cwd=str(app_dir),
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        creationflags=(
            subprocess.CREATE_NO_WINDOW
            if os.name == "nt" else 0
        ),
    )

    try:
        deadline = time.time() + 90
        ready = False
        health_url = f"{url}/_stcore/health"

        while time.time() < deadline:
            if server.poll() is not None:
                raise RuntimeError(
                    "The YF AI local server stopped during startup. "
                    f"Check the log: {log_path}"
                )
            try:
                with urllib.request.urlopen(health_url, timeout=1) as response:
                    if response.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.35)

        if not ready:
            raise TimeoutError(
                "YF AI took too long to start. "
                f"Check the log: {log_path}"
            )

        window = webview.create_window(
            "YF AI",
            url,
            width=1440,
            height=900,
            min_size=(900, 600),
            background_color="#0e1117",
        )
        webview.start(debug=False)

    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=3)
        log_file.close()


# A Streamlit script has a ScriptRunContext. Normal Python / packaged
# launches do not, so they start the desktop shell instead.
if get_script_run_ctx() is None:
    if "--yf-streamlit-child" in sys.argv:
        child_index = sys.argv.index("--yf-streamlit-child")
        if len(sys.argv) <= child_index + 1:
            raise RuntimeError("Missing local Streamlit server port.")
        _run_streamlit_child(int(sys.argv[child_index + 1]))
    else:
        _launch_desktop()
    raise SystemExit(0)


import base64
import json
import mimetypes
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from google import genai
from google.genai import types


# ============================================================
# 1. CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="YF AI",
    page_icon="🤖",
    layout="wide",
    initial_sidebar_state="expanded",
)

PROJECT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
ASSET_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_DIR))
CHATS_DIR = PROJECT_DIR / "chats"

STARTUP_VIDEO = ASSET_DIR / "YF_Startup.mp4"
BACKGROUND_IMAGE = ASSET_DIR / "MacOS.png"

PRIMARY_MODEL = "gemini-3.5-flash"
FALLBACK_MODEL = "gemini-3.8-flash"

MAX_OUTPUT_TOKENS = 10000
MAX_TITLE_TOKENS = 100

CHATS_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# 2. SYSTEM INSTRUCTIONS
# ============================================================

SYSTEM_INSTRUCTIONS = """
You are YF AI, an intelligent, capable, friendly AI assistant.

GENERAL BEHAVIOR:
- Give accurate, useful, direct answers.
- Avoid unnecessary filler.
- Understand conversation context.
- Remember earlier messages within the current conversation.
- Be friendly and natural.
- Adapt your response length to the user's request.
- Do not invent facts, sources, actions, or capabilities.
- Admit uncertainty when appropriate.

PROGRAMMING:
- Provide complete, runnable code when requested.
- Prefer straightforward Python without unnecessary classes.
- Explain important bugs before providing fixes.
- Preserve the user's existing architecture where practical.
- Never claim code was tested unless it actually was.

FILES:
- Analyze uploaded files when their contents are available.
- Explain what you can and cannot access.
- Never claim to have modified a local file unless an actual tool did it.

WEB:
- When Google Search is enabled, use it for current information.
- When asked to research Reddit, search for relevant Reddit discussions.
- Distinguish verified facts from opinions.
- Cite sources when available.
- Never claim to have searched when search was not enabled or used.

IDENTITY:
Your name is YF AI.
"""


# ============================================================
# 3. ASSET LOADING
# ============================================================

@st.cache_data(show_spinner=False)
def load_file_b64(path_string):
    path = Path(path_string)

    if not path.is_file():
        return ""

    try:
        return base64.b64encode(
            path.read_bytes()
        ).decode("ascii")
    except OSError:
        return ""


video_b64 = load_file_b64(str(STARTUP_VIDEO))
bg_b64 = load_file_b64(str(BACKGROUND_IMAGE))


# ============================================================
# 4. CHAT TITLES
# ============================================================

def clean_title(title):
    title = re.sub(r"[^A-Za-z0-9 _-]", "", title)
    title = re.sub(r"\s+", "_", title)
    title = re.sub(r"_+", "_", title)
    title = title.strip("_- ")

    return title[:45] or "YF_Chat"


def generate_chat_title(client, first_message):
    """
    Generate a meaningful title using Gemini.

    This runs AFTER the first answer has been generated.
    """

    models_to_try = [
        st.session_state.get("model_name", PRIMARY_MODEL),
        FALLBACK_MODEL,
    ]

    for model_name in dict.fromkeys(models_to_try):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=(
                    "Create a short, meaningful title for a chat "
                    "based ONLY on the user's first message.\n\n"
                    "Rules:\n"
                    "- Use 2 to 5 words.\n"
                    "- Use title case.\n"
                    "- No explanation.\n"
                    "- No quotation marks.\n"
                    "- No emojis.\n\n"
                    f"First user message:\n{first_message}"
                ),
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    max_output_tokens=MAX_TITLE_TOKENS,
                ),
            )

            title = (response.text or "").strip()

            if title:
                return clean_title(title)

        except Exception:
            continue

    return None


def create_temporary_chat_file():
    timestamp = datetime.now().strftime(
        "%Y-%m-%d_%H-%M-%S"
    )

    path = CHATS_DIR / f"chat_{timestamp}.txt"
    counter = 1

    while path.exists():
        path = CHATS_DIR / (
            f"chat_{timestamp}_{counter}.txt"
        )
        counter += 1

    path.touch()
    return path


def rename_chat_file(client, first_message):
    old_path = st.session_state.chat_file

    title = generate_chat_title(
        client,
        first_message,
    )

    if not title:
        return False

    timestamp = datetime.now().strftime(
        "%Y-%m-%d_%H-%M-%S"
    )

    new_path = CHATS_DIR / (
        f"{title}_{timestamp}.txt"
    )

    counter = 1

    while new_path.exists():
        new_path = CHATS_DIR / (
            f"{title}_{timestamp}_{counter}.txt"
        )
        counter += 1

    try:
        old_path.rename(new_path)
    except OSError:
        return False

    st.session_state.chat_file = new_path
    st.session_state.chat_named = True

    return True


# ============================================================
# 5. CHAT STORAGE
# ============================================================

def save_message(path, role, message):
    record = {
        "role": role,
        "text": message,
        "timestamp": datetime.now().isoformat(
            timespec="seconds"
        ),
    }

    with path.open("a", encoding="utf-8") as file:
        file.write(
            json.dumps(
                record,
                ensure_ascii=False,
            ) + "\n"
        )


def parse_chat_file(path):
    if not path.exists():
        return []

    raw = path.read_text(
        encoding="utf-8",
        errors="replace",
    )

    messages = []
    valid_json = True

    # Current JSON Lines format.
    for line in raw.splitlines():
        if not line.strip():
            continue

        try:
            record = json.loads(line)

            if record.get("role") not in (
                "user",
                "assistant",
            ):
                valid_json = False
                break

            messages.append({
                "role": record["role"],
                "text": str(record.get("text", "")),
            })

        except (json.JSONDecodeError, TypeError, AttributeError):
            valid_json = False
            break

    if valid_json:
        return messages

    # Legacy format compatibility.
    pattern = re.compile(
        r"^(YOU|YF AI): ",
        re.MULTILINE,
    )

    matches = list(pattern.finditer(raw))
    old_messages = []

    for index, match in enumerate(matches):
        role = (
            "user"
            if match.group(1) == "YOU"
            else "assistant"
        )

        start = match.end()

        end = (
            matches[index + 1].start()
            if index + 1 < len(matches)
            else len(raw)
        )

        message = raw[start:end].strip()

        if message:
            old_messages.append({
                "role": role,
                "text": message,
            })

    return old_messages


# ============================================================
# 6. GEMINI CLIENT
# ============================================================

def create_client(api_key):
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=120000,
        ),
    )


def make_generation_config(use_search=False):
    tools = []

    if use_search:
        tools.append(
            types.Tool(
                google_search=types.GoogleSearch()
            )
        )

    return types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTIONS,
        temperature=0.7,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        tools=tools or None,
    )


def build_chat(client, messages, model_name):
    history = []

    for message in messages:
        text = message.get("text", "").strip()

        if not text:
            continue

        history.append(
            types.Content(
                role=(
                    "user"
                    if message["role"] == "user"
                    else "model"
                ),
                parts=[
                    types.Part.from_text(text=text)
                ],
            )
        )

    return client.chats.create(
        model=model_name,
        config=make_generation_config(),
        history=history,
    )


# ============================================================
# 7. GOOGLE SEARCH SOURCES
# ============================================================

def extract_sources(chunk):
    sources = []

    try:
        candidates = getattr(
            chunk,
            "candidates",
            None,
        ) or []

        for candidate in candidates:
            metadata = getattr(
                candidate,
                "grounding_metadata",
                None,
            )

            if metadata is None:
                continue

            grounding_chunks = getattr(
                metadata,
                "grounding_chunks",
                None,
            ) or []

            for item in grounding_chunks:
                web_source = getattr(
                    item,
                    "web",
                    None,
                )

                if web_source is None:
                    continue

                uri = getattr(
                    web_source,
                    "uri",
                    None,
                )

                title = getattr(
                    web_source,
                    "title",
                    None,
                ) or "Source"

                if uri:
                    sources.append({
                        "title": title,
                        "url": uri,
                    })

    except Exception:
        pass

    return sources


# ============================================================
# 8. STREAMING
# ============================================================

def stream_reply(
    chat,
    parts,
    placeholder,
    use_search=False,
):
    complete_text = ""
    sources = []

    request_config = make_generation_config(
        use_search=use_search,
    )

    try:
        stream = chat.send_message_stream(
            parts,
            config=request_config,
        )

        for chunk in stream:
            chunk_text = getattr(
                chunk,
                "text",
                None,
            )

            if chunk_text:
                complete_text += chunk_text

                placeholder.markdown(
                    complete_text + " ▌"
                )

            sources.extend(
                extract_sources(chunk)
            )

    except Exception as exc:
        return complete_text, sources, exc

    if not complete_text.strip():
        return (
            complete_text,
            sources,
            RuntimeError(
                "Gemini returned an empty response. "
                "Check the model, API quota, or response status."
            ),
        )

    # Remove duplicate sources.
    unique_sources = []
    seen_urls = set()

    for source in sources:
        if source["url"] not in seen_urls:
            seen_urls.add(source["url"])
            unique_sources.append(source)

    if unique_sources:
        complete_text += "\n\n**Sources:**\n"

        for source in unique_sources[:8]:
            safe_url = source["url"].replace(")", "%29")

            complete_text += (
                f"- [{source['title']}]({safe_url})\n"
            )

    placeholder.markdown(complete_text)

    return complete_text, unique_sources, None


def send_with_fallback(
    client,
    parts,
    previous_messages,
    placeholder,
    use_search,
):
    current_model = st.session_state.get(
        "model_name",
        PRIMARY_MODEL,
    )

    chat = build_chat(
        client,
        previous_messages,
        current_model,
    )

    reply, sources, error = stream_reply(
        chat,
        parts,
        placeholder,
        use_search,
    )

    if error is None:
        return reply, chat, current_model

    # Never retry if partial text was already displayed.
    # Otherwise the user could receive duplicated answers.
    if reply.strip():
        raise RuntimeError(
            "The response stream was interrupted after "
            f"partial output: {error}"
        )

    if current_model == FALLBACK_MODEL:
        raise error

    placeholder.empty()

    st.info(
        f"{current_model} failed. "
        f"Trying {FALLBACK_MODEL}..."
    )

    fallback_chat = build_chat(
        client,
        previous_messages,
        FALLBACK_MODEL,
    )

    reply, sources, fallback_error = stream_reply(
        fallback_chat,
        parts,
        placeholder,
        use_search,
    )

    if fallback_error:
        raise fallback_error

    return reply, fallback_chat, FALLBACK_MODEL


# ============================================================
# 9. FILE PROCESSING
# ============================================================

def process_uploads(client, files, audio):
    parts = []
    remote_files = []
    descriptions = []

    for uploaded_file in files:
        filename = Path(
            uploaded_file.name
        ).name

        suffix = Path(filename).suffix.lower()
        data = uploaded_file.getvalue()

        descriptions.append(filename)

        # Text files.
        if suffix in {".txt", ".py"}:
            text = data.decode(
                "utf-8",
                errors="replace",
            )

            parts.append(
                types.Part.from_text(
                    text=(
                        f"File: {filename}\n\n{text}"
                    )
                )
            )

        # Images.
        elif suffix in {
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
        }:
            mime = (
                uploaded_file.type
                if uploaded_file.type
                and uploaded_file.type.startswith("image/")
                else mimetypes.guess_type(filename)[0]
            )

            if not mime:
                raise ValueError(
                    f"Could not identify image type: {filename}"
                )

            parts.append(
                types.Part.from_bytes(
                    data=data,
                    mime_type=mime,
                )
            )

        # Videos.
        elif suffix in {
            ".mp4",
            ".mov",
            ".webm",
        }:
            with tempfile.NamedTemporaryFile(
                delete=False,
                suffix=suffix,
            ) as temp_file:
                temp_file.write(data)
                temp_path = Path(temp_file.name)

            try:
                remote_file = client.files.upload(
                    file=str(temp_path)
                )
            finally:
                temp_path.unlink(missing_ok=True)

            remote_files.append(remote_file)

            # Wait for processing.
            for _ in range(120):
                state = getattr(
                    remote_file,
                    "state",
                    None,
                )

                state_name = str(
                    getattr(state, "name", state)
                ).upper()

                if "ACTIVE" in state_name:
                    break

                if "FAILED" in state_name:
                    raise RuntimeError(
                        f"Video processing failed: {filename}"
                    )

                time.sleep(0.5)

                remote_file = client.files.get(
                    name=remote_file.name
                )

                remote_files[-1] = remote_file

            else:
                raise TimeoutError(
                    f"Video processing timed out: {filename}"
                )

            parts.append(
                types.Part.from_uri(
                    file_uri=remote_file.uri,
                    mime_type=(
                        remote_file.mime_type
                        or "video/mp4"
                    ),
                )
            )

        else:
            raise ValueError(
                f"Unsupported file type: {filename}"
            )

    # Recorded audio.
    if audio is not None:
        audio_data = audio.getvalue()

        parts.append(
            types.Part.from_bytes(
                data=audio_data,
                mime_type=audio.type or "audio/wav",
            )
        )

        descriptions.append("Voice recording")

    return parts, remote_files, descriptions


def cleanup_remote_files(client, remote_files):
    for remote_file in remote_files:
        try:
            client.files.delete(
                name=remote_file.name
            )
        except Exception:
            pass


# ============================================================
# 10. SESSION STATE
# ============================================================

DEFAULTS = {
    "messages": [],
    "preview_html": "",
    "show_preview": False,
    "chat_named": False,
    "model_name": PRIMARY_MODEL,
    "use_search": False,
}

for key, value in DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value


# ============================================================
# 11. APPEARANCE
# ============================================================

st.markdown(
    f"""
    <style>
    .stApp {{
        background: #0e1117;
        color: #f5f5f7;
    }}

    .stApp::before {{
        content: "";
        position: fixed;
        inset: 0;
        background: url("data:image/png;base64,{bg_b64}")
                    center / cover no-repeat;
        opacity: 0.30;
        pointer-events: none;
        z-index: 0;
    }}

    [data-testid="stAppViewContainer"],
    [data-testid="stMain"],
    [data-testid="stHeader"] {{
        background: transparent;
    }}

    [data-testid="stMainBlockContainer"],
    .block-container {{
        padding-top: 1rem;
    }}

    h1 {{
        margin-top: 0;
    }}

    ::selection {{
        background: #E5B84B;
        color: #0e1117;
    }}

    :focus-visible {{
        outline-color: #E5B84B;
    }}

    [data-baseweb="input"]:focus-within,
    [data-baseweb="textarea"]:focus-within,
    [data-baseweb="select"] > div:focus-within {{
        border-color: #E5B84B !important;
        box-shadow: 0 0 0 1px #E5B84B !important;
    }}
    </style>
    """,
    unsafe_allow_html=True,
)


# ============================================================
# 12. STARTUP INTRO
# ============================================================

# The intro overlay is created in the main Streamlit page (parent document).
# The keyboard listener is registered both in the component iframe and in the
# parent page so Space works regardless of which frame currently has focus.
if video_b64:
    components.html(
        f"""
        <script>
        (() => {{
            const parentWindow = window.parent;
            const doc = parentWindow.document;

            // Prevent duplicate overlays after Streamlit reruns.
            if (doc.getElementById("yf-intro-gate") || doc._yfIntroDone) {{
                return;
            }}

            const gate = doc.createElement("div");
            gate.id = "yf-intro-gate";

            Object.assign(gate.style, {{
                position: "fixed",
                inset: "0",
                width: "100vw",
                height: "100vh",
                background: "#000",
                color: "#fff",
                zIndex: "2147483647",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                fontFamily: "Arial, sans-serif",
                fontSize: "1.15rem",
                letterSpacing: "0.12em",
                cursor: "pointer",
                overflow: "hidden"
            }});

            const prompt = doc.createElement("div");
            prompt.textContent = "PRESS SPACE";
            Object.assign(prompt.style, {{
                position: "absolute",
                zIndex: "2",
                pointerEvents: "none"
            }});
            gate.appendChild(prompt);

            const video = doc.createElement("video");
            video.setAttribute("playsinline", "");
            video.setAttribute("preload", "auto");
            video.setAttribute("disablepictureinpicture", "");
            video.src = "data:video/mp4;base64,{video_b64}";
            video.controls = false;

            Object.assign(video.style, {{
                position: "absolute",
                inset: "0",
                width: "100%",
                height: "100%",
                objectFit: "contain",
                background: "#000",
                display: "none"
            }});

            gate.appendChild(video);
            doc.body.appendChild(gate);

            let started = false;

            const finish = () => {{
                doc._yfIntroDone = true;
                doc.removeEventListener("keydown", onKeyDown, true);
                parentWindow.removeEventListener("keydown", onKeyDown, true);
                window.removeEventListener("keydown", onKeyDown, true);
                gate.remove();
            }};

            const startVideo = async () => {{
                if (started) return;
                started = true;

                prompt.textContent = "";
                video.style.display = "block";

                try {{
                    await video.play();
                }} catch (error) {{
                    // Do not silently dismiss the intro if playback is blocked.
                    started = false;
                    video.style.display = "none";
                    prompt.textContent = "CLICK OR PRESS SPACE TO PLAY";
                    console.warn("YF startup video could not play:", error);
                }}
            }};

            function onKeyDown(event) {{
                if (event.code === "Space" || event.key === " ") {{
                    event.preventDefault();
                    event.stopPropagation();
                    startVideo();
                }}
            }}

            gate.addEventListener("click", startVideo);
            doc.addEventListener("keydown", onKeyDown, true);
            parentWindow.addEventListener("keydown", onKeyDown, true);
            window.addEventListener("keydown", onKeyDown, true);

            video.addEventListener("ended", finish);
            video.addEventListener("error", () => {{
                started = false;
                video.style.display = "none";
                prompt.textContent = "VIDEO COULD NOT LOAD — CLICK OR PRESS SPACE TO RETRY";
                console.error("YF_Startup.mp4 failed to load.");
            }});

            // If the page loses focus and regains it, the listener remains active.
            gate.tabIndex = -1;
            gate.focus();
        }})();
        </script>
        """,
        height=0,
        scrolling=False,
    )
else:
    st.warning(
        "YF_Startup.mp4 was not found. Place it beside main.py "
        "to enable the startup intro."
    )


# ============================================================
# 13. HEADER AND API SETTINGS
# ============================================================

st.title("YF AI")

with st.expander(
    "API Settings",
    expanded="api_key" not in st.session_state,
):
    api_key_input = st.text_input(
        "Gemini API Key",
        type="password",
        placeholder="Enter your Gemini API key",
        key="api_key_entry",
    )

    if st.button(
        "Connect",
        use_container_width=True,
    ):
        if not api_key_input.strip():
            st.error("Enter your API key first.")

        else:
            try:
                new_client = create_client(
                    api_key_input.strip()
                )

                # Verify the key before marking connected.
                new_client.models.generate_content(
                    model=PRIMARY_MODEL,
                    contents="Reply with OK.",
                    config=types.GenerateContentConfig(
                        max_output_tokens=5,
                    ),
                )

                st.session_state.api_key = (
                    api_key_input.strip()
                )

                st.session_state.client = new_client
                st.session_state.model_name = PRIMARY_MODEL
                st.session_state.messages = []
                st.session_state.preview_html = ""
                st.session_state.chat_named = False

                st.session_state.pop("chat_file", None)
                st.session_state.pop("chat", None)

                st.success("YF AI connected successfully!")

            except Exception as exc:
                st.error(
                    f"Connection failed: "
                    f"{type(exc).__name__}: {exc}"
                )


# ============================================================
# 14. SIDEBAR
# ============================================================

with st.sidebar:
    st.subheader("Chats")

    if st.button(
        "＋ New Chat",
        use_container_width=True,
    ):
        st.session_state.messages = []
        st.session_state.preview_html = ""
        st.session_state.show_preview = False
        st.session_state.chat_named = False

        st.session_state.pop("chat_file", None)
        st.session_state.pop("chat", None)

        st.rerun()

    st.divider()

    st.toggle(
        "Google Search",
        key="use_search",
        help="Allow Gemini to ground responses in Google Search.",
    )

    st.divider()

    saved_files = sorted(
        CHATS_DIR.glob("*.txt"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )

    for chat_path in saved_files:
        label = chat_path.stem.replace("_", " ")

        if st.button(
            label,
            key=f"open_{chat_path.name}",
            use_container_width=True,
        ):
            loaded = parse_chat_file(chat_path)

            st.session_state.messages = loaded
            st.session_state.chat_file = chat_path
            st.session_state.chat_named = (
                not chat_path.stem.startswith("chat_")
            )

            st.session_state.preview_html = ""

            for message in reversed(loaded):
                if message["role"] != "assistant":
                    continue

                match = re.search(
                    r"```html\s*(.*?)```",
                    message["text"],
                    re.DOTALL | re.IGNORECASE,
                )

                if match:
                    st.session_state.preview_html = (
                        match.group(1).strip()
                    )
                    break

            st.session_state.pop("chat", None)

            st.rerun()

    st.divider()

    st.caption(
        f"Active model: {st.session_state.model_name}"
    )


# ============================================================
# 15. CHAT AND PREVIEW
# ============================================================

if st.session_state.show_preview:
    left, right = st.columns([1.2, 1])
else:
    left = st.container()
    right = None


with left:
    if not st.session_state.show_preview:
        if st.button("Open Preview"):
            st.session_state.show_preview = True
            st.rerun()

    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["text"])


if right is not None:
    with right:
        header_left, header_right = st.columns([1, 0.35])

        with header_left:
            st.subheader("Preview")

        with header_right:
            if st.button("Close"):
                st.session_state.show_preview = False
                st.rerun()

        if st.session_state.preview_html:
            components.html(
                st.session_state.preview_html,
                height=620,
                scrolling=True,
            )
        else:
            st.caption(
                "Ask YF AI to create an HTML app."
            )


# ============================================================
# 16. CHAT INPUT
# ============================================================

prompt = st.chat_input(
    "Message YF AI, attach files, or use mic...",
    accept_file="multiple",
    accept_audio=True,
    file_type=[
        "png",
        "jpg",
        "jpeg",
        "webp",
        "txt",
        "py",
        "mp4",
        "mov",
        "webm",
    ],
    max_upload_size=200,
)


# ============================================================
# 17. MESSAGE PROCESSING
# ============================================================

if prompt is not None:

    if "api_key" not in st.session_state:
        st.error("Connect your Gemini API key first.")
        st.stop()

    user_text = (prompt.text or "").strip()
    files = list(prompt.files or [])
    audio = prompt.audio

    if not user_text and not files and audio is None:
        st.stop()

    client = st.session_state.client

    remote_files = []

    try:
        # Process attachments.
        parts, remote_files, descriptions = process_uploads(
            client,
            files,
            audio,
        )

        if user_text:
            parts.append(
                types.Part.from_text(
                    text=user_text
                )
            )

        display_text = user_text

        if descriptions:
            display_text = (
                f"{display_text}\n\n"
                f"[Attachments: {', '.join(descriptions)}]"
            ).strip()

        if not display_text:
            display_text = "[Voice recording]"

        # Create a temporary file for new conversations.
        if "chat_file" not in st.session_state:
            st.session_state.chat_file = (
                create_temporary_chat_file()
            )
            st.session_state.chat_named = False

        # Preserve the conversation before this message.
        previous_messages = list(
            st.session_state.messages
        )

        # Save user message immediately.
        st.session_state.messages.append({
            "role": "user",
            "text": display_text,
        })

        save_message(
            st.session_state.chat_file,
            "user",
            display_text,
        )

        # Display the user message.
        with st.chat_message("user"):
            st.markdown(display_text)

        # Generate the response.
        with st.chat_message("assistant"):
            response_placeholder = st.empty()

            try:
                reply, chat, used_model = send_with_fallback(
                    client=client,
                    parts=parts,
                    previous_messages=previous_messages,
                    placeholder=response_placeholder,
                    use_search=st.session_state.use_search,
                )

            except Exception as exc:
                error_message = (
                    "I couldn't complete that request.\n\n"
                    f"`{type(exc).__name__}: {exc}`"
                )

                response_placeholder.error(error_message)

                # Save a recoverable failure message.
                st.session_state.messages.append({
                    "role": "assistant",
                    "text": error_message,
                })

                save_message(
                    st.session_state.chat_file,
                    "assistant",
                    error_message,
                )

                st.session_state.pop("chat", None)

                st.stop()

        # Keep the current chat object.
        st.session_state.chat = chat
        st.session_state.model_name = used_model

        # Save successful response.
        st.session_state.messages.append({
            "role": "assistant",
            "text": reply,
        })

        save_message(
            st.session_state.chat_file,
            "assistant",
            reply,
        )

        # Generate the title AFTER the first response.
        if not st.session_state.chat_named:
            first_message = next(
                (
                    message["text"]
                    for message in st.session_state.messages
                    if message["role"] == "user"
                ),
                display_text,
            )

            rename_chat_file(
                client,
                first_message,
            )

        # Detect HTML for the preview.
        html_match = re.search(
            r"```html\s*(.*?)```",
            reply,
            re.DOTALL | re.IGNORECASE,
        )

        if html_match:
            st.session_state.preview_html = (
                html_match.group(1).strip()
            )

            st.session_state.show_preview = True

    except Exception as exc:
        st.error(
            f"Message processing failed: "
            f"{type(exc).__name__}: {exc}"
        )

    finally:
        cleanup_remote_files(
            client,
            remote_files,
        )

    st.rerun()
