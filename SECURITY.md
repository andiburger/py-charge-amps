# Security Policy

## Supported Versions

Security fixes are provided for the latest release on the `main` branch.

| Version | Supported |
| --- | --- |
| `1.13.x` | :white_check_mark: |
| `< 1.13.0` | :x: (please upgrade to latest) |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues.

Instead, submit a private report via [GitHub Security Advisories](https://github.com/andiburger/py-charge-amps/security/advisories/new) including:

- A clear description of the vulnerability and potential impact
- Steps to reproduce or a minimal proof of concept
- Your deployment setup (reverse proxy, TLS, OIDC, MQTT)

## Security Architecture Highlights

- Credentials (Charge Amps API, OIDC client secret, MQTT password) are encrypted at rest with Fernet and written atomically with `0600` permissions.
- Supports WebAuthn Passkeys (ES256/RS256), PBKDF2-HMAC-SHA256 passwords (`600,000` iterations) with per-IP rate limiting, and optional OIDC SSO (Authorization Code + PKCE `S256` + JWKS verification).
- Strict HTTP security headers (`CSP`, `X-Frame-Options`, `X-Content-Type-Options`, `no-store`), same-origin CSRF checks, SSRF-safe HTTPS URL validation, and spreadsheet formula-injection sanitization.
- Automatic secret, token, JWT, and email redaction in stdout logs.
