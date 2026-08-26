# Security policy

## Supported scope

Security fixes are applied to the current default branch of this showcase. The bundled dataset is synthetic and the only active GitHub Actions workflow is offline CI.

## Reporting a vulnerability

Please avoid filing a public issue with secrets, personal data or a working exploit. Use GitHub private vulnerability reporting from the repository's **Security** tab when available, or contact the maintainer through their GitHub profile and request a private channel.

Include the affected file, impact, reproduction conditions and a minimal proof of concept. Do not test against systems or accounts you do not own.

## Security boundaries

- Secrets are accepted only through environment variables or GitHub Actions secrets. `.env.example` contains names and safe defaults only.
- The application does not automatically load repository `.env` files.
- The dashboard binds to `127.0.0.1` by default. Direct non-loopback exposure is rejected unless an access token and trusted-HTTPS-proxy assertion are both present.
- The backend is HTTP and must remain private behind the trusted proxy; the assertion does not add TLS.
- Optional query-token bootstrap redirects immediately to a clean path, sets a Secure cookie and never logs the token.
- External dashboard links are restricted to credential-free public HTTPS URLs.
- RSS/feed requests re-check public DNS resolution on each redirect and enforce a one-megabyte response cap.
- Model responses are untrusted input. Allocation and persistence rules are enforced in code.
- CI uses read-only repository permissions and SHA-pinned third-party actions.
- The non-runnable private workflow sketch illustrates separation between secret-reading analysis and secretless persistence; it is not a deployment artifact.

## Paper-only constraint

The project contains no broker client or order-placement endpoint. Adding one would be a material change outside the supported security model.
