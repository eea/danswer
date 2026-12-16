from datetime import datetime
from typing import Any
import json
import os
import requests
from urllib import robotparser
from sqlalchemy.orm import Session
import xml.etree.ElementTree as ET

from langfuse import Langfuse
from usp.tree import sitemap_tree_for_homepage

from onyx.db.eea_connector_health import get_started_cc_pairs_in_repeated_error_state
from onyx.db.models import ChatMessage
from onyx.configs.constants import DANSWER_API_KEY_PREFIX
from onyx.server.models import StatusResponse
from onyx.utils.logger import setup_logger

LANGFUSE_SECRET_KEY = os.environ.get("LANGFUSE_SECRET_KEY")
LANGFUSE_PUBLIC_KEY = os.environ.get("LANGFUSE_PUBLIC_KEY")
LANGFUSE_HOST = os.environ.get("LANGFUSE_HOST", None)
SOER_LOGIN = os.environ.get("SOER_LOGIN")
SOER_PASSWORD = os.environ.get("SOER_PASSWORD")

# Prevent large batches causing 413 Request Entity Too Large at the reverse proxy
os.environ["LANGFUSE_FLUSH_AT"] = "1"

langfuse = None

if LANGFUSE_HOST is not None:
    langfuse = Langfuse(
        secret_key=os.environ["LANGFUSE_SECRET_KEY"],
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
        host=os.environ["LANGFUSE_HOST"],
        flush_at=1,
    )

logger = setup_logger()


def get_langfuse_callback_handler():
    """Return a configured Langfuse LangChain CallbackHandler, or None if credentials are missing.

    The handler is configured with update_trace=True so that the root run_name
    is propagated to the top-level Langfuse trace name.
    """
    if not LANGFUSE_SECRET_KEY or not LANGFUSE_PUBLIC_KEY:
        return None
    from langfuse.langchain import CallbackHandler
    return CallbackHandler(update_trace=True)


def get_langfuse_metadata(llm) -> dict:
    """Extract Langfuse trace attributes from the LLM's model_kwargs metadata.

    Returns a dict with 'langfuse_session_id' and 'langfuse_user_id' keys
    that the Langfuse CallbackHandler reads via
    _parse_langfuse_trace_attributes_from_metadata().
    The session_id format mirrors fast_chat_turn.py: "{session_id}:{trace_id}".
    """
    try:
        meta = llm._model_kwargs.get("metadata", {})
    except Exception:
        meta = {}
    return {
        "langfuse_session_id": f"{meta.get('session_id', 'missing')}:{meta.get('trace_id', 'missing')}",
        "langfuse_user_id": meta.get("user_id", "missing"),
    }

def test_url(rp, url):
    if not rp:
        return True
    else:
        return rp.can_fetch("*", url)

def init_robots_txt(site):
    ts = datetime.now().timestamp()
    robots_url = f"{url}/robots.txt?ts={ts}"
    rp = robotparser.RobotFileParser()
    rp.set_url(robots_url)
    rp.read()
    return rp

def list_pages_for_site_eea(site):
    rp = None
    try:
        rp = init_robots_txt(site)
    except:
        logger.warning("Failed to load robots.txt")
    urls_data = {}
    tree = sitemap_tree_for_homepage(site)
    for page in tree.all_pages():
        if test_url(rp, page):
            urls_data[page.url] = page.last_modified
    return urls_data

def soer_login():
    login_url = "https://www.eea.europa.eu/++api++/@login"
    payload = {
        "login": SOER_LOGIN,
        "password": SOER_PASSWORD
    }

    headers = {
        'accept': 'application/json',
    }

    session = requests.Session()

    response = session.post(login_url, json=payload, headers=headers)

    resp = {
        'authenticated': False,
    }
    if response.ok:
        __ac__eea = ""
        for cookie in session.cookies:
            if cookie.name == '__ac__eea':
                __ac__eea = cookie.value

        resp = {
            'authenticated': True,
            '__ac__eea': cookie.value,
            'auth_token': json.loads(response.text).get("token")
        }
    return resp

def read_protected_sitemap(sitemap, auth):
    urls_data: dict[str, str | None] = {}

    cookies = {'auth_token': auth['auth_token'], "__ac__eea": auth['__ac__eea']}

    response = requests.get(sitemap, cookies=cookies)

    root = ET.fromstring(response.text)

    ns = {'ns': 'http://www.sitemaps.org/schemas/sitemap/0.9'}

    for url in root.findall('.//ns:url', ns):
        loc = url.find('.//ns:loc', ns)
        lastmod = url.find('.//ns:lastmod', ns)
        if loc is not None and loc.text:
            lastmod_value = lastmod.text if lastmod is not None else None
            urls_data[loc.text] = lastmod_value

    return urls_data

def list_pages_for_protected_site_eea(site: str, auth) -> list[str]:
    """Get list of pages from a site's sitemaps"""

    return read_protected_sitemap(site, auth)

def is_pdf_mime_type(url):
    response = requests.head(url, stream=True)
    content_type = response.headers.get('Content-Type', '')
    logger.info(f"MIME TYPE of {url} : {content_type}")
    if 'application/pdf' in content_type:
        return True
    else:
        return False

def get_eea_user_id(user_email: str, persona_name: str) -> str:
    """Helper to get a consistent user ID for EEA tracing."""
    user_id = user_email
    if user_id.startswith(DANSWER_API_KEY_PREFIX.lower()):
        user_id = user_id.split("@")[0].split(DANSWER_API_KEY_PREFIX.lower())[1]
    return f"{user_id} - {persona_name}"


def add_metadata_to_llm(llm, generation, user, user_message, chat_session):
    user_email = "anon"
    if user is not None and user.email:
        user_email = user.email

    persona_name = (
        chat_session.persona.name
        if (chat_session and chat_session.persona)
        else "Default"
    )
    final_user_id = get_eea_user_id(user_email, persona_name)
    llm._model_kwargs = {
        "metadata": {
            "debug_langfuse": True,
            "generation_name": generation,
            "user_id": final_user_id,
            "session_id": str(chat_session.id) if chat_session else "1234",
            "trace_name": user_message.message[:200] if user_message else "",
            "trace_id": str(user_message.id) if user_message else "",
        }
    }
    return llm


import threading
from typing import Any

# Turn metadata bridging eea_start_turn and eea_set_turn_output.
# Keyed by user message id: every assistant message of a turn (N of them in
# side-by-side multi-model runs) shares that parent, so lookups are exact and
# non-destructive. threading.local() is a validated fallback only, since pooled
# threads retain values from earlier turns.
_eea_thread_local = threading.local()
_eea_turn_data_by_user_message: dict[int, dict[str, Any]] = {}
_eea_turn_data_lock = threading.Lock()


def eea_start_turn(
    user_message: ChatMessage,
    user_email: str,
    persona_name: str,
    session_id: str,
) -> None:
    """
    Store turn metadata at the start of a chat turn so that eea_set_turn_output()
    can later log input + output together as a single complete span.
    """
    print(f"EEA: eea_start_turn called for message_id={user_message.id}")
    turn_data = {
        "user_message_id": user_message.id,
        "user_message": user_message.message,
        "user_email": user_email,
        "persona_name": persona_name,
        "session_id": session_id,
    }
    _eea_thread_local.turn_data = turn_data
    with _eea_turn_data_lock:
        _eea_turn_data_by_user_message[user_message.id] = turn_data
        if len(_eea_turn_data_by_user_message) > 500:
            for k in list(_eea_turn_data_by_user_message.keys())[:100]:
                _eea_turn_data_by_user_message.pop(k, None)


def eea_set_turn_output(assistant_message: ChatMessage) -> None:
    """
    Create a single, self-contained span with both input and output via Onyx's
    tracing framework (routes to Langfuse when configured).

    The span is opened and closed synchronously here — no cross-context token
    issues possible. Call this once the final assistant answer is assembled.
    """
    parent_id = getattr(assistant_message, "parent_message_id", None)
    data: dict[str, Any] | None = None
    if isinstance(parent_id, int):
        with _eea_turn_data_lock:
            data = _eea_turn_data_by_user_message.get(parent_id)
    if data is None:
        data = getattr(_eea_thread_local, "turn_data", None)
        # Drop thread-local data that belongs to a different turn.
        if (
            data is not None
            and isinstance(parent_id, int)
            and data.get("user_message_id") != parent_id
        ):
            data = None

    print(f"EEA eea_set_turn_output called, data is None: {data is None}")

    if data is None:
        return

    try:
        from onyx.tracing.framework.create import trace, function_span

        # Use the actual question as the trace name (truncated for UI sanity)
        trace_name = data["user_message"]
        if len(trace_name) > 200:
            trace_name = trace_name[:197] + "..."

        metadata = {
            "chat_session_id": f"{data['session_id']}:{assistant_message.id}",
            "assistant_message_id": assistant_message.id,
            "user_email": data["user_email"],
            "user_id": get_eea_user_id(data["user_email"], data["persona_name"]),
            "persona_name": data["persona_name"],
            "trace_name": trace_name,
            "trace_input": data["user_message"],
        }
        # Distinguishes side-by-side responses that share the same question.
        model_display_name = getattr(assistant_message, "model_display_name", None)
        if isinstance(model_display_name, str) and model_display_name:
            metadata["model"] = model_display_name

        print(f"EEA: logging turn trace '{trace_name[:60]}' to Langfuse")
        # Creating a trace sets the top-level name in Langfuse
        with trace(workflow_name=trace_name, metadata=metadata):
            # The span inside captures the full input/output for the turn
            with function_span(
                name=data["user_message"],
                input=data["user_message"],
                output=assistant_message.message,
            ):
                pass  # span is started and finished synchronously
        print("EEA: turn trace submitted successfully")
    except Exception:
        logger.warning("EEA: failed to log turn to tracing framework", exc_info=True)
def score(trace, feedback):
    langfuse.create_score(
        trace_id = trace.id,
        name = "feedback_is_positive",
        value = feedback.is_positive,
        data_type="BOOLEAN")

    if feedback.feedback_text:
        langfuse.create_score(
            trace_id = trace.id,
            name = "feedback_text",
            value = feedback.feedback_text)

    if feedback.predefined_feedback:
        langfuse.create_score(
            trace_id = trace.id,
            name = "feedback_predefined",
            value = feedback.predefined_feedback)


def find_id(message_id, db_session):
    chat_message_list = []
    chat_session_id = None
    while True:
        result = db_session.query(ChatMessage.chat_session_id.label("chat_session_id"), ChatMessage.parent_message.label("parent_message"), ChatMessage.message_type.label("message_type")).where(ChatMessage.id == message_id).all()
        if len(result) == 0:
            break
        chat_message_list.append(message_id)
        chat_session_id = result[0][0].__str__()
        message_id = result[0][1]
        if message_id is None or message_id is False:
            break
    return {"session_id": chat_session_id, "messages": chat_message_list}


def identify_trace(logs, langfuse_traces):
    found_trace = None
    log_cnt = 0
    while True:
        if log_cnt == len(logs):
            break
        log_id = logs[log_cnt]
        log_cnt += 1
        trace_cnt = 0
        while True:
            if trace_cnt == len(langfuse_traces):
                break
            trace = langfuse_traces[trace_cnt]
            trace_cnt += 1
            if trace.session_id.split(":")[-1].__str__() == log_id.__str__():
                found_trace = trace
                break
        if found_trace:
            break

    return found_trace

def find_langfuse_trace(pg_logs):
    session_id = pg_logs.get("session_id", None)
    if session_id is None:
        return

    logs = pg_logs.get("messages", [])
    if len(logs) == 0:
        return

    langfuse_traces = []
    page = 1

    if langfuse is not None:
        api = langfuse.api
    else:
        from langfuse.api.client import LangfuseAPI

        api = LangfuseAPI(
            username=LANGFUSE_PUBLIC_KEY,
            password=LANGFUSE_SECRET_KEY,
            base_url=LANGFUSE_HOST or "",
        )

    log_cnt = 0
    trace = None

    while True:
        log = logs[log_cnt]
        traces = api.trace.list(page=page, limit=50, session_id=f"{session_id}:{log}")
        if len(traces.data) == 1:
            trace = traces.data[0]
            break
        log_cnt += 1
        if log_cnt == len(logs):
            break

        #    while True:

        #     traces = api.trace.list(page=page, limit=50, session_id=f"{session_id}:{log}")
        #     if len(traces.data) == 0:
        #         break
        #     langfuse_traces += traces.data
        #     page += 1

#    if len(langfuse_traces) == 0:
#        return

#    trace = identify_trace(logs, langfuse_traces)

    return trace


def send_score_to_langfuse(feedback, db_session):
    if langfuse is None:
        return

    try:
        pg_logs = find_id(feedback.chat_message_id, db_session)
        trace = find_langfuse_trace(pg_logs)
        if trace is None:
            logger.warning(
                "EEA: no Langfuse trace found for chat_message_id=%s; skipping score",
                feedback.chat_message_id,
            )
            return

        score(trace, feedback)
    except Exception:
        logger.warning(
            "EEA: failed to send feedback score to Langfuse for chat_message_id=%s",
            getattr(feedback, "chat_message_id", None),
            exc_info=True,
        )

def remove_by_selector(soup, selector):
    tag = soup.select_one("meta[name='remove_by_selector']")
    if tag and tag.has_attr("content"):
        page_selector = [tag["content"].strip()]
    else:
        page_selector = []

    for sel in (selector + page_selector):
        sel = sel.strip()
        if not sel:
            continue
        for s in sel.split(","):
            s = s.strip()
            if not s:
                continue
            for tag in soup.select(s):
                tag.decompose()

def get_connectors_health(db_session: Session) -> StatusResponse:
    """Fails if any started connector is in Onyx's repeated error state
    (several consecutive failed index attempts). Paused connectors are ignored."""
    failed_cc_pairs = get_started_cc_pairs_in_repeated_error_state(db_session)
    if not failed_cc_pairs:
        return StatusResponse(success=True, message="ok")

    failed_descriptions = [
        f"{cc_pair.name or cc_pair.connector.name} "
        f"(cc_pair_id={cc_pair.id}, source={cc_pair.connector.source.value})"
        for cc_pair in failed_cc_pairs
    ]
    return StatusResponse(
        success=False,
        message=f"Indexing failed: {'; '.join(failed_descriptions)}",
    )
