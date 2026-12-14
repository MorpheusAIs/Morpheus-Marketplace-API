# Security

Report suspected vulnerabilities privately. Do not open a public GitHub issue, pull request, or discussion for a suspected vulnerability.

## Reporting

- Preferred: use GitHub private vulnerability reporting. Open the Security tab of this repository and choose Report a vulnerability, or use https://github.com/MorpheusAIs/Morpheus-Marketplace-API/security/advisories/new.
- Fallback: if the Report a vulnerability button is not available to you, email security@mor.org.
- Exposed credentials (leaked keys or tokens): report through the same private channels. Rotate the credential first. Do not publish an advisory or open a public issue that includes the credential value.

Include:

- Affected repo, endpoint, version, or commit.
- Impact.
- Steps to reproduce.
- Whether you have already seen it used.

Do not include live credentials, customer data, or proof-of-concept traffic against production. Do not conduct denial of service or social engineering.

## What happens next

We will acknowledge the report and follow up with a fix path. Please give us time to investigate before any public write-up. Valid reports of vulnerabilities in released code become private GitHub security advisories; the advisory is published when the fix ships.

Supported version: latest release on main. Fixes land on dev and are promoted to main.

Reports for this repository are welcome but are not covered by the [Morpheus bug bounty](https://github.com/MorpheusAIs/Docs/blob/main/Security%20Audit%20Reports/Bug%20Bounty%20Program.md), which covers smart contracts only.

Known issues: [known-issues registry](https://github.com/MorpheusAIs/Docs/blob/main/Security%20Audit%20Reports/KNOWN_ISSUES.md). Reports that repeat a listed issue are closed with a reference to its ID.

Acknowledgement target: 3 business days.
