import urllib.request, urllib.error, sys
try:
    urllib.request.urlopen("http://s08b-stalwart:8080/jmap/session", timeout=3)
    sys.exit(0)
except urllib.error.HTTPError:
    sys.exit(0)
except Exception:
    sys.exit(1)
