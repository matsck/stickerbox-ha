"""Constants for the Stickerbox integration."""

DOMAIN = "stickerbox"

CONF_URL = "url"
CONF_API_KEY = "api_key"
CONF_BRIDGE_KEY = "bridge_key"
CONF_HANDED_OVER = "handed_over"

BRIDGE_KEY_PREFIX = "sbb_"

# What the printer bridge may reach: Supvan label printers only, recognised
# the way Stickerbox's printer service (supvan-cups, data/models.toml)
# recognises them - by Supvan's address prefix, a brand name, or a known
# printer name prefix.
SUPVAN_OUI = "A4:93:40"
BRAND_NAMES = ("supvan", "katasymbol")
NAME_PREFIXES = (
    "e10", "e11", "e12", "e16", "g0003a", "g0004", "g0013a", "g0014", "g0015a", "g0015b",
    "g0016", "g0017a", "g0018a", "g0018b", "g0022a", "g0023a", "g0025a", "g0028a", "g0028b",
    "g0041a", "g0042a", "g0042b", "g0044", "g0046a", "g0047a", "g0048a", "g0049", "g0050",
    "g0061", "g0062", "g0069", "g0070", "g11", "g11m", "g15", "g15m", "g18", "sp650",
    "t0001", "t0002", "t0003", "t0004", "t0005", "t0006", "t0007", "t0008", "t0009",
    "t0010", "t0011", "t0012", "t0013a", "t0013b", "t0017", "t0020a", "t0020b", "t0021a",
    "t0021b", "t0022a", "t0025", "t0026", "t0027", "t0028", "t0032", "t0033a", "t0034",
    "t0035", "t0036", "t0037", "t0038", "t0039", "t0040", "t0041", "t0042", "t0043",
    "t0044", "t0045", "t0046a", "t0047", "t0052", "t0053", "t0054", "t0055", "t0057",
    "t0058", "t0059", "t0060", "t0061", "t0064", "t0065", "t0066", "t0067", "t0068",
    "t0070", "t0071", "t0072", "t0073", "t0074", "t0075", "t0076", "t0077", "t0078",
    "t0081", "t0082", "t0083", "t0084", "t0085", "t0086", "t0087", "t0088", "t0089",
    "t0090", "t0091", "t0092", "t0093", "t0094", "t0095", "t0096a", "t0098", "t0099a",
    "t0100a", "t0102b", "t0103b", "t0104a", "t0105", "t0106", "t0107", "t0111a", "t0112a",
    "t0113a", "t0116b", "t0117a", "t0118a", "t0121a", "t0122", "t0123", "t0124", "t0125",
    "t0126", "t0127", "t0129a", "t0130", "t0131", "t0132", "t0133", "t0134", "t0135",
    "t0136", "t0137", "t0138", "t0139", "t0140", "t0143", "t0144", "t0145b", "t0147b",
    "t0148b", "t0149b", "t0150b", "t0151b", "t0152b", "t0159b", "t0160b", "t0162b",
    "t0163b", "t0170b", "t0171", "t0173", "t0174", "t0175a", "t0176", "t0177", "t0178b",
    "t0179", "t0180", "t0181", "t0182", "t0183", "t0184", "t0186", "t0187", "t0188",
    "t0189", "t0190", "t0192", "t0193", "t0194", "t0195", "t0196", "t0197", "t0200",
    "t0201", "t0202", "t0204", "t0205", "t0207", "t0208", "t0209", "t0210", "t0211b",
    "t0212b", "t0213b", "t0216", "t0217", "t0218", "t0219", "t10", "t16", "t50a", "t50m",
    "t50s", "t80m", "t80s", "tp76", "tp80", "tp86"
)

# The GATT services a Supvan printer may have, as (service, notify, write);
# links are only opened on these, so a key can't write anywhere else.
_SIG = "-0000-1000-8000-00805f9b34fb"
KNOWN_SERVICES = (
    (f"0000fee7{_SIG}", f"0000fec1{_SIG}", f"0000fec1{_SIG}"),
    ("0000e0ff-3c17-d293-8e48-14fe2e4da212", f"0000ffe1{_SIG}", f"0000ffe9{_SIG}"),
    (f"0000ff00{_SIG}", f"0000ff01{_SIG}", f"0000ff02{_SIG}"),
)


def is_printer(address: str, name: str | None) -> bool:
    """Whether a Bluetooth device looks like a Supvan label printer."""
    lower = (name or "").lower()
    return (
        address.upper().startswith(SUPVAN_OUI)
        or any(b in lower for b in BRAND_NAMES)
        or lower.startswith(NAME_PREFIXES)
    )
