"""The explicit Workspace presets. Provider descriptions and annotations grant no permissions."""

from urllib.parse import urlsplit

ISSUER = "https://accounts.google.com"
TOKEN = "https://oauth2.googleapis.com/token"
SERVICES = {
    "gmail": "https://gmailmcp.googleapis.com/mcp/v1",
    "google-calendar": "https://calendarmcp.googleapis.com/mcp/v1",
}
AUTH = "https://www.googleapis.com/auth/"
READ = {
    "gmail": AUTH + "gmail.readonly",
    "google-calendar": AUTH + "calendar.calendarlist.readonly " + AUTH + "calendar.events.readonly",
}
WRITE = {
    "gmail": READ["gmail"] + " " + AUTH + "gmail.drafts.create",
    "google-calendar": READ["google-calendar"].removesuffix(".readonly"),
}
READ_TOOLS = {
    "gmail": {"get_draft", "get_message", "get_thread", "list_drafts", "list_labels", "search_threads"},
    "google-calendar": {"get_event", "list_calendars", "list_events", "search_events"},
}
WRITE_TOOLS = {"gmail": {"create_draft"}, "google-calendar": {"create_event", "update_event"}}


def service(url: str) -> str | None:
    host = urlsplit(url).hostname
    return next((name for name, address in SERVICES.items() if urlsplit(address).hostname == host), None)


def allowed(name: str, scope: str | None) -> set[str]:
    granted = set((scope or "").split())
    if granted == set(WRITE[name].split()):
        return READ_TOOLS[name] | WRITE_TOOLS[name]
    if granted == set(READ[name].split()):
        return READ_TOOLS[name]
    return set()
