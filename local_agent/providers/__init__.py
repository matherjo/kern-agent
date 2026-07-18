"""Provider registry — maps source type strings to provider classes."""
from .imap_email   import ImapEmailProvider
from .gcal         import GoogleCalendarProvider
from .local_files  import LocalFilesProvider

PROVIDERS = {
    "imap_email":  ImapEmailProvider,
    "gcal":        GoogleCalendarProvider,
    "local_files": LocalFilesProvider,
}
