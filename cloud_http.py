"""HTTP transport for requests bound to a single configured destination."""

import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def direct_opener(*, context=None):
    return urllib.request.build_opener(
        NoRedirect(), urllib.request.HTTPSHandler(context=context)
    ).open
