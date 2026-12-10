from curl_cffi import requests as r
import json
print(json.dumps(r.get("https://tls.browserleaks.com/json", impersonate="chrome").json(), indent=2))
