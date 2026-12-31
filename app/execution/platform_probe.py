"""Cross-platform sandbox capability report.

This probe reports what the selected backend can claim on the current host;
it never labels an untested platform as verified.
"""

import platform


PLATFORMS = ("Windows", "Linux", "Darwin")
CHECKS = ("files", "network", "processes", "resources", "timeout", "cancellation", "cleanup")


def platform_report(backend, *, host=None):
    system = host or platform.system()
    if system not in PLATFORMS:
        return {"platform": system, "status": "not_supported", "checks": {name: "not_supported" for name in CHECKS}}
    capabilities = backend.capabilities()
    isolated = capabilities.get("isolation") is True
    status = "ready" if isolated else "unavailable"
    checks = {name: "supported" if isolated else "unavailable" for name in CHECKS}
    if not isolated and capabilities.get("execution"):
        checks["files"] = "host_permissions"
        checks["network"] = "inherited"
    return {
        "platform": system,
        "status": status,
        "verified": False,
        "backend": capabilities,
        "checks": checks,
        "notice": "Backend declaration only; behavioral tests on this platform are required before marking it verified.",
    }


def matrix_report(backend, *, current=None):
    current = current or platform.system()
    return {
        "current_platform": current,
        "reports": {name: platform_report(backend, host=name) if name == current else {
            "platform": name,
            "status": "not_verified",
            "verified": False,
            "checks": {check: "not_verified" for check in CHECKS},
        } for name in PLATFORMS},
    }
