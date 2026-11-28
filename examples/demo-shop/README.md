# Demo shop: a real app on self-hosted Flagsmith

A tiny tea shop whose banner, checkout button, dark theme and free-shipping threshold come from your self-hosted Flagsmith through the official JavaScript SDK. Use it to see flag changes arrive live, and to see what your users get when Flagsmith is down (safe defaults, plus a pointer to `smithy doctor`).

```bash
python seed.py --api http://localhost:8000 --token <Organisation API key>   # creates the 4 flags, prints the key
python -m http.server 5500
# open http://localhost:5500/index.html?key=<client-side key printed above>
```

Toggle `dark_mode` or `new_checkout` in the Flagsmith dashboard; the shop updates within 3 seconds.
