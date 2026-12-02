import broadlink

from app.domain.drivers import DiscoveredModel


def classify_devtype(devtype: int) -> DiscoveredModel:
    """Map a BroadLink type code to a managed model.

    RM mini and RM4 mini classes are managed. RM4C mini shares the RM4 mini
    class and is accepted. Plugs, pro units, and unknown codes are not stored
    as managed remotes.
    """
    for device_type, models in broadlink.SUPPORTED_TYPES.items():
        if devtype not in models:
            continue
        kind = device_type.__name__
        if kind in {"rmmini", "rmminib"}:
            return "rm3_mini"
        if kind == "rm4mini":
            return "rm4_mini"
        return "unsupported"
    return "unknown"
