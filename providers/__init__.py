"""Provider registry — maps source type strings to provider classes."""
from .imap_email import ImapEmailProvider
from .gcal import GoogleCalendarProvider

PROVIDERS = {
    "imap_email": ImapEmailProvider,
    "gcal":       GoogleCalendarProvider,
}
