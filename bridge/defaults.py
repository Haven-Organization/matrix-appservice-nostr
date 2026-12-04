"""The bridge's built-in Nostr relays and web viewer, which ``bridge.config``
uses where config.yaml names none, and the widget's page
(``bridge.widget_page``) where there is no bridge. Only the standard library
may be imported here, so that ``bridge.widget_export`` runs without the
bridge's dependencies.
"""

DEFAULT_PUBLISH_RELAYS = (
    "wss://relay.damus.io",
    "wss://nos.lol",
    "wss://relay.primal.net",
)
# Relays that only take posts from paying members: never sent to, even when
# they're the inbox of someone a post is aimed at.
DEFAULT_SKIP_RELAYS = (
    "wss://nostr.land",
    "wss://eden.nostr.land",
    "wss://nostr.wine",
    "wss://inbox.nostr.wine",
    "wss://filter.nostr.wine",
    "wss://premium.primal.net",
    "wss://nostr21.com",
)
# Open relays only: none that takes posts from its own members alone.
DEFAULT_DISCOVERY_RELAYS = ("wss://purplepag.es", "wss://relay.damus.io")
# For reading accounts that publish no relay list: relays anyone may read
# from without authenticating.
DEFAULT_FALLBACK_RELAYS = ("wss://relay.damus.io", "wss://nos.lol", "wss://relay.primal.net")
# Relays that answer NIP-50 search, for the widget's search box.
DEFAULT_SEARCH_RELAYS = ("wss://relay.nostr.band", "wss://search.nos.today")
# Web page a Nostr profile or event is opened on, followed by its NIP-19
# identifier (npub1..., nevent1...).
DEFAULT_WEB_VIEWER_URL = "https://ditto.pub/"
