# Security

ZPM can make changes to Zabbix. Grant API tokens only the permissions required for the intended operation. Keep tokens out of source control, screenshots, issue reports and command histories. Store token files outside this repository and restrict access to them.

Use TLS certificate verification. Preview writes with --dry-run before applying them; test automation against a non-production server.

If you discover a security vulnerability, please report it privately via GitHub private vulnerability reporting (if enabled) or contact the maintainer privately. Include the ZPM version, reproduction steps and a redacted example. Do not post credentials or exploitable details in public issues. This is a personal project; there is no guaranteed support or response time.
