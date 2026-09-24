"""Make --impersonate mean something when an extractor asks for "any" target.

Several extractors (TikTok's webpage path, Instagram's logged-out path, ...)
request `impersonate=True`, i.e. an EMPTY ImpersonateTarget.  yt-dlp resolves an
empty target to the first entry of the handler's preference-sorted target map,
which is always the NEWEST Chrome curl_cffi ships -- and that extension is
picked before `--impersonate` is ever consulted, so the option is silently
ignored on exactly the requests that need it most.

That matters because the newest profile is the least-proven one.  On
2026-08-11 TikTok's Akamai edge answered curl_cffi's `chrome146` fingerprint
with a 536-byte "Site Maintenance" page (`x-cache: TCP_DENIED`) while
chrome-133 / firefox-133 / safari-18.0 all returned the real page, so every
TikTok download died with "Unexpected response from webpage request".

With this plugin loaded, `--impersonate <target>` overrides the "any" choice,
which lets a caller walk a ladder of fingerprints until one is not blocked.
An extractor that names a SPECIFIC target still wins -- it knows something we
do not.
"""
from yt_dlp.networking.impersonate import ImpersonateRequestHandler

_ORIG = ImpersonateRequestHandler._get_request_target


def _target_is_unspecified(target):
    return target is not None and not (
        target.client or target.version or target.os or target.os_version)


def _get_request_target(self, request):
    target = request.extensions.get('impersonate')
    if _target_is_unspecified(target) and self.impersonate:
        target = self.impersonate
    return self._resolve_target(target if target is not None else self.impersonate)


if getattr(ImpersonateRequestHandler._get_request_target, '__module__', None) != __name__:
    ImpersonateRequestHandler._get_request_target = _get_request_target
